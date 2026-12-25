# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Persistent modeling must reuse authority, isolate spaces and never execute a join."""

import copy
import json

import pytest

from dataswarm.knowledge.engine.common import workspace_context, workspace_store
from dataswarm.knowledge.engine.common.meta_db import _connect, _exec
from dataswarm.knowledge.engine.glossary import db as terms
from dataswarm.knowledge.engine.semantic import browser
from dataswarm.knowledge.engine.semantic import workbench as wb
from dataswarm.knowledge.engine.semantic import workbench_store as models
from dataswarm.knowledge.engine.semantic.model import ColumnMeta, DataSourceMeta, MetadataSnapshot, TableMeta
from dataswarm.knowledge.service.v1.domains import semantic as semantic_v1  # noqa: F401  # 登记 /v1 语义层接口
from tests.unit_tests.knowledge_engine.v1.edke_helpers import call


@pytest.fixture
def model_env(monkeypatch, semantic_db):
    columns = [
        ColumnMeta("src", "sqlite", "shop", "orders", "order_id", data_type="TEXT"),
        ColumnMeta("src", "sqlite", "shop", "orders", "amount", data_type="DECIMAL"),
    ]
    snapshot = MetadataSnapshot(
        "s1",
        "run",
        DataSourceMeta("src", "sqlite", "sqlite://secret"),
        [],
        [TableMeta("src", "sqlite", "shop", "orders", columns=columns)],
    )
    sources = {"src": {"source_id": "src", "name": "交易库", "binding_generation": 1, "db_ref": "sqlite://secret"}}
    monkeypatch.setattr(browser, "_catalog", lambda *_: (sources, {"src": snapshot}, []))
    monkeypatch.setattr(browser.metric_store, "get_active_release", lambda _: None)
    monkeypatch.setattr(browser.metric_store, "list_effective_published", lambda _: [])
    conn = _connect()
    _exec(
        conn,
        "INSERT INTO dw_datasources (source_id,workspace_id,source_type,config,db_ref,created_at,updated_at,current_snapshot_id) "
        "VALUES ('src',?,'sqlite','{}','sqlite://secret','now','now','s1')",
        (models.workspace(),),
    )
    conn.commit()
    conn.close()
    return sources, snapshot, columns


@pytest.fixture
def default_workspace(semantic_db, monkeypatch, tmp_path):
    """/v1 的地址里带工作空间编号：让 default 工作空间指向本用例的临时元库。"""
    config = tmp_path / "datasource.yaml"
    config.write_text(
        json.dumps({"default_db": "sqlite://unused.db", "metadata_db": f"sqlite://{semantic_db}"}),
        encoding="utf-8",
    )
    monkeypatch.setattr(workspace_context, "_config_path", lambda: config)
    monkeypatch.setattr(workspace_store, "_registry_path", lambda: tmp_path / "workspaces.db")
    monkeypatch.delenv("JIUWENSWARM_DATASOURCE_DB", raising=False)
    monkeypatch.delenv("JIUWENSWARM_ORCH_DB", raising=False)


def create_entity(name="订单"):
    return wb.mutate({"action": "create-knowledge", "kind": "entity", "name": name, "definition": name + "的业务定义"})[
        "id"
    ]


def mapped_shape(identity, env):
    _, snapshot, cols = env
    return {
        "action": "save-entity",
        "id": identity,
        "revision": 1,
        "properties": [
            {
                "id": "amount",
                "name": "金额",
                "definition": "订单金额",
                "data_type": "number",
                "column_id": cols[1].node_id,
            }
        ],
        "mapping": {
            "source_id": "src",
            "table_id": snapshot.tables[0].node_id,
            "snapshot_id": "s1",
            "binding_generation": 1,
            "identity_column_id": cols[0].node_id,
            "grain": "每行一张订单",
            "evidence": "交易系统字典",
        },
    }


def test_entities_reuse_terms_and_views_persist_references(model_env):
    term = terms.create_term({"name": "订单", "definition": "客户交易请求"})
    identity = "term:" + term["term_id"]
    assert wb.read()["items"][0]["kind"] == "term"
    with pytest.raises(ValueError, match="同名"):
        create_entity()
    wb.mutate({"action": "save-entity", "id": identity, "revision": 0, "properties": [], "mapping": {}})
    assert wb.read()["items"][0]["kind"] == "entity"
    view = wb.mutate(
        {"action": "save-view", "name": "交易", "members": [identity], "positions": {identity: {"x": 2, "y": 3}}}
    )
    terms.update_term(term["term_id"], {"name": "交易订单"})
    catalog = wb.read()
    assert len(terms.list_terms()) == 1
    assert catalog["items"][0]["label"] == "交易订单"
    assert catalog["views"][0]["members"] == [identity]
    assert catalog["views"][0]["positions"][identity] == {"x": 2, "y": 3}
    assert models.records("view")[0]["id"] == view["id"]


