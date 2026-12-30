# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""/v1 的语义层接口。

工作空间解析、元库建表和工作台、浏览、采集任务、关联都走真实的引擎业务函数，元库是测试进程自己的
临时 sqlite。只有采集器、图投影、向量通道和发布后的清理线程这些外部依赖用替身。
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from dataswarm.knowledge.engine.analysis import service as analysis_service
from dataswarm.knowledge.engine.common import workspace_context, workspace_store
from dataswarm.knowledge.engine.common.meta_db import _connect, _exec
from dataswarm.knowledge.engine.common.schema.ensure import ensure_system_schema
from dataswarm.knowledge.engine.datasource import access
from dataswarm.knowledge.engine.datasource import store as datasource_store
from dataswarm.knowledge.engine.metrics import embedding
from dataswarm.knowledge.engine.semantic import repository, service, side_effects
from dataswarm.knowledge.engine.semantic.fingerprint import apply_fingerprints
from dataswarm.knowledge.engine.semantic.model import (
    ColumnMeta,
    DatabaseMeta,
    DataSourceMeta,
    JoinPathMeta,
    MetadataSnapshot,
    TableMeta,
)
from dataswarm.knowledge.service.v1 import openapi
from dataswarm.knowledge.service.v1.domains import semantic
from dataswarm.knowledge.service.v1.request import Principal
from dataswarm.knowledge.service.v1.router import ROUTER
from tests.unit_tests.knowledge_engine.v1.edke_helpers import call, call_on, data_of

BASE = "/v1/workspaces/default/semantic"
WORKBENCH_PATH = "/v1/workspaces/{workspace_id}/semantic/workbench"
RUNS_PATH = "/v1/workspaces/{workspace_id}/semantic/runs"
WORKBENCH = f"{BASE}/workbench"
HISTORY = f"{WORKBENCH}:history"
PREVIEW = f"{WORKBENCH}:preview"
INSPECT_USAGE = f"{WORKBENCH}:inspect-usage"
BROWSE = f"{BASE}/browse"
FIELD_CONTEXT = f"{BASE}/field-context"
RUNS = f"{BASE}/runs"
JOINS = f"{BASE}/joins"

#: (旧地址, 取代它的 /v1 接口)，与映射表「语义层」一节一致。旧的工作台写地址被拆成了四个接口：
#: 保存留在 PATCH，三个只读操作各自独立
TAKEN_OVER = {
    ("GET /api/dataagent/semantic/workbench", "GET /v1/workspaces/{workspace_id}/semantic/workbench"),
    ("POST /api/dataagent/semantic/workbench", "PATCH /v1/workspaces/{workspace_id}/semantic/workbench"),
    ("POST /api/dataagent/semantic/workbench", "GET /v1/workspaces/{workspace_id}/semantic/workbench:history"),
    ("POST /api/dataagent/semantic/workbench", "GET /v1/workspaces/{workspace_id}/semantic/workbench:preview"),
    ("POST /api/dataagent/semantic/workbench",
     "POST /v1/workspaces/{workspace_id}/semantic/workbench:inspect-usage"),
    ("GET /api/dataagent/semantic/browse", "GET /v1/workspaces/{workspace_id}/semantic/browse"),
    ("POST /api/dataagent/semantic/field-context", "POST /v1/workspaces/{workspace_id}/semantic/field-context"),
    ("GET /api/dataagent/semantic/value-matches", "GET /v1/workspaces/{workspace_id}/semantic/value-matches"),
    ("GET /api/dataagent/semantic/vector-recall", "GET /v1/workspaces/{workspace_id}/semantic/vector-recall"),
    ("GET /api/dataagent/semantic/runs", "GET /v1/workspaces/{workspace_id}/semantic/runs"),
    ("POST /api/dataagent/semantic/runs", "POST /v1/workspaces/{workspace_id}/semantic/runs"),
    ("GET /api/dataagent/semantic/runs/{id}", "GET /v1/workspaces/{workspace_id}/semantic/runs/{run_id}"),
    ("GET /api/dataagent/semantic/joins", "GET /v1/workspaces/{workspace_id}/semantic/joins"),
    ("POST /api/dataagent/semantic/joins/confirm",
     "POST /v1/workspaces/{workspace_id}/semantic/joins/{join_node_id}:confirm"),
}


@pytest.fixture
def default_workspace(tmp_path, monkeypatch):
    """yaml 声明的 default 工作空间，元库是临时 sqlite：接口层的地址、鉴权范围和建表都是真的。"""
    database = f"sqlite://{tmp_path / 'semantic.db'}"
    config = tmp_path / "datasource.yaml"
    config.write_text(json.dumps({"default_db": "sqlite://unused.db", "metadata_db": database}), encoding="utf-8")
    monkeypatch.setattr(workspace_context, "_config_path", lambda: config)
    monkeypatch.setattr(workspace_store, "_registry_path", lambda: tmp_path / "workspaces.db")
    monkeypatch.delenv("JIUWENSWARM_DATASOURCE_DB", raising=False)
    monkeypatch.delenv("JIUWENSWARM_ORCH_DB", raising=False)
    monkeypatch.setenv("JIUWENSWARM_RELEASE_OBJECT_DIR", str(tmp_path / "release-objects"))
    ensure_system_schema(database)
    return database


@pytest.fixture
def source(default_workspace):
    """在临时元库里给 default 工作空间登记一个数据源 src。"""
    return datasource_store.insert_source("src", "sqlite", "交易库", {}, "sqlite://secret.db", workspace_id="default")


def _snapshot(snapshot_id: str, run_id: str, *, extra_table: bool = False) -> MetadataSnapshot:
    """采集器替身返回的快照：shop 库里的订单表、客户表和一条外键关联。"""
    def table(name: str, columns: list[tuple[str, str]]) -> TableMeta:
        return TableMeta("src", "sqlite", "shop", name, columns=[
            ColumnMeta("src", "sqlite", "shop", name, column, data_type=kind) for column, kind in columns
        ])

    orders = table("orders", [("order_id", "TEXT"), ("customer_id", "TEXT"), ("amount", "DECIMAL")])
    customers = table("customers", [("customer_id", "TEXT"), ("name", "TEXT")])
    return apply_fingerprints(MetadataSnapshot(
        snapshot_id, run_id, DataSourceMeta("src", "sqlite", "sqlite://secret.db"),
        databases=[DatabaseMeta("src", "sqlite", "shop")],
        tables=[orders, customers, *([table("refunds", [("refund_id", "TEXT")])] if extra_table else [])],
        joins=[JoinPathMeta("src", "sqlite", orders.columns[1].node_id, customers.columns[0].node_id,
                            orders.node_id, customers.node_id, cardinality="N:1", confidence=0.9,
                            source=["foreign_key"])],
        scope={"engine": "sqlalchemy"},
    ))


