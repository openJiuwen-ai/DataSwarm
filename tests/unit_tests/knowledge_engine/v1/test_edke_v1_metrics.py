# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""/v1 的指标接口。

工作空间解析、元库建表，以及指标、修订、发布批次、查询追溯的存取都走真实的引擎业务函数，元库是测试进程
自己的临时 sqlite。外部依赖用替身：召回、模型、业务库取数、Ossie 导入、发布和语义图投影。

每个接口的响应都对着它的声明核对：OpenAPI 文档是从声明导出的，dwcli、技能脚本和前端都按文档取字段。
"""

from __future__ import annotations

import itertools
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlencode

import pytest

from dataswarm.knowledge.engine.access.connectors import errors as connector
from dataswarm.knowledge.engine.analysis import context_pack, recall
from dataswarm.knowledge.engine.common import workspace_context, workspace_store
from dataswarm.knowledge.engine.common.schema.ensure import ensure_system_schema
from dataswarm.knowledge.engine.knowledge.roads import RoadResult
from dataswarm.knowledge.engine.metrics import semantic_link, service, store, versioning
from dataswarm.knowledge.engine.metrics.errors import (
    BindingUnbound,
    CapabilityUnavailable,
    DefinitionError,
    ErrorCode,
    LLMUnavailable,
    MetricError,
    MetricNotFound,
    OssieSchemaError,
    PermissionDenied,
    ProjectionConflict,
    ProjectionError,
    ProjectionRequired,
    ProjectionStale,
    QueryPlanError,
    ReleaseNotFound,
    SchemaChanged,
    SemanticaDisabled,
    SemanticContextEmpty,
    SemanticStoreError,
    SqlValidationError,
    TransientError,
)
from dataswarm.knowledge.engine.metrics.model import Release
from dataswarm.knowledge.engine.release import context as pin_context
from dataswarm.knowledge.engine.release import protocol
from dataswarm.knowledge.service.v1 import errors, retired
from dataswarm.knowledge.service.v1.domains import metrics
from dataswarm.knowledge.service.v1.request import Principal
from dataswarm.knowledge.service.v1.router import ROUTER
from dataswarm.knowledge.service.v1.schema import Field
from tests.unit_tests.knowledge_engine.v1.edke_helpers import call, call_on, data_of, import_release_package

#: 指标接口的地址模板；调用时把 ``{workspace_id}`` 换成 ``default``
TEMPLATE = "/v1/workspaces/{workspace_id}/metrics"
BASE = "/v1/workspaces/default/metrics"
INVENTORY = Path(__file__).with_name("legacy_routes.txt")
OSSIE_EXAMPLE = Path(__file__).resolve().parents[4] / "dataswarm" / "resources" / "ossie" / "commerce-metrics.example.yaml"
RETIRED = "POST /api/dataagent/metrics/v2/reprojects"

#: (旧地址, 取代它的 /v1 接口)，与映射表「指标」一节一致。旧的术语绑定接口同时承担绑定和解绑，
#: 所以一条旧地址对应两个接口
TAKEN_OVER = {
    ("GET /api/dataagent/metrics/v2/health", "GET /v1/workspaces/{workspace_id}/metrics/health"),
    ("GET /api/dataagent/metrics/v2/recall", "GET /v1/workspaces/{workspace_id}/metrics/recall"),
    ("GET /api/dataagent/metrics/v2/metrics", "GET /v1/workspaces/{workspace_id}/metrics"),
    ("POST /api/dataagent/metrics/v2/metrics", "POST /v1/workspaces/{workspace_id}/metrics"),
    ("GET /api/dataagent/metrics/v2/metrics/{key}",
     "GET /v1/workspaces/{workspace_id}/metrics/{metric_key}"),
    ("POST /api/dataagent/metrics/v2/metrics/{key}/update",
     "PATCH /v1/workspaces/{workspace_id}/metrics/{metric_key}"),
    ("POST /api/dataagent/metrics/v2/metrics/{key}/delete",
     "DELETE /v1/workspaces/{workspace_id}/metrics/{metric_key}"),
    ("POST /api/dataagent/metrics/v2/metrics/{key}/revisions",
     "POST /v1/workspaces/{workspace_id}/metrics/{metric_key}/revisions"),
    ("GET /api/dataagent/metrics/v2/metrics/{key}/terms",
     "GET /v1/workspaces/{workspace_id}/metrics/{metric_key}/terms"),
    ("POST /api/dataagent/metrics/v2/metrics/{key}/terms",
     "POST /v1/workspaces/{workspace_id}/metrics/{metric_key}/terms:bind"),
    ("POST /api/dataagent/metrics/v2/metrics/{key}/terms",
     "POST /v1/workspaces/{workspace_id}/metrics/{metric_key}/terms:unbind"),
    ("GET /api/dataagent/metrics/v2/metrics/{key}/context",
     "GET /v1/workspaces/{workspace_id}/metrics/{metric_key}/context"),
    ("POST /api/dataagent/metrics/v2/ossie/import",
     "POST /v1/workspaces/{workspace_id}/metrics:import-ossie"),
    ("GET /api/dataagent/metrics/v2/releases", "GET /v1/workspaces/{workspace_id}/metrics/releases"),
    ("POST /api/dataagent/metrics/v2/releases/publish",
     "POST /v1/workspaces/{workspace_id}/metrics/releases:publish"),
    ("POST /api/dataagent/metrics/v2/concept-map/{id}/confirm",
     "POST /v1/workspaces/{workspace_id}/metrics/concept-maps/{mapping_id}:confirm"),
    ("POST /api/dataagent/metrics/v2/query", "POST /v1/workspaces/{workspace_id}/metrics:query"),
    ("POST /api/dataagent/metrics/v2/explore", "POST /v1/workspaces/{workspace_id}/metrics:explore"),
    ("GET /api/dataagent/metrics/v2/query-log", "GET /v1/workspaces/{workspace_id}/metrics/query-log"),
    ("POST /api/dataagent/metrics/v2/query-log/{id}/feedback",
     "POST /v1/workspaces/{workspace_id}/metrics/query-log/{query_id}:feedback"),
}

#: 有副作用的 POST：地址后缀、请求体，以及它们各自调用的业务函数
WRITES = [
    ("POST", "", {"metric_key": "a.b", "name": "B", "target_db_type": "sqlite"}, versioning, "create_metric"),
    ("POST", "/a.b/revisions", {"target_db_type": "sqlite", "expression": "SUM(x.y)"}, versioning, "create_revision"),
    ("POST", "/a.b/terms:bind", {"term_id": "t1"}, versioning, "bind_term"),
    ("POST", "/a.b/terms:unbind", {"term_id": "t1"}, versioning, "unbind_term"),
    ("POST", ":import-ossie", {"content": "metrics: []"}, versioning, "import_ossie"),
    ("POST", "/releases:publish", {"revision_ids": ["r1"]}, versioning, "publish_release"),
    ("POST", "/concept-maps/m1:confirm", {"confirmed_by": "alice"}, versioning, "confirm_mapping"),
    ("POST", "/concept-maps/m1:confirm", {"action": "reject"}, versioning, "reject_mapping"),
    ("POST", "/query-log/q1:feedback", {"feedback": "verified"}, service, "record_feedback"),
]

#: 指标模块的每一种失败：(抛出的异常, HTTP 状态码, 错误码, 能否原样重试)。
#: 指标模块给 QueryPlanError、SqlValidationError 标的 retryable 指的是「改一改规格再试」，不是原样重试
FAILURES = [
    (MetricError("x"), 400, "METRIC_ERROR", False),
    (OssieSchemaError("x"), 422, "OSSIE_SCHEMA_INVALID", False),
    (DefinitionError("x"), 422, "DEFINITION_INVALID", False),
    (MetricNotFound("x"), 404, "METRIC_NOT_FOUND", False),
    (BindingUnbound("x"), 422, "BINDING_UNBOUND", False),
    (ReleaseNotFound("x"), 404, "RELEASE_NOT_FOUND", False),
    (ProjectionError("x"), 409, "PROJECTION_REF_INCOMPLETE", False),
    (ProjectionRequired("x"), 409, "PROJECTION_REQUIRED", False),
    (ProjectionStale("x"), 409, "PROJECTION_STALE", False),
    (ProjectionConflict("x"), 503, "PROJECTION_CONFLICT", True),
    (SemanticStoreError("x"), 503, "SEMANTICA_UNAVAILABLE", True),
    (SemanticaDisabled("x"), 503, "SEMANTICA_DISABLED", False),
    (SemanticContextEmpty("x"), 400, "SEMANTIC_CONTEXT_EMPTY", False),
    (CapabilityUnavailable("x"), 400, "CAPABILITY_UNAVAILABLE", False),
    (QueryPlanError("x"), 422, "QUERY_PLAN_INVALID", False),
    (SqlValidationError("x"), 422, "SQL_VALIDATION_FAILED", False),
    (PermissionDenied("x"), 403, "PERMISSION_DENIED", False),
    (SchemaChanged("x"), 409, "SCHEMA_CHANGED", False),
    (LLMUnavailable("x"), 503, "LLM_UNAVAILABLE", True),
    (TransientError("x"), 503, "TRANSIENT", True),
]

_IMPORTED = {
    "revisions": ["dataswarm:metric:default:a.b@r1"], "bindings": ["bnd_1"], "candidate_mappings": ["map_1"],
    "carried_term_maps": ["map_0"], "unresolved_concepts": ["urn:ossie:concept/unknown"], "created": True,
    "binding_warnings": ["semantic_snapshot_missing"],
}

_KEYS = itertools.count()


@pytest.fixture
def workspace(tmp_path, monkeypatch) -> str:
    """yaml 声明的 default 工作空间，元库是临时 sqlite：接口层的地址、工作空间解析和建表都是真的。"""
    database = f"sqlite://{tmp_path / 'metrics.db'}"
    config = tmp_path / "datasource.yaml"
    config.write_text(json.dumps({"default_db": "sqlite://unused.db", "metadata_db": database}), encoding="utf-8")
    monkeypatch.setattr(workspace_context, "_config_path", lambda: config)
    monkeypatch.setattr(workspace_store, "_registry_path", lambda: tmp_path / "workspaces.db")
    for name in ("JIUWENSWARM_DATASOURCE_DB", "JIUWENSWARM_ORCH_DB", "JIUWENSWARM_WORKSPACE_ID"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("JIUWENSWARM_RELEASE_OBJECT_DIR", str(tmp_path / "release-objects"))
    ensure_system_schema(database)
    return database


# ---------------------------------------------------------------------------
# 助手
# ---------------------------------------------------------------------------


def _operation(method: str, suffix: str):
    """Return the metrics operation that serves ``TEMPLATE + suffix``."""
    return {(operation.method, operation.path): operation for operation in ROUTER.operations()
            if operation.tags == ("metrics",)}[(method, TEMPLATE + suffix)]


def _url(suffix: str, **params: Any) -> str:
    """拼上非空的查询参数。"""
    query = urlencode({key: value for key, value in params.items() if value is not None})
    return f"{BASE}{suffix}{f'?{query}' if query else ''}"


def _write(method: str, suffix: str, body: Any = None, key: str | None = None) -> tuple[int, dict]:
    """发一个写请求。``key`` 是幂等键：``None`` 每次换一把新的，``""`` 表示不带。"""
    headers = {} if key == "" else {"Idempotency-Key": key or f"key-{next(_KEYS)}"}
    return call(method, BASE + suffix, body, headers)


def _create(key: str = "commerce.gmv", **fields: Any) -> dict:
    """经 /v1 新建一个不带物理绑定的指标。"""
    body = {
        "metric_key": key, "name": "成交额", "target_db_type": "sqlite", "expression": "SUM(orders.amount_cny)",
        "unit": "CNY", "time_dimension": "orders.paid_at", "allowed_dimensions": ["orders.region"], **fields,
    }
    status, payload = _write("POST", "", body)
    assert status == 201, payload
    return data_of(payload)


def _release(key: str | None = None) -> str:
    """导入一个只含一条术语的最小 Release，给消费接口（query/explore/context）做 pin。"""
    package = protocol.new_document(terms=[{"term_id": "term_seed", "name": "成交额", "definition": "成交总额"}])
    task, _created = import_release_package(package, key=key or f"release-{next(_KEYS)}")
    assert task["status"] == "succeeded", task
    return str(task["result_ref"])


def _revisions(key: str = "commerce.gmv") -> list:
    """Return the revisions of ``key`` stored in the metadata database."""
    return store.list_revisions(store.get_def_by_key("default", key).metric_id)


def _refuse(failure: BaseException):
    """Return a stand-in for a business function that raises ``failure``."""
    def refuse(*_args: Any, **_kwargs: Any) -> None:
        raise failure
    return refuse


def _issue(payload: dict) -> tuple[str, str]:
    """Return ``(位置, 原因)`` of the single validation problem of an error envelope."""
    fields = payload["error"]["details"]["fields"]
    assert len(fields) == 1, payload
    return fields[0]["name"], fields[0]["reason"]


def _assert_declared(spec: Field, value: Any, where: str = "data") -> None:
    """响应里的每个字段都在声明里：声明为封闭对象的地方不能多出字段，嵌套的对象和数组逐层核对。"""
    if isinstance(value, dict) and spec.type == "object" and not spec.additional:
        assert spec.properties, f"{where} 的形状没有声明"
        for key, item in value.items():
            assert key in spec.properties, f"{where}.{key} 没有声明"
            _assert_declared(spec.properties[key], item, f"{where}.{key}")
    elif isinstance(value, list) and spec.type == "array" and spec.items is not None:
        for index, item in enumerate(value):
            _assert_declared(spec.items, item, f"{where}[{index}]")


def _compiled() -> SimpleNamespace:
    return SimpleNamespace(sql="SELECT ?", params=(1,), dialect="sqlite", release_id="rel-1", metric_keys=("a.b",))


def _answer(path: str = "compiler", authoritative: bool = True) -> SimpleNamespace:
    """只编译不执行的产物。"""
    return SimpleNamespace(compiled=_compiled(), spec={"metrics": ["a.b"]}, sql_executable="SELECT 1", path=path,
                           authoritative=authoritative, degraded_reason="", query_id="mq-1", warnings=("w",))


def _result() -> SimpleNamespace:
    """服务端执行之后的查询结果。"""
    return SimpleNamespace(rows=[{"region": "east"}], columns=["region"], compiled=_compiled(), path="compiler",
                           authoritative=True, row_count=1, elapsed_ms=3, query_id="mq-1", stale=False,
                           degraded_reason="", warnings=[], truncated=False, data_scope={"max_rows": 1})


# ---------------------------------------------------------------------------
# 登记表
# ---------------------------------------------------------------------------


def _registered() -> dict[tuple[str, str], Any]:
    return {(operation.method, operation.path): operation for operation in ROUTER.operations()
            if operation.tags == ("metrics",)}


@pytest.mark.parametrize("legacy_route, address", sorted(TAKEN_OVER))
def test_every_old_route_leads_to_its_v1_operation(legacy_route, address):
    method, _, path = address.partition(" ")
    assert legacy_route in _registered()[(method, path)].legacy


def test_the_old_metrics_routes_all_have_a_home():
    """清单里指标语义层的旧地址，要么被这里的接口接手，要么已经登记退役：没有漏掉的，也没有多出来的。"""
    listed = {line.strip() for line in INVENTORY.read_text(encoding="utf-8").splitlines() if "/metrics/v2/" in line}
    taken = {route for operation in _registered().values() for route in operation.legacy}
    assert taken == listed - {RETIRED}
    assert RETIRED in retired.RETIRED_LEGACY_ROUTES


def test_dwcli_metric_commands_reach_the_registered_operations():
    """dwcli 的 metric-v2 组把地址写死了：方法、地址（连同路径里的变量名）和查询参数都要和登记逐字一致。"""
    dwcli = pytest.importorskip("dwcli.main")
    registered = _registered()
    used = {(route["method"], route["path"]) for route in dwcli.ROUTES["metric-v2"].values()}
    # 新建、修改、删除指标和新建修订没有命令行入口
    assert set(registered) - used == {
        ("POST", TEMPLATE), ("PATCH", f"{TEMPLATE}/{{metric_key}}"),
        ("DELETE", f"{TEMPLATE}/{{metric_key}}"), ("POST", f"{TEMPLATE}/{{metric_key}}/revisions"),
    }
    for action, route in dwcli.ROUTES["metric-v2"].items():
        operation = registered[(route["method"], route["path"])]
        expected = set(route.get("query", ())) | ({"page_size", "page_token"} if route.get("listed") else set())
        assert set(operation.query) == expected, action
        assert operation.listed is bool(route.get("listed")), action


def test_capabilities_separate_reading_writing_and_publishing():
    by_capability: dict[str, set[str]] = {}
    for operation in _registered().values():
        by_capability.setdefault(operation.capability, set()).add(operation.operation_id)
    assert by_capability == {
        "metrics:read": {
            "getMetricHealth", "recallMetrics", "listMetrics", "getMetric", "listMetricTerms", "getMetricContext",
            "listMetricReleases", "queryMetrics", "exploreMetrics", "listMetricQueries",
        },
        "metrics:write": {
            "createMetric", "updateMetric", "deleteMetric", "createMetricRevision", "bindMetricTerm",
            "unbindMetricTerm", "importOssieModel", "confirmMetricMapping", "recordMetricQueryFeedback",
        },
        "metrics:publish": {"publishMetricRelease"},
    }


def test_a_reader_cannot_publish(workspace):
    """只读能力能看发布批次，但不能发布。"""
    reader = Principal("reader", capabilities=frozenset({"metrics:read"}))
    status, payload = call_on(ROUTER, "POST", f"{BASE}/releases:publish", {"revision_ids": ["r1"]},
                              {"Idempotency-Key": "publish-1"}, principal=reader)
    assert (status, payload["error"]) == (403, {
        "code": "ACCESS_DENIED", "message": "没有权限执行这个操作", "retryable": False,
        "details": {"operation": "publishMetricRelease"}})


def test_every_error_code_the_engine_can_raise_is_registered():
    """指标模块抛出的异常自带错误码：没有登记的码会让接口层直接报 500。"""
    codes = {value for name, value in vars(ErrorCode).items() if not name.startswith("_")}
    assert len(codes) == 19
    assert {code for code in codes if errors.lookup(code) is None} == set()


# ---------------------------------------------------------------------------
# 业务失败的翻译
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("failure, status, code, retryable", FAILURES, ids=[row[2] for row in FAILURES])
def test_metric_failures_are_stable_errors(workspace, monkeypatch, failure, status, code, retryable):
    """指标模块的每一种失败对应一个固定的错误码、状态码和「能否重试」；它的说明原样给调用方。"""
    release_id = _release()
    monkeypatch.setattr(service, "explore", _refuse(failure))
    got, payload = call("POST", f"{BASE}:explore",
                        {"release_id": release_id, "question": "各区域的成交额", "source_id": "src"})
    assert got == status
    assert payload["error"] == {"code": code, "message": "x", "retryable": retryable}


@pytest.mark.parametrize("failure, status, code", [
    (connector.SourceNotFoundError("source 'x' is not registered in this workspace"), 404, "SOURCE_NOT_FOUND"),
    (connector.SourceDisabledError("source 'x' is disabled"), 403, "SOURCE_DISABLED"),
    (connector.QueryValidationError("source_id is required for business access"), 422, "QUERY_VALIDATION_FAILED"),
], ids=["missing", "disabled", "not_an_id"])
def test_source_failures_keep_their_meaning(workspace, monkeypatch, failure, status, code):
    """取数据源方言时的失败按数据源的口径翻译，不再混进指标定义不合法里。"""
    monkeypatch.setattr(metrics, "resolve_source", _refuse(failure))
    got, payload = _write("POST", "", {"metric_key": "a.b", "name": "B", "source_id": "x"})
    assert (got, payload["error"]["code"], payload["error"]["message"]) == (status, code, str(failure))


def test_a_mistake_outside_the_metric_module_is_an_opaque_500(workspace, monkeypatch):
    release_id = _release()
    monkeypatch.setattr(service, "explore", _refuse(RuntimeError("sqlite:///secret.db is locked")))
    got, payload = call("POST", f"{BASE}:explore", {"release_id": release_id, "question": "各区域的成交额"})
    assert (got, payload["error"]) == (500, {
        "code": "INTERNAL_ERROR", "message": errors.INTERNAL_ERROR.message, "retryable": False})


# ---------------------------------------------------------------------------
# 幂等
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("method, suffix, body, module, name", WRITES, ids=[row[4] for row in WRITES])
def test_writes_need_an_idempotency_key_and_run_the_engine_once(workspace, monkeypatch, method, suffix, body, module,
                                                                name):
    calls: list[tuple] = []

    def engine(*args: Any, **kwargs: Any) -> None:
        calls.append((args, kwargs))
        raise MetricNotFound("不存在")

    monkeypatch.setattr(module, name, engine)
    got, payload = call(method, BASE + suffix, body)
    assert (got, payload["error"]["code"]) == (400, "IDEMPOTENCY_KEY_REQUIRED")
    assert calls == []
    first, second = _write(method, suffix, body, key="same-key"), _write(method, suffix, body, key="same-key")
    assert first[0] == second[0] == 404 and first[1]["error"] == second[1]["error"]
    assert len(calls) == 1


def test_a_retried_create_writes_one_metric_and_a_changed_request_on_the_same_key_is_a_conflict(workspace):
    body = {"metric_key": "commerce.gmv", "name": "成交额", "target_db_type": "sqlite", "expression": "COUNT(*)"}
    first, second = _write("POST", "", body, key="create-1"), _write("POST", "", body, key="create-1")
    assert first[0] == second[0] == 201 and first[1]["data"] == second[1]["data"]
    assert [definition.metric_key for definition in store.list_defs("default")] == ["commerce.gmv"]
    got, payload = _write("POST", "", {**body, "name": "订单数"}, key="create-1")
    assert (got, payload["error"]) == (409, {
        "code": "IDEMPOTENCY_CONFLICT", "message": errors.IDEMPOTENCY_CONFLICT.message, "retryable": False,
        "details": {"field": "Idempotency-Key"}})


@pytest.mark.parametrize("suffix, body, module, name", [
    (":query", {"metrics": ["a.b"], "source_id": "src"}, service, "query"),
    (":explore", {"question": "各区域的成交额", "source_id": "src"}, service, "explore"),
])
def test_query_and_explore_are_computations_and_need_no_idempotency_key(workspace, monkeypatch, suffix, body,
                                                                        module, name):
    """取数和探索不改动任何东西（只追加追溯记录），所以不要幂等键。"""
    release_id = _release()
    monkeypatch.setattr(module, name, _refuse(ReleaseNotFound("没有已发布批次")))
    got, payload = _write("POST", suffix, {**body, "release_id": release_id}, key="")
    assert (got, payload["error"]["code"]) == (404, "RELEASE_NOT_FOUND")


# ---------------------------------------------------------------------------
# 指标定义：新建、读取、修改、删除
# ---------------------------------------------------------------------------


def test_create_parses_the_expression_and_the_detail_lists_the_revision(workspace):
    created = _create(synonyms=["GMV", "成交额"])
    assert created["workspace_id"] == "default"
    assert (created["metric"]["metric_key"], created["metric"]["has_published"]) == ("commerce.gmv", False)
    revision = created["revision"]
    assert (revision["revision_no"], revision["status"], revision["binding"]) == (1, "candidate", None)
    assert (revision["parsed_operator"], revision["parsed_fields"]) == ("sum", ["orders.amount_cny"])
    assert revision["unparsed_reason"] is None and revision["synonyms"] == ["GMV", "成交额"]
    assert created["candidate_mappings"] == []
    _assert_declared(_operation("POST", "").response, created)

    detail = data_of(call("GET", f"{BASE}/commerce.gmv")[1])
    assert detail["metric"]["metric_key"] == "commerce.gmv" and detail["pending_concept_maps"] == 0
    assert [(r["revision_no"], r["expression_sql"], r["bindings"]) for r in detail["revisions"]] == [
        (1, "SUM(orders.amount_cny)", [])]
    _assert_declared(_operation("GET", "/{metric_key}").response, detail)


def test_fields_a_revision_does_not_send_are_carried_over_from_the_previous_one(workspace):
    """没给的口径约束沿用上一个修订，所以接口层不能替这些字段补缺省值；明确给了空值才是清掉。"""
    _create(datatype="DECIMAL", zero_denominator="zero", timezone="Asia/Shanghai", calendar="fiscal")
    body = {"target_db_type": "sqlite", "expression": "SUM(orders.amount_cny) * 2"}
    status, payload = _write("POST", "/commerce.gmv/revisions", body)
    assert status == 201, payload
    carried = next(revision for revision in _revisions() if revision.revision_no == 2)
    assert (carried.datatype, carried.zero_denominator, carried.timezone, carried.calendar) == (
        "DECIMAL", "zero", "Asia/Shanghai", "fiscal")
    assert data_of(_write("POST", "/commerce.gmv/revisions", {**body, "datatype": ""})[1])["revision"]["revision_no"] == 3
    cleared = next(revision for revision in _revisions() if revision.revision_no == 3)
    assert (cleared.datatype, cleared.timezone) == ("", "Asia/Shanghai")


@pytest.mark.parametrize("body, where", [
    ({"name": "B", "target_db_type": "sqlite"}, ("body.metric_key", "missing")),
    ({"metric_key": "a.b", "name": "B", "target_db_type": "sqlite", "colour": "red"}, ("body.colour", "unknown_field")),
    ({"metric_key": "a.b", "name": "B", "target_db_type": "sqlite", "source": "sqlite:///x.db"},
     ("body.source", "unknown_field")),
    ({"metric_key": "a.b", "name": "B", "revision": {"colour": "red"}}, ("body.revision.colour", "unknown_field")),
    ({"metric_key": "a.b", "name": "B", "synonyms": "GMV,成交额"}, ("body.synonyms", "type")),
    ({"metric_key": "a.b", "name": "B", "fixed_filters": "paid"}, ("body.fixed_filters", "type")),
], ids=["no_key", "unknown_field", "unknown_connection_string", "unknown_in_revision", "comma_string", "string_filters"])
def test_create_rejects_what_it_does_not_declare(workspace, body, where):
    got, payload = _write("POST", "", body)
    assert (got, payload["error"]["code"], _issue(payload)) == (422, "VALIDATION_FAILED", where)


@pytest.mark.parametrize("fields, status, code, text", [
    ({}, 422, "QUERY_PLAN_INVALID", "source_id or target_db_type is required"),
    ({"source_id": "not-registered"}, 404, "SOURCE_NOT_FOUND", "is not registered in this workspace"),
], ids=["no_dialect", "unknown_source"])
def test_create_needs_a_dialect_or_a_registered_source_before_writing_anything(workspace, fields, status, code, text):
    got, payload = _write("POST", "", {"metric_key": "a.b", "name": "B", **fields})
    assert (got, payload["error"]["code"]) == (status, code)
    assert text in payload["error"]["message"]
    assert store.list_defs("default") == []


@pytest.mark.parametrize("fields, text", [
    ({"target_db_type": "sqlite"}, "缺少表达式"),
    ({"target_db_type": "sqlite", "metric_type": "cube"}, "metric_type='cube' 非法"),
    ({"target_db_type": "sqlite", "metric_type": "ratio", "dependencies": ["commerce.gmv"], "expression": "a / b"},
     "恰好声明 2 个"),
    ({"target_db_type": "sqlite", "time_grains": ["hour"], "expression": "COUNT(*)"}, "时间粒度 'hour' 不支持"),
], ids=["no_expression", "unknown_type", "ratio_needs_two_dependencies", "unsupported_grain"])
def test_an_invalid_definition_keeps_the_engine_s_explanation(workspace, fields, text):
    got, payload = _write("POST", "", {"metric_key": "a.b", "name": "B", **fields})
    assert (got, payload["error"]["code"]) == (422, "DEFINITION_INVALID")
    assert text in payload["error"]["message"]


def test_a_duplicate_metric_key_is_rejected_and_the_first_one_stays(workspace):
    _create()
    got, payload = _write("POST", "", {
        "metric_key": "commerce.gmv", "name": "另一个", "target_db_type": "sqlite", "expression": "COUNT(*)"})
    assert (got, payload["error"]["code"]) == (422, "DEFINITION_INVALID")
    assert "已存在" in payload["error"]["message"]
    assert [definition.name for definition in store.list_defs("default")] == ["成交额"]


def test_update_changes_only_the_fields_it_sends(workspace):
    _create(description="旧说明", owner="alice")
    metric = data_of(_write("PATCH", "/commerce.gmv", {"owner": "bob"})[1])["metric"]
    assert (metric["owner"], metric["name"], metric["description"]) == ("bob", "成交额", "旧说明")
    # 明确给空串是清空，不是「没给」
    metric = data_of(_write("PATCH", "/commerce.gmv", {"description": ""})[1])["metric"]
    assert (metric["description"], metric["owner"]) == ("", "bob")
    got, payload = _write("PATCH", "/commerce.gmv", {"name": "  "})
    assert (got, payload["error"]["code"], payload["error"]["message"]) == (422, "DEFINITION_INVALID", "name 不能为空")
    got, payload = _write("PATCH", "/commerce.gmv", {"status": "archived"})
    assert (got, _issue(payload)) == (422, ("body.status", "unknown_field"))
    assert call("PATCH", f"{BASE}/no.such.metric", {"owner": "bob"})[0] == 404


def test_delete_takes_force_from_the_address_not_from_a_body(workspace):
    _create("a.b")
    _create("c.d")
    gone = data_of(call("DELETE", f"{BASE}/a.b")[1])
    assert (gone["deleted"], gone["metric_key"], gone["revisions"]) == (True, "a.b", 1)
    assert gone["projection"] == {"status": "not_required", "detail": ""}
    assert [m["metric_key"] for m in data_of(call("GET", BASE)[1])["items"]] == ["c.d"]
    # 旧接口把 force 放在请求体里；这里只认查询参数
    got, payload = _write("DELETE", "/c.d", {"force": True})
    assert (got, _issue(payload)) == (422, ("body.force", "unknown_field"))
    assert call("DELETE", _url("/c.d", force="maybe"))[0] == 422
    assert data_of(call("DELETE", _url("/c.d", force="yes"))[1])["deleted"] is True
    assert data_of(call("GET", BASE)[1])["items"] == []
    assert call("GET", f"{BASE}/a.b")[0] == 404


def test_list_is_paged_filtered_and_sorted_on_the_server(workspace):
    for key, name in (("a.x", "alpha"), ("b.y", "bravo"), ("a.z", "charlie")):
        _create(key, name=name, description="订单")
    page = data_of(call("GET", _url("", page_size=2))[1])
    assert [m["metric_key"] for m in page["items"]] == ["a.x", "a.z"]
    assert (page["total"], bool(page["next_page_token"])) == (3, True)
    assert page["status_counts"] == {"published": 0, "draft": 3, "outdated": 0}
    rest = data_of(call("GET", _url("", page_size=2, page_token=page["next_page_token"]))[1])
    assert [m["metric_key"] for m in rest["items"]] == ["b.y"] and rest["next_page_token"] == ""
    _assert_declared(_operation("GET", "").response, page)
    assert [m["metric_key"] for m in data_of(call("GET", _url("", keyword="bravo"))[1])["items"]] == ["b.y"]
    assert [m["metric_key"] for m in data_of(call("GET", _url("", keyword="订单"))[1])["items"]] == [
        "a.x", "a.z", "b.y"]
    assert data_of(call("GET", _url("", status="published"))[1])["total"] == 0
    assert data_of(call("GET", _url("", status="draft"))[1])["total"] == 3
    assert [m["name"] for m in data_of(call("GET", _url("", sort="name", order="desc"))[1])["items"]] == [
        "charlie", "bravo", "alpha"]
    # 筛选和排序的取值是白名单：不认识的值明确拒绝，不再悄悄当成不筛选
    for params, where in (({"status": "archived"}, "status"), ({"sort": "drop_table"}, "sort"),
                          ({"order": "sideways"}, "order")):
        got, payload = call("GET", _url("", **params))
        assert (got, payload["error"]["code"], _issue(payload)) == (422, "VALIDATION_FAILED", (where, "enum"))
    # 旧的页码参数不再接受
    got, payload = call("GET", _url("", page=1, page_size=2))
    assert (got, _issue(payload)) == (422, ("page", "unknown_parameter"))


def test_the_list_item_carries_the_fields_the_skill_reads(workspace):
    """dw-metrics 技能脚本按这些字段名读列表：名称、状态、单位、类型都取自当前修订。"""
    _create()
    item, = data_of(call("GET", BASE)[1])["items"]
    current = item["current_revision"] or item["latest_revision"]
    assert {"metric_key": item["metric_key"], "name": item["name"], "status": item["status"],
            "has_published": item["has_published"], "display_name": current["display_name"],
            "unit": current["unit"], "metric_type": current["metric_type"],
            "revision_status": current["status"]} == {
        "metric_key": "commerce.gmv", "name": "成交额", "status": "draft", "has_published": False,
        "display_name": "成交额", "unit": "CNY", "metric_type": "atomic", "revision_status": "candidate"}


def test_unknown_addresses_under_the_metrics_root_are_not_found(workspace):
    assert call("GET", f"{BASE}/no/such/route")[0] == 404
    assert call("POST", f"{BASE}/a.b/delete", {})[0] == 404
    assert call("PUT", f"{BASE}/a.b", {"name": "x"})[0] == 405
    # health、recall、releases、query-log 是固定地址，不会被「编号叫这个名字的指标」抢走
    assert call("POST", f"{BASE}/health", {})[0] == 405


# ---------------------------------------------------------------------------
# 术语绑定、语义上下文
# ---------------------------------------------------------------------------


def test_an_unknown_metric_is_not_found_on_every_route_that_names_it(workspace):
    routes = [
        ("GET", "/no.such.metric", None), ("GET", "/no.such.metric/terms", None),
        ("PATCH", "/no.such.metric", {"name": "x"}), ("DELETE", "/no.such.metric", None),
        ("POST", "/no.such.metric/revisions", {"expression": "COUNT(*)", "target_db_type": "sqlite"}),
    ]
    for method, suffix, body in routes:
        got, payload = call(method, BASE + suffix, body, {"Idempotency-Key": suffix})
        assert (got, payload["error"]["code"]) == (404, "METRIC_NOT_FOUND"), (method, suffix)


def test_terms_lists_the_bindings_of_the_current_revision(workspace):
    _create()
    listed = data_of(call("GET", f"{BASE}/commerce.gmv/terms")[1])
    assert listed == {"metric_key": "commerce.gmv", "revision_id": _revisions()[0].revision_id, "terms": [],
                      "workspace_id": "default"}
    _assert_declared(_operation("GET", "/{metric_key}/terms").response, listed)


def test_binding_and_unbinding_pass_the_term_to_the_engine(workspace, monkeypatch):
    seen: list[tuple] = []
    monkeypatch.setattr(versioning, "bind_term", lambda *a, **k: seen.append(("bind", a, k)) or {
        "mapping": {"mapping_id": "map_1", "status": "confirmed"}, "created": True,
        "term": {"term_id": "t1", "name": "业务流水"}, "reproject_required": False, "warnings": []})
    monkeypatch.setattr(versioning, "unbind_term", lambda *a, **k: seen.append(("unbind", a, k)) or {
        "removed": True, "reproject_required": False})
    bound = data_of(_write("POST", "/commerce.gmv/terms:bind", {"term_id": " t1 ", "bound_by": "alice"})[1])
    assert bound["term"] == {"term_id": "t1", "name": "业务流水"} and bound["workspace_id"] == "default"
    assert data_of(_write("POST", "/commerce.gmv/terms:unbind", {"term_id": "t1"})[1])["removed"] is True
    assert seen == [
        ("bind", ("default", "commerce.gmv", "t1"), {"bound_by": "alice"}),
        ("unbind", ("default", "commerce.gmv", "t1"), {}),
    ]
    # 解绑不需要 action 和 bound_by，也不接受它们；请求体里只放术语
    for suffix, body, expected in (
        ("terms:bind", {"bound_by": "alice"}, ("body.term_id", "missing")),
        ("terms:bind", {"term_id": "   "}, "term_id 必填"),
        ("terms:unbind", {"term_id": ""}, "term_id 必填"),
        ("terms:unbind", {"term_id": "t1", "action": "unbind"}, ("body.action", "unknown_field")),
        ("terms:unbind", {"term_id": "t1", "bound_by": "alice"}, ("body.bound_by", "unknown_field")),
    ):
        got, payload = _write("POST", f"/commerce.gmv/{suffix}", body)
        assert got == 422, (suffix, body)
        if isinstance(expected, tuple):
            assert _issue(payload) == expected
        else:
            assert payload["error"]["message"] == expected


def test_context_of_an_unpublished_metric_is_empty_live_and_pinned(workspace):
    """没有已发布修订的指标：实时读与按 release_id 固定读取都取不到上下文；未知版本 404。"""
    _create()
    got, payload = call("GET", f"{BASE}/commerce.gmv/context")
    assert (got, payload["error"]["code"]) == (400, "SEMANTIC_CONTEXT_EMPTY")
    release_id = _release()
    got, payload = call("GET", _url("/commerce.gmv/context", release_id=release_id))
    assert (got, payload["error"]["code"]) == (400, "SEMANTIC_CONTEXT_EMPTY")
    got, payload = call("GET", _url("/commerce.gmv/context", release_id="rel_none"))
    assert (got, payload["error"]["code"]) == (404, "RELEASE_NOT_FOUND")


# ---------------------------------------------------------------------------
# 导入、发布批次、候选映射
# ---------------------------------------------------------------------------


def test_import_passes_every_option_to_the_engine_and_returns_its_whole_outcome(workspace, monkeypatch):
    seen: list[tuple] = []
    monkeypatch.setattr(versioning, "import_ossie", lambda text, ws, **k: seen.append((text, ws, k)) or dict(_IMPORTED))
    options = {"fmt": "json", "target_db_type": "sqlite", "source_id": "src", "source_bindings": {"logical": "src"}}
    _status, payload = _write("POST", ":import-ossie", {"content": '{"metrics": []}', **options})
    imported = data_of(payload)
    assert imported == {**_IMPORTED, "workspace_id": "default"}
    _assert_declared(_operation("POST", ":import-ossie").response, imported)
    assert seen == [('{"metrics": []}', "default", options)]
    # 只给原文时其余选项取缺省值；8 MiB 以内的原文都收（默认上限是 1 MiB）
    big = "metrics: []\n" + "#" * (2 * 1024 * 1024)
    assert _write("POST", ":import-ossie", {"content": big})[0] == 200
    assert seen[-1] == (big, "default", {
        "fmt": "yaml", "target_db_type": "", "source_id": "", "source_bindings": None})
    got, payload = _write("POST", ":import-ossie", {"content": big + "#" * (7 * 1024 * 1024)})
    assert (got, payload["error"]) == (413, {
        "code": "PAYLOAD_TOO_LARGE", "message": "请求体超过这个接口的上限（8388608 字节）", "retryable": False,
        "details": {"limit_bytes": 8 * 1024 * 1024}})


@pytest.mark.parametrize("body, code, expected", [
    ({}, "VALIDATION_FAILED", ("body.content", "missing")),
    ({"content": "  \n"}, "VALIDATION_FAILED", "content 必填"),
    ({"content": "metrics: []", "fmt": "yml"}, "VALIDATION_FAILED", ("body.fmt", "enum")),
    ({"content": "metrics: []", "source_bindings": ["a"]}, "VALIDATION_FAILED", ("body.source_bindings", "type")),
    ({"content": "metrics: []", "file": "model.yaml"}, "VALIDATION_FAILED", ("body.file", "unknown_field")),
    ({"content": OSSIE_EXAMPLE.read_text(encoding="utf-8"), "source_bindings": {"a": 1}}, "QUERY_PLAN_INVALID",
     "source_bindings 必须为"),
    ({"content": OSSIE_EXAMPLE.read_text(encoding="utf-8"), "source_bindings": {"a": " "}}, "QUERY_PLAN_INVALID",
     "source_bindings 必须为"),
    ({"content": "metrics: []"}, "OSSIE_SCHEMA_INVALID", ""),
], ids=["no_content", "blank_content", "unknown_format", "list_bindings", "a_file_path", "numeric_binding",
        "blank_binding", "not_a_model"])
def test_import_rejects_what_it_does_not_accept(workspace, body, code, expected):
    got, payload = _write("POST", ":import-ossie", body)
    assert (got, payload["error"]["code"]) == (422, code)
    if isinstance(expected, tuple):
        assert _issue(payload) == expected
    else:
        assert expected in payload["error"]["message"]


def test_a_release_is_published_with_its_label_and_publisher(workspace, monkeypatch):
    release = SimpleNamespace(release_id="rel-1", workspace_id="default", label="一月", status="published",
                              revision_ids=("r1", "r2"), projection_status="skipped")
    seen: list[tuple] = []
    monkeypatch.setattr(versioning, "publish_release", lambda ws, ids, **k: seen.append((ws, ids, k)) or release)
    published = data_of(_write("POST", "/releases:publish", {
        "revision_ids": ["r1", "r2"], "label": "一月", "published_by": "alice"})[1])
    assert published == {"workspace_id": "default", "release": vars(release),
                         "projection": {"projection_status": "skipped"}}
    _assert_declared(_operation("POST", "/releases:publish").response, published)
    assert seen == [("default", ["r1", "r2"], {"label": "一月", "published_by": "alice"})]
    got, payload = _write("POST", "/releases:publish", {"revision_ids": []})
    assert (got, _issue(payload)) == (422, ("body.revision_ids", "length"))


def test_mapping_confirmation_returns_the_mapping_or_the_rejection(workspace, monkeypatch):
    seen: list[tuple] = []
    monkeypatch.setattr(versioning, "confirm_mapping", lambda mid, **k: seen.append(("confirm", mid, k)) or SimpleNamespace(
        mapping_id=mid, workspace_id="default", revision_id="r1", relation_type="numerator", target_ref="a.b",
        status="confirmed", evidence="", confirmed_by="alice", confirmed_at="", created_at=""))
    monkeypatch.setattr(versioning, "reject_mapping", lambda mid: seen.append(("reject", mid)))
    confirmed = data_of(_write("POST", "/concept-maps/map_1:confirm", {"confirmed_by": "alice"})[1])
    assert confirmed["mapping"]["mapping_id"] == "map_1" and confirmed["mapping"]["status"] == "confirmed"
    _assert_declared(_operation("POST", "/concept-maps/{mapping_id}:confirm").response, confirmed)
    rejected = data_of(_write("POST", "/concept-maps/map_1:confirm", {"action": "reject", "confirmed_by": "alice"})[1])
    assert rejected == {"mapping_id": "map_1", "status": "rejected", "workspace_id": "default"}
    assert seen == [("confirm", "map_1", {"confirmed_by": "alice"}), ("reject", "map_1")]
    got, payload = _write("POST", "/concept-maps/map_1:confirm", {"action": "delete"})
    assert (got, _issue(payload)) == (422, ("body.action", "enum"))


def test_an_unknown_mapping_is_not_found_on_confirm_but_rejection_is_idempotent(workspace):
    """确认要读出那条映射，所以不存在时报 404；驳回只是改状态，本来就没有时也不报错（沿用旧行为）。"""
    got, payload = _write("POST", "/concept-maps/nope:confirm", {"confirmed_by": "alice"})
    assert (got, payload["error"]["code"]) == (404, "METRIC_NOT_FOUND")
    assert data_of(_write("POST", "/concept-maps/nope:confirm", {"action": "reject"})[1]) == {
        "mapping_id": "nope", "status": "rejected", "workspace_id": "default"}


def test_releases_are_paged_from_the_newest_with_their_member_counts(workspace):
    for index in (1, 2, 3):
        store.create_release(Release(
            release_id=f"rel-{index}", workspace_id="default", label=f"第 {index} 版", status="published",
            revision_ids=(), published_at=f"2026-01-0{index}T00:00:00+08:00",
            created_at=f"2026-01-0{index}T00:00:00+08:00"))
    page = data_of(call("GET", _url("/releases", page_size=2))[1])
    assert [r["release_id"] for r in page["items"]] == ["rel-3", "rel-2"]
    assert (page["total"], bool(page["next_page_token"])) == (3, True)
    rest = data_of(call("GET", _url("/releases", page_size=2, page_token=page["next_page_token"]))[1])
    assert [r["release_id"] for r in rest["items"]] == ["rel-1"] and rest["next_page_token"] == ""
    _assert_declared(_operation("GET", "/releases").response, page)
    item = page["items"][0]
    # 技能脚本按这些字段名读发布批次；成员清单叫 revision_ids，是数组
    assert {key: item[key] for key in ("label", "status", "projection_status", "published_at", "error_code")} == {
        "label": "第 3 版", "status": "published", "projection_status": "pending",
        "published_at": "2026-01-03T00:00:00+08:00", "error_code": ""}
    assert list(item["revision_ids"]) == [] and item["effective_member_count"] == 0
    assert item["availability_status"] == "current"


# ---------------------------------------------------------------------------
# 查询、探索与追溯
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("body, where", [
    ({}, ("body.metrics", "missing")),
    ({"metrics": "commerce.gmv"}, ("body.metrics", "type")),
    ({"metrics": ["a.b"], "limit": "10"}, ("body.limit", "type")),
    ({"metrics": ["a.b"], "top_n": 1.5}, ("body.top_n", "type")),
    ({"metrics": ["a.b"], "compile_only": "yes"}, ("body.compile_only", "type")),
    ({"metrics": ["a.b"], "sql": "SELECT 1"}, ("body.sql", "unknown_field")),
    ({"metrics": ["a.b"], "group_by": "region"}, ("body.group_by", "type")),
    ({"metrics": ["a.b"], "filters": [{"field": "region", "op": "=", "value": 1, "sort": 1}]},
     ("body.filters[0].sort", "unknown_field")),
    ({"metrics": ["a.b"], "order_by": [{"field": "x", "direction": "desc", "nulls": "first"}]},
     ("body.order_by[0].nulls", "unknown_field")),
    ({"metrics": ["a.b"], "time": "2026-08"}, ("body.time", "type")),
    ({"metrics": ["a.b"], "time": {"start": "2026-08-01", "colour": "red"}}, ("body.time.colour", "unknown_field")),
], ids=["no_metrics", "bare_key", "string_limit", "fraction_top_n", "string_flag", "raw_sql", "string_group_by",
        "unknown_filter_field", "unknown_order_field", "string_time", "unknown_time_field"])
def test_query_rejects_what_it_does_not_declare(workspace, body, where):
    """调用方只能给结构化的规格：SQL 由服务端编译，请求体里带 SQL 或没声明的字段都被拒绝。"""
    got, payload = call("POST", f"{BASE}:query", {**body, "release_id": "rel-any"})
    assert (got, payload["error"]["code"], _issue(payload)) == (422, "VALIDATION_FAILED", where)


@pytest.mark.parametrize("body, text", [
    ({"metrics": []}, "metrics 不能为空"),
    ({"metrics": ["a.b"], "limit": -1}, "limit 必须为正数"),
    ({"metrics": ["a.b"], "limit": 5001}, "limit 超过上限"),
    ({"metrics": ["a.b"], "top_n": 1}, "top_n需合法上限及显式order_by"),
    ({"metrics": ["a.b"], "top_n": 2, "order_by": [{"field": "x", "direction": "up"}]}, "order_by.direction只能asc/desc"),
    ({"metrics": ["a.b"], "time": {"dimension": "orders.paid_at", "start": "2026-09-01", "end_exclusive": "2026-08-01"}},
     "必须早于"),
    ({"metrics": ["a.b"], "time": {"dimension": "orders.paid_at", "start": "2026-08-01"}}, "都不能为空"),
], ids=["empty_metrics", "negative_limit", "limit_over_max", "top_n_without_order", "bad_direction", "reversed_time",
        "half_time"])
def test_an_invalid_spec_keeps_the_engine_s_explanation(workspace, body, text):
    release_id = _release()
    got, payload = call("POST", f"{BASE}:query", {**body, "release_id": release_id})
    assert (got, payload["error"]["code"]) == (422, "QUERY_PLAN_INVALID")
    assert text in payload["error"]["message"]


def test_query_takes_the_spec_apart_from_the_execution_options(workspace, monkeypatch):
    seen: list[tuple] = []
    pin = _release()
    sess, sess_payload = call("POST", "/v1/workspaces/default/sessions",
                              {"session_id": "s1", "release_id": pin}, {"Idempotency-Key": "sess-s1"})
    assert sess == 201, sess_payload
    monkeypatch.setattr(service, "query",
                        lambda spec, ws, **k: seen.append(("query", spec, ws, pin_context.current_id(), k)) or _result())
    monkeypatch.setattr(
        service, "compile_only",
        lambda spec, ws, **k: seen.append(("compile", spec, ws, pin_context.current_id(), k)) or _answer())
    body = {"release_id": pin, "metrics": ["a.b"], "group_by": ["region"], "release": "rel-1",
            "session_id": "s1", "source_id": "src",
            "time": {"dimension": "orders.paid_at", "start": "2026-08-01", "end_exclusive": "2026-09-01", "grain": "month"},
            "filters": [{"field": "region", "value": "east"}], "order_by": [{"field": "region"}], "top_n": 3, "limit": 20}
    result = data_of(_write("POST", ":query", body)[1])
    ((kind, spec, ws, release_id, options),) = seen
    assert (kind, ws, release_id, options) == ("query", "default", pin, {"session_id": "s1", "source_id": "src"})
    assert spec.to_dict() == {
        "metrics": ["a.b"], "group_by": ["region"], "filters": [{"field": "region", "op": "=", "value": "east"}],
        "time": {"dimension": "orders.paid_at", "start": "2026-08-01", "end_exclusive": "2026-09-01", "grain": "month",
                 "timezone": ""},
        "release": "rel-1", "limit": 20, "order_by": [{"field": "region", "direction": "desc"}], "top_n": 3}
    _assert_declared(_operation("POST", ":query").response, result)

    seen.clear()
    answer = data_of(_write("POST", ":query", {"release_id": pin, "metrics": ["a.b"], "compile_only": True,
                                               "time": None, "top_n": None})[1])
    ((kind, spec, ws, release_id, options),) = seen
    assert (kind, release_id, spec.release, spec.limit, spec.group_by, spec.time, spec.top_n) == (
        "compile", pin, "active", 500, (), None, None)
    assert options == {"session_id": "", "source_id": ""}
    _assert_declared(_operation("POST", ":query").response, answer)
    # 技能脚本按这些字段名读取数和编译的结果
    assert {key: answer[key] for key in ("sql", "sql_executable", "metric_keys", "path", "authoritative",
                                         "release_id", "query_id")} == {
        "sql": "SELECT ?", "sql_executable": "SELECT 1", "metric_keys": ["a.b"], "path": "compiler",
        "authoritative": True, "release_id": "rel-1", "query_id": "mq-1"}
    assert {key: result[key] for key in ("rows", "row_count", "sql", "metric_keys", "path", "authoritative",
                                         "release_id", "query_id")} == {
        "rows": [{"region": "east"}], "row_count": 1, "sql": "SELECT ?", "metric_keys": ["a.b"], "path": "compiler",
        "authoritative": True, "release_id": "rel-1", "query_id": "mq-1"}
    assert "rows" not in answer and "sql_executable" not in result


def test_explore_passes_the_question_scope_and_source_to_the_engine(workspace, monkeypatch):
    seen: list[tuple] = []
    pin = _release()
    def explore(*args, **kwargs):
        assert pin_context.current_id() == kwargs["release_id"]
        seen.append((args, kwargs))
        return _answer("exploratory", False)

    monkeypatch.setattr(service, "explore", explore)
    scope = {"tables": [{"name": "orders"}], "columns": [{"logical": "orders.region"}]}
    explored = data_of(_write("POST", ":explore", {"release_id": pin, "question": " 各区域的订单数 ",
                                                   "subgraph_scope": scope, "source_id": "src"})[1])
    assert seen == [(("各区域的订单数", "default"),
                     {"subgraph_scope": scope, "source_id": "src", "release_id": pin})]
    assert (explored["path"], explored["authoritative"], explored["sql_executable"]) == ("exploratory", False, "SELECT 1")
    _assert_declared(_operation("POST", ":explore").response, explored)
    data_of(_write("POST", ":explore", {"release_id": pin, "question": "订单数", "subgraph_scope": None})[1])
    assert seen[-1][1] == {"subgraph_scope": None, "source_id": "", "release_id": pin}
    got, payload = call("POST", f"{BASE}:explore", {})
    assert (got, payload["error"]["code"]) == (422, "VALIDATION_FAILED")
    assert {field["name"] for field in payload["error"]["details"]["fields"]} == {"body.question"}
    got, payload = call("POST", f"{BASE}:explore", {"release_id": pin, "question": " \t"})
    assert (got, payload["error"]["message"]) == (422, "question 必填")
    got, payload = call("POST", f"{BASE}:explore", {"release_id": pin, "question": "订单数", "scope": scope})
    assert (got, _issue(payload)) == (422, ("body.scope", "unknown_field"))


def test_query_log_reads_the_latest_records_and_pages_inside_that_window(workspace, monkeypatch):
    ids = [store.log_query({
        "workspace_id": "default", "path": "compiler", "authoritative": True, "question": "成交额",
        "row_count": index, "created_at": f"2026-01-01T00:00:0{index}+08:00",
    }) for index in range(5)]
    newest = ids[::-1]
    whole = data_of(call("GET", _url("/query-log", limit=3))[1])
    assert [row["query_id"] for row in whole["items"]] == newest[:3]
    assert (whole["total"], whole["next_page_token"]) == (3, "")
    _assert_declared(_operation("GET", "/query-log").response, whole)
    # 技能脚本按这些字段名读追溯记录
    row = whole["items"][0]
    assert {"query_id": row["query_id"], "question": row["question"], "path": row["path"],
            "authoritative": bool(row["authoritative"]), "row_count": row["row_count"], "error_code": row["error_code"],
            "feedback": row["feedback"], "created_at": row["created_at"]} == {
        "query_id": ids[4], "question": "成交额", "path": "compiler", "authoritative": True, "row_count": 4,
        "error_code": None, "feedback": "none", "created_at": "2026-01-01T00:00:04+08:00"}

    # limit 是读取范围的上限，不是分页大小：先取最近 limit 条，再在其中分页
    first = data_of(call("GET", _url("/query-log", limit=3, page_size=2))[1])
    assert [row["query_id"] for row in first["items"]] == newest[:2]
    assert first["total"] == 3 and first["next_page_token"]
    second = data_of(call("GET", _url("/query-log", limit=3, page_size=2, page_token=first["next_page_token"]))[1])
    assert [row["query_id"] for row in second["items"]] == newest[2:3] and second["next_page_token"] == ""
    # 游标和 limit 绑在一起：换了 limit 再用旧游标，前后两页的口径对不上
    got, payload = call("GET", _url("/query-log", limit=5, page_size=2, page_token=first["next_page_token"]))
    assert (got, payload["error"]["code"]) == (400, "INVALID_PAGE_TOKEN")
    assert call("GET", _url("/query-log", limit=5, page_size=2))[1]["data"]["total"] == 5

    windows: list[int] = []
    monkeypatch.setattr(store, "list_queries", lambda ws, *, limit: windows.append(limit) or [])
    call("GET", _url("/query-log", limit=9999))
    call("GET", f"{BASE}/query-log")
    assert windows == [500, 50]
    got, payload = call("GET", _url("/query-log", limit=0))
    assert (got, _issue(payload)) == (422, ("limit", "range"))


def test_feedback_is_recorded_for_the_query_in_the_address(workspace, monkeypatch):
    seen: list[tuple] = []
    real = service.record_feedback
    monkeypatch.setattr(service, "record_feedback", lambda qid, feedback, **k: seen.append((qid, feedback, k)) or {
        "query_id": qid, "feedback": feedback, "verified_id": "vsql_1"})
    recorded = data_of(_write("POST", "/query-log/mq_1:feedback", {"feedback": "verified", "confirmed_by": "alice"})[1])
    assert recorded == {"query_id": "mq_1", "feedback": "verified", "verified_id": "vsql_1", "workspace_id": "default"}
    assert seen == [("mq_1", "verified", {"confirmed_by": "alice"})]
    got, payload = _write("POST", "/query-log/mq_1:feedback", {"feedback": "great"})
    assert (got, _issue(payload)) == (422, ("body.feedback", "enum"))
    # 查询记录不存在时业务层自己报 404
    monkeypatch.setattr(service, "record_feedback", real)  # 查询记录不存在时由业务层自己报 404
    got, payload = _write("POST", "/query-log/nope:feedback", {"feedback": "none"})
    assert (got, payload["error"]["code"], payload["error"]["message"]) == (404, "METRIC_NOT_FOUND", "查询记录 nope 不存在")


def test_health_reports_that_no_source_has_a_snapshot_yet(workspace):
    health = data_of(call("GET", f"{BASE}/health")[1])
    assert health == {
        "enabled": True,
        "semantic": {"available": False, "mode": "semantic-data-plane",
                     "detail": "没有已发布语义快照——绑定数据源后自动触发采集", "error_code": None},
        "capabilities": {"named_graphs": True, "sparql": False, "rdf_import": False, "shacl": False,
                         "provenance": False, "multi_instance": True},
        "semantic_refs": [], "projection_status": None, "workspace_id": "default",
    }
    _assert_declared(_operation("GET", "/health").response, health)


# ---------------------------------------------------------------------------
# 召回
# ---------------------------------------------------------------------------

_SOURCE_MAP = {"sqlite:///shop.db": "src"}


def _recall_stub(monkeypatch, candidates: list[dict]) -> None:
    """召回的外部依赖换成确定的返回：注册源映射、四路召回和候选组装。"""
    monkeypatch.setattr(semantic_link, "resolve_source_map", lambda ws, *, strict: _SOURCE_MAP)
    monkeypatch.setattr(recall, "recall_all",
                        lambda *a, **k: {"metrics": RoadResult("metric", (), "no_hit", ("路途告警",))})
    monkeypatch.setattr(context_pack, "metric_candidates",
                        lambda *a, **k: ([dict(candidate) for candidate in candidates], ["metric_not_published:x"]))


def test_recall_bounds_the_number_of_candidates(workspace, monkeypatch):
    candidates = [{"metric_key": f"m{index}", "revision_id": f"r{index}"} for index in range(12)]
    _recall_stub(monkeypatch, candidates)
    release_id = _release()
    default = data_of(call("GET", _url("/recall", q="成交额", release_id=release_id))[1])
    assert default["candidates"] == candidates[:5]
    assert (default["query"], default["channel_status"], default["warnings"]) == (
        "成交额", "ok", ["路途告警", "metric_not_published:x"])
    assert default["release_id"] == release_id
    assert data_of(call("GET", _url("/recall", q="成交额", release_id=release_id, limit=50))[1])["candidates"] == candidates[:10]
    assert data_of(call("GET", _url("/recall", q="成交额", release_id=release_id, limit=2))[1])["candidates"] == candidates[:2]
    got, payload = call("GET", _url("/recall", q="成交额", release_id=release_id, limit=0))
    assert (got, _issue(payload)) == (422, ("limit", "range"))
    # 不带版本按活表召回（F_44）：release_id 为空，候选与警告同源
    live = data_of(call("GET", _url("/recall", q="成交额"))[1])
    assert live["release_id"] == "" and live["candidates"] == candidates[:5]
    assert live["warnings"] == ["路途告警", "metric_not_published:x"]
    got, payload = call("GET", _url("/recall", q="成交额", release_id="rel_missing"))
    assert (got, payload["error"]["code"]) == (404, "RELEASE_NOT_FOUND")


def test_recall_rejects_a_question_that_is_missing_or_blank(workspace):
    release_id = _release()
    got, payload = call("GET", _url("/recall", release_id=release_id))
    assert (got, _issue(payload)) == (422, ("q", "missing"))
    got, payload = call("GET", _url("/recall", q="  ", release_id=release_id))
    assert (got, payload["error"]["message"]) == (422, "q 必填")
    assert call("GET", _url("/recall", q="成交额", release_id=release_id, source="src"))[0] == 422


def test_recall_says_so_when_the_registry_cannot_be_read(workspace, monkeypatch):
    """注册源读不到时召回通道标成 unavailable，而不是「没有指标」。"""
    release_id = _release()
    monkeypatch.setattr(semantic_link, "resolve_source_map", _refuse(semantic_link.SourceMapUnavailable("offline")))
    got, payload = call("GET", _url("/recall", q="成交额", release_id=release_id))
    assert (got, data_of(payload)) == (200, {
        "query": "成交额", "candidates": [], "channel_status": "unavailable",
        "warnings": ["metric_source_map_unavailable"], "workspace_id": "default",
        "release_id": release_id})


def test_recall_names_the_source_it_was_told_to_use(workspace, monkeypatch):
    seen: list[tuple] = []
    release_id = _release()
    monkeypatch.setattr(semantic_link, "resolve_source_map", lambda ws, *, strict: _SOURCE_MAP)
    monkeypatch.setattr(recall, "recall_all",
                        lambda *a, **k: seen.append((a, k)) or {"metrics": RoadResult("metric", (), "ok")})
    monkeypatch.setattr(context_pack, "metric_candidates", lambda hits, ws, **k: seen.append((ws, k)) or ([], []))
    monkeypatch.setattr(metrics, "resolve_source", lambda source_id, **k: seen.append((source_id, k)) or SimpleNamespace(
        row={"db_ref": "sqlite:///shop.db"}))
    call("GET", _url("/recall", q="成交额", release_id=release_id, source_id="src"))
    call("GET", _url("/recall", q="成交额", release_id=release_id))
    assert seen == [
        ("src", {"workspace_id": "default"}),
        (("成交额", "default"), {"roads": ("terms", "metrics")}),
        ("default", {"source_ids": {"src"}, "source_map": _SOURCE_MAP}),
        (("成交额", "default"), {"roads": ("terms", "metrics")}),
        ("default", {"source_ids": None, "source_map": _SOURCE_MAP}),
    ]


def test_recall_refuses_a_source_that_is_not_registered_before_retrieving(workspace, monkeypatch):
    release_id = _release()
    monkeypatch.setattr(recall, "recall_all", _refuse(AssertionError("指定了数据源却先做了召回")))
    got, payload = call("GET", _url("/recall", q="成交额", release_id=release_id, source_id="not-registered"))
    assert (got, payload["error"]["code"]) == (404, "SOURCE_NOT_FOUND")


# ---------------------------------------------------------------------------
# 消费接口的 Release 固定版本（G5）
# ---------------------------------------------------------------------------


def _sqlite_source(tmp_path: Path) -> str:
    """登记一个带临时 sqlite 业务库的数据源 ``src``，返回它的 db_ref。"""
    import sqlite3

    from dataswarm.knowledge.engine.common.meta_db import _connect, _exec

    business_db = tmp_path / "business.db"
    with sqlite3.connect(business_db) as conn:
        conn.execute(
            "CREATE TABLE orders(order_id TEXT PRIMARY KEY, paid_at TEXT, region TEXT, amount_cny NUMERIC)")
        conn.executemany("INSERT INTO orders VALUES (?,?,?,?)", [
            ("o1", "2026-08-05", "east", 100), ("o2", "2026-08-06", "north", 200)])
    ref = f"sqlite://{business_db}".replace("\\", "/")
    conn = _connect()
    try:
        _exec(
            conn,
            "INSERT INTO dw_datasources (source_id, workspace_id, source_type, name, description, config, db_ref,"
            " engine, enabled, config_version, created_at, updated_at)"
            " VALUES ('src','default','sqlite','src','',?,?,'sqlalchemy',1,1,'t0','t0')",
            (json.dumps({"path": str(business_db)}), ref),
        )
        conn.commit()
    finally:
        conn.close()
    return ref


def _release_with_metric(tmp_path: Path) -> tuple[str, str]:
    """造一个含单条已发布口径的 Release：把活表的定义/修订/绑定行做成包导入，返回 (release_id, metric_key)。"""
    from dataswarm.knowledge.engine.common.meta_db import _connect, _fetch_dicts

    _sqlite_source(tmp_path)
    created = _create(binding={"datasource_alias": "src", "source_table": "orders"})
    revision_id = created["revision"]["revision_id"]
    metric_id = created["metric"]["metric_id"]
    conn = _connect()
    try:
        definition = dict(_fetch_dicts(conn, "SELECT * FROM dw_metric_defs WHERE metric_id=?", (metric_id,))[0])
        revision = dict(_fetch_dicts(conn, "SELECT * FROM dw_metric_revisions WHERE revision_id=?",
                                     (revision_id,))[0])
        binding = dict(_fetch_dicts(conn, "SELECT * FROM dw_metric_bindings WHERE revision_id=?",
                                    (revision_id,))[0])
    finally:
        conn.close()
    # 快照里的口径是「已发布」状态：指标身份的当前修订指向它
    definition["current_revision_id"] = revision_id
    definition["status"] = "active"
    revision["status"] = "published"
    from dataswarm.knowledge.engine.semantic import repository
    from dataswarm.knowledge.engine.semantic.model import ColumnMeta, DataSourceMeta, MetadataSnapshot, TableMeta
    snapshot = MetadataSnapshot(snapshot_id="ss-orders", run_id="run-orders",
                                source=DataSourceMeta("src", "sqlite", binding["datasource_ref"]),
                                tables=[TableMeta("src", "sqlite", "main", "orders", columns=[
                                    ColumnMeta("src", "sqlite", "main", "orders", col, data_type=kind)
                                    for col, kind in (("order_id", "TEXT"), ("region", "TEXT"), ("paid_at", "TEXT"),
                                                      ("amount_cny", "NUMERIC"))])])
    repository.save_snapshot(snapshot, "published")
    package = protocol.from_rows({"metric_defs": [definition], "metric_revisions": [revision], "metric_bindings": [binding]})
    task, _created = import_release_package(package, key=f"metric-release-{next(_KEYS)}")
    assert task["status"] == "succeeded", task
    return str(task["result_ref"]), "commerce.gmv"


def test_release_pinned_query_compiles_from_release_content(workspace, tmp_path):
    """metrics:query 必须带 release_id：编译口径来自 Release 内容，响应回显实际生效的版本。"""
    release_id, metric_key = _release_with_metric(tmp_path)
    # 不带 release_id：按活表读（F_44）；这个环境没有生效的指标发布批次，按无批次拒绝
    got, payload = call("POST", f"{BASE}:query", {"metrics": [metric_key], "compile_only": True})
    assert (got, payload["error"]["code"]) == (404, "RELEASE_NOT_FOUND")
    # 未知版本：404 RELEASE_NOT_FOUND（pin 解析阶段拒绝，不进入编译）
    got, payload = call("POST", f"{BASE}:query", {"release_id": "rel_none", "metrics": [metric_key],
                                                  "compile_only": True})
    assert (got, payload["error"]["code"]) == (404, "RELEASE_NOT_FOUND")
    # 固定版本编译：口径来自 Release 内容
    status, payload = call("POST", f"{BASE}:query", {
        "release_id": release_id, "metrics": [metric_key], "compile_only": True, "source_id": "src",
    })
    assert status == 200, payload
    answer = data_of(payload)
    assert answer["release_id"] == release_id
    assert answer["authoritative"] is True and answer["metric_keys"] == [metric_key]
    assert "SUM" in answer["sql"].upper() and "orders" in answer["sql"]
    _assert_declared(_operation("POST", ":query").response, answer)
    # 不在固定版本里的指标：编译前拒绝（不是「没有候选」）
    got, payload = call("POST", f"{BASE}:query", {
        "release_id": release_id, "metrics": ["commerce.ghost"], "compile_only": True, "source_id": "src",
    })
    assert (got, payload["error"]["code"]) == (404, "METRIC_NOT_FOUND")
    # 固定版本模式下不能再指定指标发布批次：口径版本由 release_id 决定
    got, payload = call("POST", f"{BASE}:query", {
        "release_id": release_id, "metrics": [metric_key], "release": "some-batch", "compile_only": True,
        "source_id": "src",
    })
    assert (got, payload["error"]["code"]) == (422, "QUERY_PLAN_INVALID")
    # 执行通路：服务端连业务库返回数据行（release_id 同样固定）
    status, payload = call("POST", f"{BASE}:query", {
        "release_id": release_id, "metrics": [metric_key], "source_id": "src",
    })
    assert status == 200, payload
    result = data_of(payload)
    assert result["release_id"] == release_id and result["row_count"] == 1
    assert result["rows"][0]["commerce_gmv"] == 300


def test_release_pinned_context_reads_release_content(workspace, tmp_path):
    """metrics/{key}/context 按 release_id 读取：口径/绑定/映射来自 Release 内容。"""
    release_id, metric_key = _release_with_metric(tmp_path)
    got, payload = call("GET", _url(f"/{metric_key}/context", release_id=release_id))
    assert got == 200, payload
    data = data_of(payload)
    assert data["release_id"] == release_id
    context = data["context"]
    assert context["metric_key"] == metric_key and context["operator"].lower() == "sum"
    assert context["definition_ref"]
    assert data["context_digest"]
    _assert_declared(_operation("GET", "/{metric_key}/context").response, data)
    # 不在版本里 / 版本不存在 / 缺版本
    got, payload = call("GET", _url("/commerce.ghost/context", release_id=release_id))
    assert (got, payload["error"]["code"]) == (400, "SEMANTIC_CONTEXT_EMPTY")
    got, payload = call("GET", _url(f"/{metric_key}/context", release_id="rel_none"))
    assert (got, payload["error"]["code"]) == (404, "RELEASE_NOT_FOUND")
    # 不带版本按活表读（F_44）：活表没有生效的指标发布批次，上下文为空
    got_live, payload_live = call("GET", _url(f"/{metric_key}/context"))
    assert (got_live, payload_live["error"]["code"]) == (400, "SEMANTIC_CONTEXT_EMPTY")


def test_recall_reads_the_pinned_release_metrics(workspace, tmp_path):
    """metrics:recall 切 Release 固定内容：只召回版本里的已发布指标，不混入活表。"""
    release_id, metric_key = _release_with_metric(tmp_path)
    _create("commerce.extra", name="额外指标")
    got, payload = call("GET", _url("/recall", q="成交额", release_id=release_id, source_id="src"))
    assert got == 200, payload
    data = data_of(payload)
    assert data["release_id"] == release_id
    assert [item["metric_key"] for item in data["candidates"]] == [metric_key]
    _assert_declared(_operation("GET", "/recall").response, data)
    got, payload = call("GET", _url("/recall", q="成交额", release_id=release_id))
    assert got == 200, payload
    assert [item["metric_key"] for item in data_of(payload)["candidates"]] == [metric_key]