def test_workbench_request_validates_workspace_once(monkeypatch, default_workspace):
    """Real HTTP dispatch and catalog reads share one validated workspace per request."""
    import threading
    from urllib.request import urlopen

    from dataswarm.knowledge.service import __main__ as service

    for number in range(10):
        terms.create_term({"name": f"业务概念{number}", "definition": "工作台目录读取回归"})
    calls = []
    real = workspace_context._workspace_records

    def counted_records():
        calls.append(1)
        return real()

    monkeypatch.setattr(workspace_context, "_workspace_records", counted_records)
    server = service.create_server("127.0.0.1", 0)
    service.install_handler(server)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = f"http://127.0.0.1:{server.server_address[1]}/v1/workspaces/default/semantic/workbench"
        for expected in (1, 2):
            with urlopen(url, timeout=10) as response:
                catalog = json.load(response)["data"]
            assert len(catalog["items"]) == 10
            assert len(calls) == expected
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_revision_and_view_validation_prevent_silent_overwrites(model_env):
    identity = create_entity()
    view = wb.mutate({"action": "save-view", "name": "交易", "members": [identity]})
    body = {"action": "save-view", **view}
    wb.mutate({**body, "name": "交易分析"})
    with pytest.raises(models.RevisionConflict):
        wb.mutate(body)
    # Creating a second view under an existing name is a duplicate, not a conflict.
    with pytest.raises(ValueError, match="同名"):
        wb.mutate({"action": "save-view", "name": "交易分析", "members": [identity]})
    for members in ([], ["other-workspace-id"], "not-a-list"):
        with pytest.raises(ValueError):
            wb.mutate({"action": "save-view", "name": "无效", "members": members})
    with pytest.raises(ValueError):
        wb.mutate(
            {
                "action": "save-view",
                "name": "坐标无效",
                "members": [identity],
                "positions": {identity: {"x": float("nan"), "y": 1}},
            }
        )


def test_mapping_checks_exact_table_generation_types_and_scope(model_env):
    identity = create_entity()
    body = mapped_shape(identity, model_env)
    for mapping in (
        {"source_id": "other"},
        {"snapshot_id": "old"},
        {"binding_generation": 2},
        {"identity_column_id": "missing"},
    ):
        bad = copy.deepcopy(body)
        bad["mapping"].update(mapping)
        with pytest.raises(ValueError):
            wb.mutate(bad)
    bad = copy.deepcopy(body)
    bad["properties"][0]["column_id"] = "another-table-column"
    with pytest.raises(ValueError, match="不属于"):
        wb.mutate(bad)
    bad = copy.deepcopy(body)
    bad["properties"][0]["data_type"] = "datetime"
    with pytest.raises(ValueError, match="不匹配"):
        wb.mutate(bad)
    saved = wb.mutate(body)
    assert saved["revision"] == 2
    catalog = wb.read()
    assert catalog["items"][0]["details"]["entity"]["mapping_status"] == "current"
    assert terms.get_term(identity[5:])["scope"]["column_ids"] == [body["properties"][0]["column_id"]]
    assert "sqlite://secret" not in json.dumps(catalog)
    with pytest.raises(models.RevisionConflict):
        wb.mutate(body)
    model_env[0]["src"]["binding_generation"] = 2
    assert wb.read()["items"][0]["details"]["entity"]["mapping_status"] == "stale"


def test_mapping_clear_removes_physical_scope(model_env):
    identity = create_entity()
    wb.mutate(mapped_shape(identity, model_env))
    wb.mutate({"action": "save-entity", "id": identity, "revision": 2, "mapping": {}, "properties": []})
    assert not terms.get_term(identity[5:])["scope"].get("column_ids")