@pytest.fixture
def collection(default_workspace, source, monkeypatch):
    """经 /v1 同步发起采集并等它执行完。发布、变化事件和影响传播走真实的元库事务，只替换外部依赖。"""
    collected = []

    def collect(_source, run_id, snapshot_id, _options):
        # 第二次采集多出一张表：用来分辨一次失败的发布有没有留下痕迹
        collected.append(snapshot_id)
        return _snapshot(snapshot_id, run_id, extra_table=len(collected) > 1)

    collector = SimpleNamespace(engine="schema_only", collect=collect, close=lambda: None)
    monkeypatch.setattr(service, "metadata_adapter_for", lambda _row: collector)
    monkeypatch.setattr(service, "graph_projection_enabled", lambda: False)
    monkeypatch.setattr(side_effects, "schedule", lambda _workspace_id: False)
    monkeypatch.setattr(embedding, "emb_available", lambda: False)

    def start() -> dict:
        status, payload = call("POST", RUNS, {"source_id": "src", "synchronous": True},
                               {"Idempotency-Key": f"start-{len(collected) + 1}"})
        assert status == 200, payload  # 同步采集当场执行完：200
        return data_of(payload)

    return SimpleNamespace(start=start)


@pytest.fixture
def collected(collection):
    """已经采集并发布过一次的工作空间。"""
    return SimpleNamespace(run=collection.start())


def ok(method: str, path: str, body=None, headers=None) -> dict:
    """调用一个接口，断言返回 200，返回成功 envelope 里的 data。"""
    status, payload = call(method, path, body, headers)
    assert status == 200, payload
    return data_of(payload)


def error_of(method: str, path: str, body=None, headers=None) -> tuple[int, dict]:
    """调用一个接口，断言失败，返回状态码和 error。"""
    status, payload = call(method, path, body, headers)
    assert status >= 400, payload
    return status, payload["error"]


def issues(error: dict) -> set[tuple[str, str]]:
    """把校验失败的 fields 压成 (位置, 原因) 的集合。"""
    return {(field["name"], field["reason"]) for field in error["details"]["fields"]}


def assert_source_gone(method: str, path: str, body=None, headers=None) -> None:
    """断言接口把「数据源不存在、不属于这个工作空间或已停用」报告成 404 SOURCE_NOT_FOUND。"""
    status, error = error_of(method, path, body, headers)
    assert (status, error["code"], error["message"]) == (
        404, "SOURCE_NOT_FOUND", "数据源不存在、不属于这个工作空间或已停用",
    )


def _create(name: str, kind: str = "entity") -> str:
    """在工作台上新建一条知识，返回它的编号。"""
    return ok("PATCH", WORKBENCH, {"action": "create-knowledge", "kind": kind, "name": name,
                                   "definition": f"{name}的业务定义"})["id"]


def _publish_release(key: str = "publish") -> str:
    """把当前 Working Copy 发布成 Release，返回 release_id（对象存储由夹具指向临时目录）。"""
    status, payload = call("POST", "/v1/workspaces/default/releases:publish", {}, {"Idempotency-Key": key})
    assert status == 201, payload
    return str(data_of(payload)["release_id"])


# ---------------------------------------------------------------------------
# 登记
# ---------------------------------------------------------------------------


def _semantic_operations() -> list:
    return [operation for operation in ROUTER.operations() if operation.tags == ("semantic",)]


def test_every_legacy_semantic_route_is_taken_over():
    operations = _semantic_operations()
    taken = {(route, f"{operation.method} {operation.path}") for operation in operations for route in operation.legacy}
    assert taken == TAKEN_OVER and len(operations) == 14
    assert {operation.scope for operation in operations} == {"workspace"}
    assert all(operation.capability for operation in operations)


def test_list_operations_are_cursor_paged_and_the_document_follows_the_registration():
    operations = {operation.operation_id: operation for operation in _semantic_operations()}
    listed = [name for name, operation in operations.items() if operation.listed]
    assert listed == ["browseSemantic", "listSemanticJoins", "listSemanticRuns"]
    assert all({"page_size", "page_token"} <= set(operations[name].query) for name in listed)

    document = openapi.build_document(ROUTER)
    paths = document["paths"]
    assert {operation.path for operation in operations.values()} <= set(paths)
    workbench = paths[WORKBENCH_PATH]["patch"]
    assert (workbench["x-idempotency"], workbench["x-capability"]) == ("none", "working-copy:write")
    request = workbench["requestBody"]["content"]["application/json"]["schema"]
    variants = document["components"]["schemas"][request["$ref"].rsplit("/", 1)[-1]]
    assert variants["discriminator"]["propertyName"] == "action" and len(variants["oneOf"]) == 9
    assert all(schema["additionalProperties"] is False for schema in variants["oneOf"])
    assert "REVISION_CONFLICT" in workbench["responses"]["409"]["description"]
    # 三个只读操作各自独立：只要读取能力，不需要幂等键
    for name in ("readSemanticWorkbenchHistory", "previewSemanticWorkbenchItem", "inspectSemanticWorkbenchUsage"):
        operation = paths[operations[name].path][operations[name].method.lower()]
        assert (operation["x-idempotency"], operation["x-capability"]) == ("none", "semantic:read")
        assert operation["x-legacy-routes"] == ["POST /api/dataagent/semantic/workbench"]
    assert "requestBody" not in paths[operations["readSemanticWorkbenchHistory"].path]["get"]
    runs = paths[RUNS_PATH]
    assert runs["post"]["x-idempotency"] == "required" and "202" in runs["post"]["responses"]
    assert "SOURCE_NOT_FOUND" in runs["post"]["responses"]["404"]["description"]


# ---------------------------------------------------------------------------
# 本体工作台
# ---------------------------------------------------------------------------


def test_workbench_creates_saves_and_reloads_through_the_catalog(default_workspace):
    identity = _create("订单")
    assert identity.startswith("term:")

    saved = ok("PATCH", WORKBENCH, {
        "action": "save-entity", "id": identity, "revision": 1,
        "properties": [{"name": "订单编号", "role": "identifier"}, {"id": "amount", "name": "金额", "data_type": "number"}],
    })
    assert saved["revision"] == 2 and saved["mapping"] == {}
    assert [(prop["name"], prop["data_type"], prop["column_id"]) for prop in saved["properties"]] == [
        ("订单编号", "string", ""), ("金额", "number", ""),
    ]

    view = ok("PATCH", WORKBENCH, {"action": "save-view", "name": "销售", "members": [identity],
                                   "positions": {identity: {"x": 10, "y": 20}}})
    catalog = ok("GET", WORKBENCH)
    assert (catalog["workspace_id"], catalog["warnings"]) == ("default", [])
    assert [(item["id"], item["kind"], item["details"]["entity"]["revision"]) for item in catalog["items"]] == [
        (identity, "entity", 2),
    ]
    assert catalog["views"][0]["id"] == view["id"] and catalog["views"][0]["revision"] == 1
    assert catalog["views"][0]["members"] == [identity]
    assert catalog["views"][0]["positions"] == {identity: {"x": 10, "y": 20}}

    history = ok("GET", HISTORY)
    assert {item["action"] for item in history["items"]} == {"entity_create", "entity_save", "view_save"}
    assert history["limit"] == 100
    mine = ok("GET", f"{HISTORY}?id={identity}")
    assert {item["asset_id"] for item in mine["items"]} == {identity}


def test_workbench_rejects_actions_and_fields_it_does_not_accept(default_workspace):
    status, error = error_of("PATCH", WORKBENCH, {"action": "publish"})
    assert (status, error["code"], error["retryable"]) == (422, "VALIDATION_FAILED", False)
    assert issues(error) == {("body.action", "enum")}
    assert issues(error_of("PATCH", WORKBENCH, [])[1]) == {("body", "type")}
    # 三个只读操作从 PATCH 里拆出去了：旧的写法（action 是 history、preview、inspect-usage）不再接受
    for action in ("history", "preview", "inspect-usage"):
        assert issues(error_of("PATCH", WORKBENCH, {"action": action, "id": "term:x", "question": "q"})[1]) == {
            ("body.action", "enum"),
        }

    # 声明之外的字段（顶层的和嵌套里的）一律 422；某个操作自己的字段不能带到另一个操作里
    status, error = error_of("PATCH", WORKBENCH, {"action": "save-view", "name": "v", "members": [], "colour": "red"})
    assert issues(error) == {("body.members", "length"), ("body.colour", "unknown_field")}
    assert issues(error_of("PATCH", WORKBENCH, {"action": "save-view", "name": "v", "evidence": "依据"})[1]) == {
        ("body.members", "missing"), ("body.evidence", "unknown_field"),
    }
    assert issues(error_of("PATCH", WORKBENCH, {
        "action": "save-entity", "id": "term:x", "properties": [{"name": "a", "data_type": "geo", "colour": 1}],
    })[1]) == {("body.properties[0].data_type", "enum"), ("body.properties[0].colour", "unknown_field")}
    assert issues(error_of("PATCH", WORKBENCH, {"action": "create-knowledge", "kind": "metric", "name": "x",
                                                "definition": "y"})[1]) == {("body.kind", "enum")}
    assert issues(error_of("PATCH", WORKBENCH, {"action": "save-relation", "source": "a", "target": "b", "label": "l",
                                                "evidence": "e", "relation_type": "causes"})[1]) == {
        ("body.relation_type", "enum"),
    }


def test_workbench_saving_over_someone_elses_change_is_a_conflict(default_workspace):
    identity = _create("订单")
    ok("PATCH", WORKBENCH, {"action": "save-entity", "id": identity, "revision": 1, "properties": []})

    status, error = error_of("PATCH", WORKBENCH, {"action": "save-entity", "id": identity, "revision": 1,
                                                  "properties": [{"name": "晚到的修改"}]})
    assert (status, error["code"], error["retryable"]) == (409, "REVISION_CONFLICT", False)

    definition = {"action": "save-definition", "id": identity, "name": "订单", "definition": "改后的定义", "synonyms": []}
    status, error = error_of("PATCH", WORKBENCH, {**definition, "fingerprint": "别人改过之后的指纹"})
    assert (status, error["code"]) == (409, "REVISION_CONFLICT")
    fingerprint = ok("GET", WORKBENCH)["items"][0]["details"]["fingerprint"]
    updated = ok("PATCH", WORKBENCH, {**definition, "fingerprint": fingerprint})
    assert updated["id"] == identity and updated["term"]["definition"] == "改后的定义"

    # 引擎自己做的状态校验带原因返回 422
    status, error = error_of("PATCH", WORKBENCH, {"action": "save-view", "name": "v", "members": ["term:ghost"]})
    assert (status, error["code"], error["message"]) == (422, "VALIDATION_FAILED", "请选择当前工作空间可见的知识")

    view = ok("PATCH", WORKBENCH, {"action": "save-view", "name": "v", "members": [identity]})
    status, error = error_of("PATCH", WORKBENCH, {"action": "remove-view", "id": view["id"], "revision": 9})
    assert (status, error["code"]) == (409, "REVISION_CONFLICT")
    removed = ok("PATCH", WORKBENCH, {"action": "remove-view", "id": view["id"], "revision": view["revision"]})
    assert removed == {"id": view["id"], "removed": True, "workspace_id": "default"}
    assert ok("GET", WORKBENCH)["views"] == []


def test_workbench_results_do_not_carry_connection_information(default_workspace):
    order, customer = _create("订单"), _create("客户", "term")
    relation = ok("PATCH", WORKBENCH, {
        "action": "save-relation", "source": order, "target": customer, "label": "属于", "cardinality": "N:1",
        "evidence": "见 mysql://analyst:secret@10.0.0.9:3306/shop 里的外键",
    })
    assert "[连接信息已隐藏]" in relation["evidence"] and "secret" not in json.dumps(relation)
    edge = ok("GET", WORKBENCH)["edges"][0]
    assert (edge["source"], edge["target"], edge["label"], edge["editable"]) == (order, customer, "属于", True)


def test_workbench_history_lists_recent_changes(default_workspace):
    identity = _create("订单")
    view = ok("PATCH", WORKBENCH, {"action": "save-view", "name": "销售", "members": [identity]})
    everything = ok("GET", HISTORY)
    assert (everything["limit"], everything["workspace_id"]) == (100, "default")
    assert {item["action"] for item in everything["items"]} == {"entity_create", "view_save"}
    assert {item["asset_id"] for item in everything["items"]} == {identity, view["id"]}
    mine = ok("GET", f"{HISTORY}?id={identity}")
    assert {item["id"] for item in mine["items"]} <= {item["id"] for item in everything["items"]}
    assert {item["asset_id"] for item in mine["items"]} == {identity}
    assert all(set(item) == {"id", "asset_id", "title", "action", "at", "revision", "summary"}
               for item in mine["items"])

    # 不在这个工作空间里的知识没有历史；参数放在查询串里，不再接受旧写法的请求体
    status, error = error_of("GET", f"{HISTORY}?id=term:ghost")
    assert (status, error["code"], error["message"]) == (422, "VALIDATION_FAILED", "请选择当前可见知识")
    assert issues(error_of("GET", f"{HISTORY}?action=history&id={identity}")[1]) == {("action", "unknown_parameter")}
    assert issues(error_of("GET", f"{HISTORY}?id=a&id=b")[1]) == {("id", "repeated")}