def test_term_bound_to_a_whole_table_is_read_as_a_derived_entity(model_env):
    """绑定到整张表、没有绑定到具体列的术语就是这张表对应的业务对象：读取时派生实体结构，不写入保存记录。"""
    _, snapshot, columns = model_env
    table_id = snapshot.tables[0].node_id
    term = terms.create_term({"name": "订单", "definition": "客户交易请求"})
    identity = "term:" + term["term_id"]
    assert wb.read()["items"][0]["kind"] == "term"

    terms.update_term_scope(term["term_id"], {"table_ids": [table_id], "source_ids": ["src"]}, union=False)
    item = wb.read()["items"][0]
    assert item["kind"] == "entity" and item["kind_label"] == "实体"
    entity = item["details"]["entity"]
    assert entity["derived"] is True and entity["revision"] == 0
    assert entity["mapping_status"] == "current"
    assert entity["mapping"] == {
        "source_id": "src",
        "table_id": table_id,
        "snapshot_id": "s1",
        "binding_generation": 1,
    }
    # 属性取自这张表当前的列，类型按列的物理类型归类
    assert [(prop["name"], prop["data_type"], prop["column_id"]) for prop in entity["properties"]] == [
        ("order_id", "string", columns[0].node_id),
        ("amount", "number", columns[1].node_id),
    ]
    assert len({prop["id"] for prop in entity["properties"]}) == 2
    # 读取时派生：没有写入实体保存记录，因此不会进入分析使用的实体种子
    assert models.records("entity") == []

    # 绑定到具体列的术语仍然是术语
    column_term = terms.create_term({"name": "金额", "definition": "订单金额"})
    terms.update_term_scope(
        column_term["term_id"], {"table_ids": [table_id], "column_ids": [columns[1].node_id]}, union=False
    )
    kinds = {entry["label"]: entry["kind"] for entry in wb.read()["items"]}
    assert kinds == {"订单": "entity", "金额": "term"}

    # 绑定的表已不在当前快照里：不再当作实体
    terms.update_term_scope(term["term_id"], {"table_ids": ["tbl:removed"]}, union=False)
    assert next(entry for entry in wb.read()["items"] if entry["id"] == identity)["kind"] == "term"


def test_relations_validate_targets_reject_duplicates_and_never_create_joins(model_env):
    start, end = create_entity(), create_entity("客户")
    for target in (start, "unknown"):
        with pytest.raises(ValueError):
            wb.mutate(
                {"action": "save-relation", "source": start, "target": target, "label": "归属", "evidence": "字典"}
            )
    body = {
        "action": "save-relation",
        "source": start,
        "target": end,
        "label": "归属",
        "evidence": "业务字典",
        "cardinality": "N:1",
    }
    wb.mutate(body)
    # A repeated create reports the duplicate itself, not a revision conflict.
    with pytest.raises(ValueError, match="相同关系"):
        wb.mutate(body)
    assert wb.read()["edges"][0]["usage"] == "semantic_navigation"
    result = {"packs": {"glossary": [{"term_id": start[5:]}]}, "semantic_versions": {"snapshots": []}}
    wb.attach_context(result)
    context = result["packs"]["ontology_context"]
    assert context["relations"][0]["target"] == end
    assert context["usage"] == "semantic_navigation_only"
    assert "joins" not in result["packs"]
    from dataswarm.knowledge.engine.analysis.fetch_service import model_materials

    assert model_materials(result)["packs"]["ontology_context"]["relations"][0]["target"] == end
    edge = next(e for e in wb.read()["edges"] if e["editable"])
    updated = wb.mutate({"action": "save-relation", **edge, "label": "由客户发起", "evidence": "补充说明"})
    assert updated["id"] == edge["id"] and updated["revision"] == 2
    assert len(models.records("relation")) == 1


def test_analysis_uses_current_mapping_ignores_saved_view_scope(model_env):
    identity = create_entity()
    wb.mutate(mapped_shape(identity, model_env))
    wb.mutate({"action": "save-view", "name": "与订单无关", "members": [create_entity("客户")]})
    original = {
        "packs": {"glossary": [{"term_id": identity[5:]}]},
        "semantic_versions": {"snapshots": [{"source_id": "src", "snapshot_id": "s1"}]},
    }
    result = copy.deepcopy(original)
    wb.attach_context(result, ["src"])
    assert result["packs"]["ontology_context"]["entities"][0]["mapping"]["source_id"] == "src"
    for allowed, snapshot in (([], "s1"), (["src"], "old")):
        result = copy.deepcopy(original)
        result["semantic_versions"]["snapshots"][0]["snapshot_id"] = snapshot
        wb.attach_context(result, allowed)
        entity = result["packs"]["ontology_context"]["entities"][0]
        assert entity["mapping"] == {} and entity["properties"][0]["column_id"] == ""