def _map_order_entity(identity: str) -> None:
    """把实体映射到已发布的 orders 表：订单编号和金额两列。"""
    orders = next(table for table in ok("GET", WORKBENCH)["tables"] if table["name"].endswith("orders"))
    columns = {column["name"]: column["id"] for column in orders["columns"]}
    ok("PATCH", WORKBENCH, {
        "action": "save-entity", "id": identity, "revision": 1,
        "properties": [
            {"name": "订单编号", "data_type": "string", "role": "identifier", "column_id": columns["order_id"]},
            {"name": "金额", "data_type": "number", "column_id": columns["amount"]},
        ],
        "mapping": {
            "source_id": "src", "table_id": orders["id"], "snapshot_id": orders["snapshot_id"],
            "binding_generation": orders["binding_generation"], "identity_column_id": columns["order_id"],
            "grain": "每行一张订单", "evidence": "交易系统字典",
        },
    })


def test_workbench_preview_reads_the_mapped_columns_of_an_entity(collected, monkeypatch):
    identity = _create("订单")
    assert issues(error_of("GET", PREVIEW)[1]) == {("id", "missing")}
    status, error = error_of("GET", f"{PREVIEW}?id={identity}")
    assert (status, error["code"], error["message"]) == (422, "VALIDATION_FAILED", "请先保存并核对当前实体的来源映射")

    _map_order_entity(identity)
    reads = []

    def fake_read(body):
        reads.append(body)
        if body["operation"] == "context":
            return {"ok": True, "sql_dialect": "sqlite", "capabilities": {"query": True}}
        return {"ok": True, "rows": [["A-1", 9.5], ["http://user:secret@host/orders/2", 3]], "truncated": False,
                "data_scope": {"rows": 2}}

    # 来源数据的读取走已有的只读取数边界；这里只替身掉真正连库的那一步
    monkeypatch.setattr(access, "read", fake_read)
    data = ok("GET", f"{PREVIEW}?id={identity}")
    assert (data["columns"], data["rows"]) == (["order_id", "amount"], [["A-1", 9.5], ["[连接信息已隐藏]", 3]])
    assert (data["data_scope"], data["truncated"], data["limit"]) == ({"rows": 2}, False, 10)
    assert (data["source_id"], data["snapshot_id"]) == ("src", collected.run["current_snapshot_id"])
    # 查询由服务端按映射拼出来：只选已映射的列，最多 10 行，不接受调用方的 SQL
    assert reads[1]["operation"] == "query" and reads[1]["sql"].endswith('FROM "shop"."orders" LIMIT 10')
    assert "secret" not in json.dumps(data)
    assert issues(error_of("GET", f"{PREVIEW}?id={identity}&sql=DROP%20TABLE%20orders")[1]) == {
        ("sql", "unknown_parameter"),
    }


def test_workbench_inspect_usage_runs_the_retrieval_and_returns_what_it_would_use(collected, monkeypatch):
    asked = []

    def fake_context(question, source_ids=None):
        asked.append((question, source_ids))
        return {
            "route": "full_recall", "route_reasons": ["no term shortcut"], "shortcut": None, "warnings": ["w"],
            "packs": {
                "glossary": [{"term_id": "t1", "name": "金额"}],
                "metrics_candidates": [{"metric_key": "amount"}, {"metric_key": "total"}],
                "metrics_selected": [{"metric_key": "total"}],
                "knowledge_rules": [], "knowledge_assets": [], "ontology_context": {"entities": [], "relations": []},
                "schema_tables": [
                    {
                        "table": "orders", "source_id": "src", "snapshot_id": "s",
                        "columns": [{"name": "amount"}], "x": 1,
                    },
                ],
            },
        }

    # 召回本身是分析模块的能力；这里只替身掉它，检验接口怎么呈现召回结果、怎么校验入参
    monkeypatch.setattr(analysis_service, "build_context", fake_context)
    data = ok("POST", INSPECT_USAGE, {"question": "上个月订单金额"})
    assert asked == [("上个月订单金额", None)]
    assert (data["question"], data["route"], data["route_reasons"], data["shortcut"], data["warnings"]) == (
        "上个月订单金额", "full_recall", ["no term shortcut"], None, ["w"],
    )
    # 候选里出现过的指标不重复列；表只保留约定的四个字段
    assert (data["terms"], data["metrics"], data["rules"], data["knowledge"]) == (
        [{"term_id": "t1", "name": "金额"}], [{"metric_key": "amount"}, {"metric_key": "total"}], [], [],
    )
    assert data["tables"] == [
        {"table": "orders", "source_id": "src", "snapshot_id": "s", "columns": [{"name": "amount"}]},
    ]
    assert (data["executed_sql"], data["answer_generated"]) == (False, False)

    ok("POST", INSPECT_USAGE, {"question": "q", "source_ids": ["src"]})
    assert asked[-1] == ("q", ["src"])
    status, error = error_of("POST", INSPECT_USAGE, {"question": "q", "source_ids": ["ghost"]})
    assert (status, error["code"], error["message"]) == (422, "VALIDATION_FAILED", "数据源不在当前工作空间")
    assert issues(error_of("POST", INSPECT_USAGE, {})[1]) == {("body.question", "missing")}
    assert issues(error_of("POST", INSPECT_USAGE, {"question": "", "action": "inspect-usage"})[1]) == {
        ("body.question", "length"), ("body.action", "unknown_field"),
    }
    status, error = error_of("POST", INSPECT_USAGE, {"question": "   "})
    assert (status, error["message"]) == (422, "验证问题需要填写有效文本（最多 2000 字）")


def test_workbench_reads_need_only_the_read_capability(default_workspace, monkeypatch):
    identity = _create("订单")
    monkeypatch.setattr(analysis_service, "build_context", lambda question, source_ids=None: {"route": "full_recall"})
    monkeypatch.setattr(semantic.actions, "preview", lambda item, catalog: {"columns": ["order_id"], "rows": [["A-1"]]})
    reader = Principal("reader", capabilities=frozenset({"semantic:read"}))

    def as_reader(method, path, body=None) -> int:
        status, payload = call_on(ROUTER, method, path, body, principal=reader)
        assert "error" not in payload, payload
        return status

    # 只有读取能力的调用方能用三个只读操作（都不带幂等键），但改不了工作台
    assert as_reader("GET", f"{HISTORY}?id={identity}") == 200
    assert as_reader("POST", INSPECT_USAGE, {"question": "q"}) == 200
    assert as_reader("GET", f"{PREVIEW}?id={identity}") == 200
    status, payload = call_on(ROUTER, "PATCH", WORKBENCH, {"action": "save-view", "name": "v", "members": [identity]},
                              principal=reader)
    assert status == 403 and payload["error"]["code"] == "ACCESS_DENIED"


# ---------------------------------------------------------------------------
# 语义浏览、字段资料、召回
# ---------------------------------------------------------------------------