def test_workspace_records_are_isolated_even_in_shared_connection(model_env, monkeypatch):
    create_entity()
    models.save("view", "view-shared", {"name": "空间一", "members": []}, 0)
    original = workspace_context.current_workspace()
    monkeypatch.setattr(
        workspace_context,
        "current_workspace",
        lambda: workspace_context.WorkspaceContext("other", "other", "", original.metadata_db_ref),
    )
    assert models.records("view") == []
    assert models.records("entity") == []


def test_api_reports_revision_conflict(model_env, default_workspace):
    identity = create_entity()
    body = {"action": "save-entity", "id": identity, "revision": 0, "properties": []}
    status, payload = call("PATCH", "/v1/workspaces/default/semantic/workbench", body)
    assert (status, payload["error"]["code"]) == (409, "REVISION_CONFLICT")


def test_entity_creation_rolls_back_term_if_model_write_fails(model_env, monkeypatch):
    def fail(*args, **kwargs):
        raise RuntimeError("model write failed")

    monkeypatch.setattr(models, "save", fail)
    with pytest.raises(RuntimeError):
        create_entity()
    assert terms.list_terms() == []


def test_definition_fingerprint_prevents_same_second_stale_updates(model_env):
    identity = create_entity()
    item = wb.read()["items"][0]
    body = {
        "action": "save-definition",
        "id": identity,
        "name": "交易订单",
        "definition": "新定义",
        "fingerprint": item["details"]["fingerprint"],
    }
    wb.mutate(body)
    with pytest.raises(models.RevisionConflict):
        wb.mutate({**body, "definition": "旧页面修改"})
    assert terms.get_term(identity[5:])["definition"] == "新定义"


def test_mapping_rechecks_source_before_transaction_commit(model_env, monkeypatch):
    identity = create_entity()
    original_read = wb.read

    def changed_read():
        result = original_read()
        conn = _connect()
        _exec(conn, "UPDATE dw_datasources SET binding_generation=2 WHERE source_id='src'")
        conn.commit()
        conn.close()
        return result

    monkeypatch.setattr(wb, "read", changed_read)
    with pytest.raises(ValueError, match="保存期间"):
        wb.mutate(mapped_shape(identity, model_env))
    assert models.records("entity")[0]["revision"] == 1
    assert not terms.get_term(identity[5:])["scope"].get("column_ids")


def test_entity_binding_seeds_existing_physical_expansion(model_env, monkeypatch):
    from dataswarm.knowledge.engine.analysis import graph_expand
    from dataswarm.knowledge.engine.analysis.model import RecallHit, RoadResult

    identity = create_entity()
    wb.mutate(mapped_shape(identity, model_env))
    _, snapshot, columns = model_env
    refs = wb.entity_seeds([identity[5:]], {"src": snapshot}, ["src"])
    assert refs == {snapshot.tables[0].node_id, columns[1].node_id}
    assert wb.entity_seeds([identity[5:]], {"src": snapshot}, []) == set()
    monkeypatch.setattr(graph_expand, "_cross_edges", lambda *args: {})
    road = RoadResult(
        "term", (RecallHit(kind="term", entity_id=identity[5:], label="订单", payload={"term_id": identity[5:]}),), "ok"
    )
    result = graph_expand.expand({"terms": road}, models.workspace(), {"src": snapshot}, source_ids=["src"])
    assert columns[1].node_id in {hit.entity_id for hit in result.columns}
    assert result.joins == []
    model_env[0]["src"]["binding_generation"] = 2
    assert wb.entity_seeds([identity[5:]], {"src": snapshot}, ["src"]) == set()


def test_dual_dialect_workbench_schema_is_complete():
    from pathlib import Path

    import sqlglot

    root = Path(__file__).resolve().parents[3] / "deploy/schema/ddl"
    for dialect in ("sqlite", "mysql"):
        ddl = (root / f"dw_ontology_workbench.ddl.{dialect}.sql").read_text(encoding="utf-8")
        parsed = sqlglot.parse_one(ddl, read=dialect)
        assert parsed.find(sqlglot.exp.Table).name == "dw_ontology_workbench"
        assert {"workspace_id", "record_kind", "record_id", "revision", "name_key", "body_json"} <= {
            node.name for node in parsed.find_all(sqlglot.exp.ColumnDef)
        }