def test_browse_walks_pages_with_the_cursor_and_echoes_the_page(default_workspace, monkeypatch):
    rows = [f"row-{index}" for index in range(5)]
    asked = []

    def fake_browse(view, **options):
        asked.append((view, options))
        page, size = options["page"], options["page_size"]
        return {"items": rows[(page - 1) * size: page * size], "total": len(rows), "page": page,
                "page_size": size, "sources": [], "warnings": []}

    monkeypatch.setattr(semantic, "browse", fake_browse)
    path = f"{BROWSE}?view=documents&q=订单&page_size=2"
    first = ok("GET", path)
    assert (first["items"], first["total"], first["page"], first["page_size"]) == (rows[:2], 5, 1, 2)
    assert first["next_page_token"] and first["sources"] == []
    assert asked == [("documents", {"source_id": "", "query": "订单", "kind": "", "page": 1, "page_size": 2,
                                    "focus": "", "field_id": "", "sort": "updated", "table_id": ""})]

    second = ok("GET", f"{path}&page_token={first['next_page_token']}")
    assert (second["items"], second["page"], second["page_size"]) == (rows[2:4], 2, 2)
    third = ok("GET", f"{path}&page_token={second['next_page_token']}")
    assert (third["items"], third["next_page_token"]) == (rows[4:], "")


def test_browse_cursor_cannot_be_reused_with_other_filters(default_workspace, monkeypatch):
    monkeypatch.setattr(semantic, "browse", lambda view, **options: {"items": ["x"], "total": 9})
    token = ok("GET", f"{BROWSE}?page_size=1")["next_page_token"]
    for changed in (f"{BROWSE}?page_size=1&source_id=src&page_token={token}",
                    f"{BROWSE}?page_size=1&kind=term&page_token={token}",
                    f"{BROWSE}?page_size=1&page_token=not-a-cursor"):
        status, error = error_of("GET", changed)
        assert (status, error["code"]) == (400, "INVALID_PAGE_TOKEN")


def test_browse_no_longer_accepts_page_parameters_or_unknown_values(default_workspace):
    assert issues(error_of("GET", f"{BROWSE}?page=2")[1]) == {("page", "unknown_parameter")}
    assert issues(error_of("GET", f"{BROWSE}?limit=5")[1]) == {("limit", "unknown_parameter")}
    assert issues(error_of("GET", f"{BROWSE}?page_size=0")[1]) == {("page_size", "range")}
    assert issues(error_of("GET", f"{BROWSE}?view=maps")[1]) == {("view", "enum")}
    assert issues(error_of("GET", f"{BROWSE}?sort=size")[1]) == {("sort", "enum")}


def test_browse_focus_returns_the_whole_neighbourhood(default_workspace, monkeypatch):
    monkeypatch.setattr(semantic, "browse", lambda view, **options: {
        "items": ["a", "b", "c"], "total": 3, "page": 1, "page_size": 3, "neighborhood_total": 3,
    })
    data = ok("GET", f"{BROWSE}?focus=a&page_size=1")
    assert (data["items"], data["neighborhood_total"], data["next_page_token"]) == (["a", "b", "c"], 3, "")
    assert (data["page"], data["page_size"]) == (1, 1)


def test_browse_reads_the_published_objects(collected):
    names, token = set(), ""
    while True:
        page = ok("GET", f"{BROWSE}?kind=table&page_size=1" + (f"&page_token={token}" if token else ""))
        names |= {item["label"] for item in page["items"]}
        token = page["next_page_token"]
        if not token:
            break
    assert names == {"orders", "customers"} and page["total"] == 2
    tables = ok("GET", f"{BROWSE}?view=tables&source_id=src")
    assert {(item["name"], item["field_count"]) for item in tables["items"]} == {("orders", 3), ("customers", 2)}
    assert tables["sources"] == [{"id": "src", "name": "交易库"}] and tables["next_page_token"] == ""


def test_browse_rejects_unavailable_sources_and_tables(default_workspace, source):
    assert_source_gone("GET", f"{BROWSE}?source_id=ghost")
    conn = _connect()
    try:
        _exec(conn, "UPDATE dw_datasources SET enabled=0 WHERE source_id=?", ("src",))
        conn.commit()
    finally:
        conn.close()
    assert_source_gone("GET", f"{BROWSE}?source_id=src")

    status, error = error_of("GET", f"{BROWSE}?view=table-profile&table_id=tbl:none")
    assert (status, error["code"], error["message"]) == (422, "VALIDATION_FAILED", "请选择当前已发布的数据表")
    status, error = error_of("GET", "/v1/workspaces/ghost/semantic/browse")
    assert (status, error["code"]) == (404, "WORKSPACE_NOT_FOUND")


def test_field_context_says_when_nothing_is_published_yet(source):
    data = ok("POST", FIELD_CONTEXT, {"source_id": "src", "tables": [{"table": "orders", "columns": ["amount"]}]})
    assert (data["source_id"], data["source_type"]) == ("src", "sqlite")
    assert data["semantic_versions"]["snapshots"] == [] and data["packs"]["schema_tables"] == []
    assert data["warnings"] == ["field_profiles_missing_snapshot"]
    assert_source_gone("POST", FIELD_CONTEXT, {"source_id": "ghost", "tables": []})


def test_field_context_reads_the_selected_columns_of_the_published_snapshot(collected):
    data = ok("POST", FIELD_CONTEXT, {"source_id": "src", "tables": [
        {"table": "shop.orders", "columns": ["amount", "order_id", "ghost"]},
    ]})
    assert data["semantic_versions"]["snapshots"] == [
        {"source_id": "src", "snapshot_id": collected.run["current_snapshot_id"]},
    ]
    assert data["warnings"] == []
    table = data["packs"]["schema_tables"][0]
    assert (table["table"], [column["name"] for column in table["columns"]]) == ("orders", ["order_id", "amount"])
    # 没有采集画像的列如实说明，不编造数据
    assert data["packs"]["schema_tables"][0]["columns"][0]["field_context"]["status"] == "missing"


def test_field_context_validates_its_tables(collected):
    assert issues(error_of("POST", FIELD_CONTEXT, {"source_id": "src"})[1]) == {("body.tables", "missing")}
    assert issues(error_of("POST", FIELD_CONTEXT, {"source_id": "src", "tables": "orders"})[1]) == {
        ("body.tables", "type"),
    }
    assert issues(error_of("POST", FIELD_CONTEXT, {"source_id": "src", "tables": [{"table": "orders", "columns": [
        "amount", 1,
    ]}]})[1]) == {("body.tables[0].columns[1]", "type")}
    assert issues(error_of("POST", FIELD_CONTEXT, {"source_id": "src", "tables": [{"table": "orders", "columns": [
        "amount"], "schema": "shop",
    }]})[1]) == {("body.tables[0].schema", "unknown_field")}
    too_many = [{"table": "orders", "columns": ["amount"]}] * 11
    assert issues(error_of("POST", FIELD_CONTEXT, {"source_id": "src", "tables": too_many})[1]) == {
        ("body.tables", "length"),
    }
    # 旧接口的可选 db_ref 不再接受：数据源按地址里的工作空间解析
    assert issues(error_of("POST", FIELD_CONTEXT, {"source_id": "src", "db_ref": "sqlite://x", "tables": []})[1]) == {
        ("body.db_ref", "unknown_field"),
    }
    status, error = error_of("POST", FIELD_CONTEXT, {"source_id": "src", "tables": [{"table": "ghost", "columns": []}]})
    assert (status, error["code"], error["message"]) == (
        422, "VALIDATION_FAILED", "selected table is absent or ambiguous in published snapshot",
    )


def test_value_matches_and_vector_recall_need_a_source_and_a_question(source, collection, monkeypatch):
    # 测试不能依赖开发机上的向量服务配置：通道一律当作不可用
    monkeypatch.setattr(embedding, "emb_available", lambda: False)
    for name in ("value-matches", "vector-recall"):
        assert issues(error_of("GET", f"{BASE}/{name}?source_id=src")[1]) == {("q", "missing")}
        assert issues(error_of("GET", f"{BASE}/{name}?q=x")[1]) == {("source_id", "missing")}
        assert issues(error_of("GET", f"{BASE}/{name}?source_id=src&q=x&limit=0")[1]) == {("limit", "range")}
        assert issues(error_of("GET", f"{BASE}/{name}?source_id=src&q=x&db_ref=sqlite://x")[1]) == {
            ("db_ref", "unknown_parameter"),
        }
        assert_source_gone("GET", f"{BASE}/{name}?source_id=ghost&q=x")

    assert ok("GET", f"{BASE}/value-matches?source_id=src&q=华东") == {
        "source_id": "src", "values": [], "ambiguous": [], "warnings": [], "workspace_id": "default",
    }
    # 通道用不了时 tables 为空，并在 warnings 里说明原因：调用方不能把它当成「没有相近的表」
    recalled = ok("GET", f"{BASE}/vector-recall?source_id=src&q=订单")
    assert (recalled["tables"], recalled["query_vectors"], recalled["warnings"]) == ([], [], ["emb_index_empty"])
    collection.start()
    recalled = ok("GET", f"{BASE}/vector-recall?source_id=src&q=订单")
    assert (recalled["tables"], recalled["query_vectors"], recalled["warnings"]) == ([], [], ["emb_unavailable"])


# ---------------------------------------------------------------------------
# 结构采集任务
# ---------------------------------------------------------------------------


def test_runs_are_listed_with_a_cursor_inside_the_latest_200(default_workspace):
    created = set()
    for index in range(205):
        run_id, parity = f"run-{index:03d}", "even" if index % 2 == 0 else "odd"
        created.add(run_id)
        repository.create_run(run_id, parity, "manual", {})

    whole = ok("GET", f"{RUNS}?page_size=200")
    listed = {run["run_id"] for run in whole["items"]}
    # 存储层一次最多给 200 条：列表只覆盖最近 200 条，并明说还有更早的没有列出
    assert len(whole["items"]) == len(listed) == whole["total"] == 200 and listed < created
    assert whole["truncated"] is True and whole["next_page_token"] == ""

    # 不足 200 条时 total 是准确数，也不带 truncated；按数据源筛选的结果用游标翻到底
    token, first_token, seen = "", "", []
    for expected in (50, 50, 3):
        page = ok("GET", f"{RUNS}?source_id=even&page_size=50" + (f"&page_token={token}" if token else ""))
        seen += [run["run_id"] for run in page["items"]]
        assert len(page["items"]) == expected and page["total"] == 103 and "truncated" not in page
        assert {run["source_id"] for run in page["items"]} == {"even"}
        token, first_token = page["next_page_token"], first_token or page["next_page_token"]
    assert token == "" and len(seen) == len(set(seen)) == 103

    # 不带筛选时每页 50 条：翻到窗口的最后一页才标 truncated
    token, flags = "", []
    while True:
        page = ok("GET", f"{RUNS}?page_size=50" + (f"&page_token={token}" if token else ""))
        flags.append(page.get("truncated"))
        token = page["next_page_token"]
        if not token:
            break
    assert flags == [None, None, None, True]

    # 游标和筛选条件绑定：换了数据源再翻页要从头开始
    status, error = error_of("GET", f"{RUNS}?source_id=odd&page_size=50&page_token={first_token}")
    assert (status, error["code"]) == (400, "INVALID_PAGE_TOKEN")
    assert issues(error_of("GET", f"{RUNS}?limit=5")[1]) == {("limit", "unknown_parameter")}


def test_default_sized_pages_walk_to_the_end_with_the_cursor(default_workspace):
    for index in range(60):
        repository.create_run(f"run-{index:02d}", "src", "manual", {})
    seen, token = [], ""
    while True:
        page = ok("GET", RUNS + (f"?page_token={token}" if token else ""))
        seen += [run["run_id"] for run in page["items"]]
        token = page["next_page_token"]
        if not token:
            break
    assert len(seen) == len(set(seen)) == 60 and page["total"] == 60 and "truncated" not in page


def test_run_is_wrapped_and_an_unknown_run_is_not_found(default_workspace):
    repository.create_run("run-1", "src", "binding", {"schemas": []})
    run = ok("GET", f"{RUNS}/run-1")["run"]
    assert (run["run_id"], run["source_id"], run["trigger_type"], run["status"]) == (
        "run-1", "src", "binding", "queued",
    )
    assert "diagnostics" not in run

    repository.update_run("run-1", status="failed", error_json='{"type": "ValueError", "phase": "collect"}')
    assert set(ok("GET", f"{RUNS}/run-1")) == {"run", "workspace_id"}
    assert ok("GET", f"{RUNS}/run-1")["run"]["diagnostics"] == {"type": "ValueError", "phase": "collect"}

    status, error = error_of("GET", f"{RUNS}/ghost")
    assert (status, error["code"]) == (404, "NOT_FOUND")


def test_start_run_needs_an_idempotency_key_and_replays(default_workspace, source, monkeypatch):
    asked = []

    def fake_start(data, synchronous=False):
        asked.append((data, synchronous))
        return {"run_id": "run-1", "status": "queued"}

    monkeypatch.setattr(service, "start_run", fake_start)
    status, error = error_of("POST", RUNS, {"source_id": "src"})
    assert (status, error["code"]) == (400, "IDEMPOTENCY_KEY_REQUIRED") and asked == []

    status, payload = call("POST", RUNS, {"source_id": "src"}, {"Idempotency-Key": "start-1"})
    assert status == 202 and payload["data"] == {"run_id": "run-1", "status": "queued", "workspace_id": "default"}
    # 没传的可选项按约定填好缺省值再交给业务层；synchronous 只决定业务层怎么执行，不属于任务数据
    assert asked == [({"source_id": "src", "trigger_type": "manual", "schemas": [], "include_profile": True,
                       "profile_max_columns_per_table": 20, "profile_top_k": 10, "profile_sample_rows": 10000,
                       "run_id": ""}, False)]

    again = call("POST", RUNS, {"source_id": "src"}, {"Idempotency-Key": "start-1"})
    assert again[0] == 202 and again[1]["data"] == payload["data"] and len(asked) == 1
    status, error = error_of("POST", RUNS, {"source_id": "src", "trigger_type": "binding"},
                             {"Idempotency-Key": "start-1"})
    assert (status, error["code"]) == (409, "IDEMPOTENCY_CONFLICT") and len(asked) == 1

    # 替身返回的任务还没执行完（queued）：即使是同步请求，也只有当场执行完才返回 200
    status, payload = call("POST", RUNS, {"source_id": "src", "synchronous": True, "schemas": ["shop"]},
                           {"Idempotency-Key": "start-2"})
    assert status == 202 and asked[-1] == (
        {"source_id": "src", "trigger_type": "manual", "schemas": ["shop"], "include_profile": True,
         "profile_max_columns_per_table": 20, "profile_top_k": 10, "profile_sample_rows": 10000, "run_id": ""}, True,
    )