def test_manual_rule_remains_candidate_until_existing_publication_checks_pass(model_env):
    created = wb.mutate(
        {
            "action": "create-knowledge",
            "kind": "rule",
            "name": "统计规则",
            "definition": "明确统计范围",
            "evidence": "业务规范",
            "payload": {"mode": "advisory", "evidence_ref": "业务规范"},
        }
    )
    item = next(n for n in wb.read()["items"] if n["id"] == created["id"])
    assert item["details"]["status"] == "candidate"
    with pytest.raises(ValueError, match="applicability"):
        wb.mutate({"action": "enable-knowledge", **created})
    assert wb.knowledge.get_asset(created["id"].removeprefix("knowledge:"))["status"] == "candidate"


def test_entity_context_is_bounded_and_explicit_about_truncation(model_env):
    identity = create_entity()
    properties = [
        {"id": f"p{i}", "name": f"属性{i}", "data_type": "string", "definition": "说明" * 1000} for i in range(20)
    ]
    wb.mutate({"action": "save-entity", "id": identity, "revision": 1, "properties": properties})
    result = {"packs": {"glossary": [{"term_id": identity[5:]}]}}
    wb.attach_context(result)
    assert result["packs"]["ontology_context"]["truncated"] is True
    assert len(json.dumps(result["packs"]["ontology_context"], ensure_ascii=False)) <= 12000


def test_stale_existing_context_is_removed_when_no_longer_recalled(model_env):
    result = {"packs": {"glossary": [], "ontology_context": {"entities": ["old"]}}}
    wb.attach_context(result)
    assert "ontology_context" not in result["packs"]


def test_workbench_http_roundtrip_saves_and_reloads_metadata(model_env, default_workspace):
    """Exercise real handler body decoding and response serialization over loopback."""
    import threading
    from urllib.request import Request, urlopen

    from dataswarm.knowledge.service import __main__ as service

    server = service.create_server("127.0.0.1", 0)
    service.install_handler(server)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = f"http://127.0.0.1:{server.server_address[1]}/v1/workspaces/default/semantic/workbench"

        def request(body=None):
            req = Request(
                url,
                json.dumps(body).encode() if body else None,
                method="PATCH" if body else "GET",
                headers={"Content-Type": "application/json"},
            )
            with urlopen(req, timeout=5) as response:
                return json.load(response)["data"]

        entity = request({"action": "create-knowledge", "kind": "entity", "name": "商品", "definition": "可交易的物品"})
        view = request({"action": "save-view", "name": "商品业务", "members": [entity["id"]]})
        result = request()
        assert result["items"][0]["id"] == entity["id"]
        assert result["views"][0]["id"] == view["id"]
        assert result["views"][0]["members"] == [entity["id"]]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_typed_relation_endpoints_and_physical_implementation(model_env):
    start, end = create_entity(), create_entity("客户")
    wb.mutate(mapped_shape(start, model_env))
    wb.mutate(mapped_shape(end, model_env))
    body = {
        "action": "save-relation",
        "source": start,
        "target": end,
        "relation_type": "business",
        "label": "归属",
        "evidence": "业务规范",
        "implementation": {
            "pairs": [{"left": model_env[2][0].node_id, "right": model_env[2][0].node_id}],
            "evidence": "关联字段字典",
        },
    }
    saved = wb.mutate(body)
    edge = next(e for e in wb.read()["edges"] if e.get("editable"))
    assert edge["implementation_status"] == "configured"
    assert saved["implementation"]["execution"] == "not_automatically_executable"
    invalid = copy.deepcopy(body)
    invalid["implementation"]["pairs"][0]["right"] = model_env[2][1].node_id
    with pytest.raises(ValueError, match="类型不匹配"):
        wb.mutate(invalid)
    with pytest.raises(ValueError, match="类型不匹配"):
        wb.mutate({**body, "relation_type": "applies"})
    wb.mutate({"action": "save-entity", "id": end, "revision": 2, "properties": [], "mapping": {}})
    assert next(e for e in wb.read()["edges"] if e.get("editable"))["implementation_status"] == "stale"


def test_history_records_entity_relation_and_view_changes(model_env):
    start, end = create_entity(), create_entity("客户")
    wb.mutate({"action": "save-relation", "source": start, "target": end, "label": "相关", "evidence": "说明"})
    wb.mutate({"action": "save-view", "name": "交易视图", "members": [start, end]})
    rows = wb.mutate({"action": "history", "id": start})["items"]
    assert {"entity_create", "relation_save"} <= {r["action"] for r in rows}
    all_rows = wb.mutate({"action": "history"})["items"]
    assert any(r["action"] == "view_save" for r in all_rows)
    assert all("actor" not in r and "payload_json" not in r for r in rows)
    # Each endpoint still lists the relation in its own history, but the workspace-wide
    # history shows the change once, under the relation.
    relation_saves = [r for r in all_rows if r["action"] == "relation_save"]
    assert len(relation_saves) == 1
    assert relation_saves[0]["summary"] == "订单 → 相关 → 客户"
    assert any(r["action"] == "relation_save" for r in wb.mutate({"action": "history", "id": end})["items"])