def test_start_run_returns_200_only_when_a_synchronous_run_finished(default_workspace, source, monkeypatch):
    """同步采集当场执行完才算完成（200）；转后台的，或者撞上正在运行的任务的，都是 202。"""
    monkeypatch.setattr(service, "_running_sources", {})

    class InlineThread:
        """转后台的分支照常走，只是「线程」当场执行，结果可以确定地断言。"""

        def __init__(self, target, args=(), name=None, daemon=False):
            self.target, self.args = target, args

        def start(self):
            self.target(*self.args)

    monkeypatch.setattr(service, "threading", SimpleNamespace(Thread=InlineThread))

    # 签名和业务层的 _execute 一致：(工作空间, 数据源行, 任务编号, 采集选项, 图适配器)
    def execute(_workspace_id, source_row, run_id, _options, _adapter, outcome=None):
        service._running_sources.pop(("default", source_row["source_id"]), None)
        if outcome:
            repository.update_run(run_id, status=outcome)

    for key, options, outcome in (("async", {}, "queued"), ("sync", {"synchronous": True}, "published"),
                                  ("sync-failed", {"synchronous": True}, "failed")):
        monkeypatch.setattr(service, "_execute", lambda *args, outcome=outcome: execute(*args, outcome=outcome))
        status, payload = call("POST", RUNS, {"source_id": "src", **options}, {"Idempotency-Key": key})
        # 转后台的任务在请求返回时还没执行；同步的当场执行完，成败都算完成
        assert (status, payload["data"]["status"]) == (202 if not options else 200, outcome)

    # 同一把幂等键重放，拿回的是当时那个状态码和结果
    again = call("POST", RUNS, {"source_id": "src", "synchronous": True}, {"Idempotency-Key": "sync"})
    assert again[0] == 200 and again[1]["data"]["status"] == "published"

    repository.create_run("run-running", "src", "manual", {})
    repository.update_run("run-running", status="running")
    service._running_sources[("default", "src")] = "run-running"
    status, payload = call("POST", RUNS, {"source_id": "src", "synchronous": True}, {"Idempotency-Key": "busy"})
    assert (status, payload["data"]["run_id"], payload["data"]["status"]) == (202, "run-running", "running")


def test_start_run_validates_the_body_before_creating_a_run(default_workspace, source):
    bodies = [
        ({"trigger_type": "manual"}, {("body.source_id", "missing")}),
        ({"source_id": "src", "schemas": ["a", "b", "c", "d"]}, {("body.schemas", "length")}),
        ({"source_id": "src", "schemas": "shop"}, {("body.schemas", "type")}),
        ({"source_id": "src", "profile_top_k": 500}, {("body.profile_top_k", "range")}),
        ({"source_id": "src", "profile_sample_rows": 10}, {("body.profile_sample_rows", "range")}),
        ({"source_id": "src", "synchronous": "yes"}, {("body.synchronous", "type")}),
        ({"source_id": "src", "db_ref": "sqlite://x"}, {("body.db_ref", "unknown_field")}),
    ]
    for body, expected in bodies:
        status, error = error_of("POST", RUNS, body, {"Idempotency-Key": "invalid"})
        assert (status, error["code"]) == (422, "VALIDATION_FAILED"), body
        assert issues(error) == expected, body
    # source_id 的约定沿用业务层：去掉首尾空白后不能为空
    status, error = error_of("POST", RUNS, {"source_id": "   "}, {"Idempotency-Key": "blank"})
    assert (status, error["code"], error["message"]) == (422, "VALIDATION_FAILED", "source_id is required")
    assert repository.list_runs(None, 10) == []

    status, error = error_of("POST", RUNS, {"source_id": "ghost"}, {"Idempotency-Key": "ghost"})
    assert (status, error["code"]) == (404, "SOURCE_NOT_FOUND")
    conn = _connect()
    try:
        _exec(conn, "UPDATE dw_datasources SET enabled=0 WHERE source_id=?", ("src",))
        conn.commit()
    finally:
        conn.close()
    assert_source_gone("POST", RUNS, {"source_id": "src"}, {"Idempotency-Key": "disabled"})
    assert error_of("POST", "/v1/workspaces/ghost/semantic/runs", {"source_id": "src"},
                    {"Idempotency-Key": "ghost-workspace"})[0] == 404


def test_collection_publishes_the_snapshot_and_its_changes_together(collected):
    run = collected.run
    assert (run["status"], run["trigger_type"], run["source_id"]) == ("published", "manual", "src")
    assert run["diagnostics"]["impact"] == {"status": "ok"}
    assert run["diagnostics"]["graph"] == {"status": "unavailable", "reason": "graph_projection_disabled"}
    snapshot = repository.latest_published_snapshot("src")
    assert snapshot.snapshot_id == run["current_snapshot_id"]
    assert {table.name for table in snapshot.tables} == {"orders", "customers"}
    # 变化事件和已发布的快照一起提交，读取接口立刻能看到
    assert {event["change_type"] for event in repository.list_change_events("src")} == {"added"}
    assert {item["name"] for item in ok("GET", f"{BROWSE}?view=tables")["items"]} == {"orders", "customers"}


def test_failed_impact_propagation_rolls_the_publish_back(collection, monkeypatch):
    published = collection.start()
    events = len(repository.list_change_events("src"))

    def fail(*_args, **_kwargs):
        raise RuntimeError("private-driver-details")

    monkeypatch.setattr(service.impact, "propagate", fail)
    failed = collection.start()
    assert failed["status"] == "failed" and failed["diagnostics"]["phase"] == "impact"
    # 新快照和它的变化事件一起回滚：上一次发布的快照仍然有效
    assert repository.latest_published_snapshot("src").snapshot_id == published["current_snapshot_id"]
    assert len(repository.list_change_events("src")) == events
    assert {item["name"] for item in ok("GET", f"{BROWSE}?view=tables")["items"]} == {"orders", "customers"}
    assert sorted(run["status"] for run in ok("GET", RUNS)["items"]) == ["failed", "published"]


# ---------------------------------------------------------------------------
# 表之间的关联
# ---------------------------------------------------------------------------


def test_joins_need_a_source_and_report_when_nothing_is_published(source):
    # 不带版本按活表读（F_44）；source_id 仍是必填
    assert ok("GET", f"{JOINS}?source_id=src") == {
        "items": [], "next_page_token": "", "total": 0, "snapshot_id": None,
        "workspace_id": "default", "release_id": "",
    }
    # 发布需要一个正式资产；工作台实体即是 ontology_workbench 分节
    _create("订单")
    release_id = _publish_release()
    assert issues(error_of("GET", JOINS)[1]) == {("source_id", "missing")}
    assert issues(error_of("GET", f"{JOINS}?release_id={release_id}&source_id=src&status=maybe")[1]) == {
        ("status", "enum")}
    assert issues(error_of("GET", f"{JOINS}?release_id={release_id}&source_id=src&level=")[1]) == {("level", "enum")}
    assert issues(error_of("GET", f"{JOINS}?release_id={release_id}&source_id=src&limit=5")[1]) == {
        ("limit", "unknown_parameter")}
    assert ok("GET", f"{JOINS}?release_id={release_id}&source_id=src") == {
        "items": [], "next_page_token": "", "total": 0, "snapshot_id": None,
        "workspace_id": "default", "release_id": release_id,
    }
    status, error = error_of("GET", f"{JOINS}?release_id=rel_none&source_id=src")
    assert (status, error["code"]) == (404, "RELEASE_NOT_FOUND")


def test_joins_follow_the_latest_snapshot(collected):
    _create("订单")
    release_id = _publish_release()
    page = ok("GET", f"{JOINS}?release_id={release_id}&source_id=src")
    assert (page["snapshot_id"], page["total"], page["next_page_token"]) == (
        collected.run["current_snapshot_id"], 1, "",
    )
    assert page["release_id"] == release_id
    join = page["items"][0]
    assert (join["status"], join["level"], join["cardinality"], join["usable_for_generation"]) == (
        "candidate", "declared", "N:1", False,
    )
    assert (join["left_table_id"], join["right_table_id"]) == (
        "tbl:sqlite:src:shop.orders", "tbl:sqlite:src:shop.customers",
    )
    for filters in ("status=verified", "level=inferred"):
        assert ok("GET", f"{JOINS}?release_id={release_id}&source_id=src&{filters}")["items"] == []


def test_confirm_join_takes_the_join_from_the_path_and_the_rest_from_the_body(collected):
    _create("订单")
    base_release = _publish_release("join-base")
    join_id = ok("GET", f"{JOINS}?release_id={base_release}&source_id=src")["items"][0]["join_node_id"]
    target = f"{JOINS}/{join_id}:confirm"
    body = {"source_id": "src", "status": "verified", "confirmed_by": "analyst", "note": "核对过"}

    status, error = error_of("POST", target, body)
    assert (status, error["code"]) == (400, "IDEMPOTENCY_KEY_REQUIRED")
    # 旧接口把关联编号放在请求体里；现在编号在地址里，请求体里再出现就是未知字段
    status, error = error_of("POST", target, {**body, "join_node_id": join_id})
    assert (status, error["code"]) == (422, "VALIDATION_FAILED")
    assert issues(error) == {("body.join_node_id", "unknown_field")}
    assert issues(error_of("POST", target, {**body, "status": "maybe"})[1]) == {("body.status", "enum")}

    confirmed = ok("POST", target, body, {"Idempotency-Key": "confirm-1"})
    assert confirmed["existed_in_snapshot"] is True
    assert (confirmed["join"]["join_node_id"], confirmed["join"]["status"], confirmed["join"]["note"]) == (
        join_id, "verified", "核对过",
    )
    # 确认写的是覆盖层；已发布的版本内容固定，不随后续确认变化
    assert ok("GET", f"{JOINS}?release_id={base_release}&source_id=src&status=verified")["items"] == []
    assert len(ok("GET", f"{JOINS}?release_id={base_release}&source_id=src&status=candidate")["items"]) == 1
    # 不带版本的活读跟随实时确认状态（F_44）：刚确认的关联立刻是 verified，不再是 candidate。
    # 固定版本不随后续确认变化，活读必须变化——两者同时成立才算「实时」
    live_verified = ok("GET", f"{JOINS}?source_id=src&status=verified")["items"]
    assert [item["join_node_id"] for item in live_verified] == [join_id]
    assert ok("GET", f"{JOINS}?source_id=src&status=candidate")["items"] == []
    # 确认之后再发布：新版本带确认结果（verified 升声明级、可用于生成）
    verified_release = _publish_release("join-verified")
    listed = ok("GET", f"{JOINS}?release_id={verified_release}&source_id=src&status=verified")["items"]
    assert [(item["join_node_id"], item["usable_for_generation"]) for item in listed] == [(join_id, True)]
    assert ok("GET", f"{JOINS}?release_id={verified_release}&source_id=src&status=candidate")["items"] == []

    ok("POST", target, {**body, "status": "rejected"}, {"Idempotency-Key": "reject-1"})
    rejected_release = _publish_release("join-rejected")
    assert rejected_release not in {base_release, verified_release}
    assert not ok("GET", f"{JOINS}?release_id={rejected_release}&source_id=src")["items"]
    assert not ok("GET", f"{JOINS}?source_id=src")["items"]
    assert ok("GET", f"{JOINS}?release_id={verified_release}&source_id=src")["items"] == listed

    # 关联不在最新快照里，或数据源还没有已发布的快照：不落库，按校验失败说明原因
    for key, path, request, message in (
        ("no-such-join", f"{JOINS}/jp:ghost:confirm", body, "不在 src 最新快照内"),
        ("no-snapshot", target, {**body, "source_id": "ghost"}, "尚无 published 快照"),
    ):
        status, error = error_of("POST", path, request, {"Idempotency-Key": key})
        assert (status, error["code"]) == (422, "VALIDATION_FAILED") and message in error["message"]


# ---------------------------------------------------------------------------
# 失败的翻译
# ---------------------------------------------------------------------------


def test_other_permission_failures_stay_forbidden(default_workspace, monkeypatch):
    def forbidden(*_args, **_kwargs):
        raise PermissionError("没有权限读取这个数据源")

    monkeypatch.setattr(semantic, "browse", forbidden)
    status, error = error_of("GET", BROWSE)
    assert (status, error["code"], error["message"]) == (403, "ACCESS_DENIED", "没有权限读取这个数据源")


def test_unexpected_failures_do_not_leak_details(default_workspace, monkeypatch):
    def broken(*_args, **_kwargs):
        raise RuntimeError("sqlite://admin:secret@10.0.0.1/meta")

    monkeypatch.setattr(service, "list_runs", broken)
    status, payload = call("GET", RUNS)
    assert status == 500 and payload["error"]["code"] == "INTERNAL_ERROR"
    assert payload["error"]["retryable"] is False and "secret" not in json.dumps(payload)