def test_structured_knowledge_edits_change_payload_scope_and_fail_stale_revision(model_env):
    target = create_entity()
    result = wb.mutate(
        {
            "action": "create-knowledge",
            "kind": "rule",
            "name": "统计成功记录",
            "definition": "成功的记录",
            "evidence": "业务规则",
            "scope": {"term_ids": [target[5:]]},
            "payload": {"mode": "advisory", "evidence_ref": "manual_review"},
        }
    )
    asset = wb.knowledge.get_asset(result["id"][10:])
    body = {
        "action": "save-definition",
        **result,
        "name": "统计有效记录",
        "definition": "只统计金额大于零的记录",
        "revision": asset["revision"],
        "scope": {"term_ids": [target[5:]]},
        "payload": {
            "mode": "fixed_filter",
            "field": model_env[2][1].node_id,
            "operator": ">",
            "value": 0,
            "evidence_ref": "manual_review",
        },
    }
    wb.mutate(body)
    asset = wb.knowledge.get_asset(result["id"][10:])
    assert asset["payload"]["value"] == 0
    assert asset["scope"]["column_ids"] == [model_env[2][1].node_id]
    assert asset["scope"]["source_ids"] == ["src"]
    with pytest.raises(models.RevisionConflict):
        wb.mutate(body)


def test_explicit_preview_omits_sensitive_fields_and_requires_saved_current_binding(model_env, monkeypatch):
    from dataswarm.knowledge.engine.datasource import access
    from dataswarm.knowledge.engine.semantic import repository

    identity = create_entity()
    wb.mutate(mapped_shape(identity, model_env))
    calls = []

    def read(body):
        calls.append(body)
        if body["operation"] == "context":
            return {"sql_dialect": "sqlite", "capabilities": {"query": True}}
        return {"rows": [[12.5]], "data_scope": {"complete": True}}

    monkeypatch.setattr(access, "read", read)
    monkeypatch.setattr(
        repository, "current_source", lambda sid: {"binding_generation": 1, "current_snapshot_id": "s1"}
    )
    result = wb.mutate({"action": "preview", "id": identity})
    assert result["rows"] == [[12.5]] and result["columns"] == ["amount"]
    assert "*" not in calls[1]["sql"] and "amount" in calls[1]["sql"] and calls[1]["limit"] == 10
    model_env[2][1].is_sensitive = True
    with pytest.raises(ValueError, match="非敏感"):
        wb.mutate({"action": "preview", "id": identity})


def test_usage_inspection_calls_real_context_boundary_and_never_executes_sql(model_env, monkeypatch):
    from dataswarm.knowledge.engine.analysis import service

    calls = []

    def context(question, source_ids):
        calls.append((question, source_ids))
        return {"route": "full_context", "packs": {"glossary": [{"name": "订单"}]}}

    monkeypatch.setattr(service, "build_context", context)
    result = wb.mutate({"action": "inspect-usage", "question": "订单有哪些字段？", "source_ids": ["src"]})
    assert calls == [("订单有哪些字段？", ["src"])]
    assert result["route"] == "full_context" and result["executed_sql"] is False
    with pytest.raises(ValueError):
        wb.mutate({"action": "inspect-usage", "question": "订单", "source_ids": ["foreign"]})


def test_published_revision_can_be_edited_and_atomically_replaces_previous(model_env):
    created = wb.mutate(
        {
            "action": "create-knowledge",
            "kind": "rule",
            "name": "通用统计规则",
            "definition": "统计规则",
            "evidence": "人工字典",
            "scope": {"workspace_wide": True},
            "payload": {"mode": "advisory", "evidence_ref": "manual_review"},
        }
    )
    wb.mutate({"action": "enable-knowledge", **created})
    entity = create_entity()
    view = wb.mutate({"action": "save-view", "name": "规则引用视图", "members": [created["id"], entity]})
    wb.mutate(
        {
            "action": "save-relation",
            "source": created["id"],
            "target": entity,
            "label": "适用于订单",
            "evidence": "适用说明",
        }
    )
    revised = wb.mutate({"action": "revise-knowledge", **created})
    candidate = wb.knowledge.get_asset(revised["id"][10:])
    wb.mutate(
        {
            "action": "save-definition",
            **revised,
            "revision": candidate["revision"],
            "name": "通用统计规则",
            "definition": "更新后的统计规则",
            "scope": {"workspace_wide": True},
            "payload": {"mode": "advisory", "evidence_ref": "manual_review"},
        }
    )
    wb.mutate({"action": "enable-knowledge", **revised})
    assert wb.knowledge.get_asset(created["id"][10:])["status"] == "retired"
    assert wb.knowledge.get_asset(revised["id"][10:])["status"] == "published"
    assert sum(asset["status"] == "published" for asset in wb.knowledge.list_assets()) == 1
    catalog = wb.read()
    assert revised["id"] in next(v for v in catalog["views"] if v["id"] == view["id"])["members"]
    assert next(e for e in catalog["edges"] if e.get("editable"))["source"] == revised["id"]


def test_manual_measures_relation_discovers_current_metric_without_graph_projection(model_env, monkeypatch):
    from types import SimpleNamespace

    from dataswarm.knowledge.engine.analysis import graph_expand
    from dataswarm.knowledge.engine.analysis.model import GRAPH_MEASURES_PREFIX, RecallHit, RoadResult
    from dataswarm.knowledge.engine.metrics import semantic_link

    identity = create_entity("实收金额概念")
    wid = models.workspace()
    metric = SimpleNamespace(
        metric_key="received", name="实收金额", description="成功收款", status="active", current_revision_id="r1"
    )
    revision = SimpleNamespace(
        revision_id="r1",
        status="published",
        display_name="实收合计",
        revision_no=1,
        unit="元",
        dependencies=(),
        definition_payload=lambda: {"unit": "元"},
    )
    binding = SimpleNamespace(
        datasource_ref="sqlite://secret",
        source_table="orders",
        column_map={"amount": "amount"},
        verify_status="verified",
    )
    monkeypatch.setattr(browser.metric_store, "list_effective_published", lambda _: [(metric, revision)])
    monkeypatch.setattr(browser.metric_store, "get_def_by_key", lambda w, key: metric if key == "received" else None)
    monkeypatch.setattr(browser.metric_store, "get_revision", lambda key: revision)
    monkeypatch.setattr(
        browser.metric_store, "published_revision", lambda m: revision if revision.status == "published" else None
    )
    monkeypatch.setattr(browser.metric_store, "list_bindings", lambda _: [binding])
    monkeypatch.setattr(browser.metric_store, "list_concept_maps", lambda *_a, **_k: [])
    monkeypatch.setattr(semantic_link, "resolve_source_map", lambda w: {"sqlite://secret": "src"})
    edge = wb.mutate(
        {
            "action": "save-relation",
            "source": "metric:received",
            "target": identity,
            "relation_type": "measures",
            "label": "度量",
            "evidence": "口径定义",
        }
    )
    road = RoadResult(
        "term",
        (RecallHit(kind="term", entity_id=identity[5:], label="实收金额概念", payload={"term_id": identity[5:]}),),
        "ok",
    )
    monkeypatch.setattr(graph_expand, "_cross_edges", lambda *args: {})
    expansion = graph_expand.expand({"terms": road}, wid, {"src": model_env[1]}, source_ids=["src"])
    assert expansion.metrics[0].entity_id == "received"
    assert any(mark.startswith(GRAPH_MEASURES_PREFIX) for mark in expansion.metrics[0].matched_on)
    assert model_env[2][1].node_id in {hit.entity_id for hit in expansion.columns}
    assert not wb.relation_seeds([identity[5:]], [], wid, [])["metrics"]
    revision.status = "outdated"
    assert not wb.relation_seeds([identity[5:]], [], wid, ["src"])["metrics"]
    wb.mutate({"action": "remove-relation", "id": edge["id"], "revision": edge["revision"]})
    assert not wb.relation_seeds([identity[5:]], [], wid, ["src"])["metrics"]


def test_view_and_relation_removal_respect_revision_and_preserve_knowledge(model_env):
    start, end = create_entity(), create_entity("客户")
    view = wb.mutate({"action": "save-view", "name": "可移除视图", "members": [start, end]})
    edge = wb.mutate({"action": "save-relation", "source": start, "target": end, "label": "相关", "evidence": "说明"})
    for action, record in (("remove-view", view), ("remove-relation", edge)):
        with pytest.raises(models.RevisionConflict):
            wb.mutate({"action": action, "id": record["id"], "revision": 0})
        wb.mutate({"action": action, "id": record["id"], "revision": record["revision"]})
    catalog = wb.read()
    assert len(catalog["items"]) == 2 and not catalog["views"] and not catalog["edges"]
    events = wb.mutate({"action": "history"})["items"]
    assert {"view_remove", "relation_remove"} <= {event["action"] for event in events}


def test_applies_relation_extends_rule_selection_and_removal_restores_original_scope(model_env):
    from dataswarm.knowledge.engine.knowledge import selection

    first, second = create_entity(), create_entity("客户")
    rule = wb.mutate(
        {
            "action": "create-knowledge",
            "kind": "rule",
            "name": "适用检查",
            "definition": "业务检查",
            "evidence": "业务说明",
            "scope": {"term_ids": [first[5:]]},
            "payload": {"mode": "advisory", "evidence_ref": "manual_review"},
        }
    )
    wb.mutate({"action": "enable-knowledge", **rule})
    assert not selection.rules_for_context({second[5:]})["rules"]
    edge = wb.mutate(
        {
            "action": "save-relation",
            "source": rule["id"],
            "target": second,
            "relation_type": "applies",
            "label": "适用于客户",
            "evidence": "业务适用规范",
        }
    )
    assert selection.rules_for_context({second[5:]})["rules"][0]["asset_id"] == rule["id"][10:]
    assert wb.knowledge.get_asset(rule["id"][10:])["scope"]["term_ids"] == [first[5:]]
    wb.mutate({"action": "remove-relation", "id": edge["id"], "revision": edge["revision"]})
    assert not selection.rules_for_context({second[5:]})["rules"]


def test_authored_measures_link_reads_real_metric_rows_and_bindings(model_env, monkeypatch):
    from dataswarm.knowledge.engine.analysis import graph_expand
    from dataswarm.knowledge.engine.analysis.model import RecallHit, RoadResult
    from dataswarm.knowledge.engine.metrics import semantic_link
    from dataswarm.knowledge.engine.metrics import store as metrics
    from dataswarm.knowledge.engine.metrics.model import Binding, ExpressionSpec, MetricRevision

    identity = create_entity("收款业务")
    wid = models.workspace()
    definition = metrics.create_def(workspace_id=wid, metric_key="manual.received", name="实收合计")
    revision = MetricRevision(
        revision_id="manual-r1",
        metric_id=definition.metric_id,
        workspace_id=wid,
        revision_no=1,
        metric_type="atomic",
        status="published",
        created_at="now",
        expression=ExpressionSpec(resolved_dialect="ANSI_SQL", dialects={"ANSI_SQL": "SUM(orders.amount)"}),
    )
    metrics.create_revision(revision)
    metrics.set_current_revision(definition.metric_id, revision.revision_id)
    metrics.create_binding(
        Binding(
            binding_id="manual-binding",
            revision_id=revision.revision_id,
            workspace_id=wid,
            datasource_ref="sqlite://secret",
            source_table="orders",
            column_map={"amount": "amount"},
            verify_status="verified",
            created_at="now",
        )
    )
    monkeypatch.setattr(semantic_link, "resolve_source_map", lambda _: {"sqlite://secret": "src"})
    monkeypatch.setattr(
        browser.metric_store,
        "list_effective_published",
        lambda _: [(metrics.get_def(definition.metric_id), metrics.get_revision(revision.revision_id))],
    )
    edge = wb.mutate(
        {
            "action": "save-relation",
            "source": "metric:manual.received",
            "target": identity,
            "relation_type": "measures",
            "label": "度量收款",
            "evidence": "口径说明",
        }
    )
    monkeypatch.setattr(graph_expand, "_cross_edges", lambda *_: {})
    road = RoadResult(
        "term",
        (RecallHit(kind="term", entity_id=identity[5:], label="收款业务", payload={"term_id": identity[5:]}),),
        "ok",
    )
    result = graph_expand.expand({"terms": road}, wid, {"src": model_env[1]}, source_ids=["src"])
    assert [m.entity_id for m in result.metrics] == ["manual.received"]
    assert model_env[2][1].node_id in {hit.entity_id for hit in result.columns}
    wb.mutate({"action": "remove-relation", "id": edge["id"], "revision": edge["revision"]})
    assert not wb.relation_seeds([identity[5:]], [], wid, ["src"])["metrics"]
