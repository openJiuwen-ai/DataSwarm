# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""分析链的 Release 固定版本（G5 第三批）：会话 pin / 活跃版本选定、Release 内容消费与失效拒绝。"""
from __future__ import annotations

import itertools
import json
import sqlite3

from dataswarm.knowledge.engine.analysis import compile_provider, context_pack
from dataswarm.knowledge.engine.analysis.model import RecallHit
from dataswarm.knowledge.engine.common.schema.ensure import ensure_system_schema
from dataswarm.knowledge.engine.metrics import semantic_link
from dataswarm.knowledge.engine.metrics import store as metric_store
from dataswarm.knowledge.engine.release import context as release_context
from dataswarm.knowledge.service.internal_auth import get_struct_change_token
from tests.unit_tests.knowledge_engine.v1.edke_helpers import (
    call,
    data_of,
    import_release_package,
    memory_store,
    unbind_release,
)
from tests.unit_tests.web.conftest import WORKSPACE, write_published_snapshot

BASE = f"/v1/workspaces/{WORKSPACE}"
_KEYS = itertools.count()
TOKEN_HEADER = "X-Jiuwen-Struct-Change-Token"


def _meta_path(meta_ref: str) -> str:
    return meta_ref.removeprefix("sqlite://")


def _seed_term(meta_ref: str, term_id: str, name: str, definition: str = "定义") -> None:
    with sqlite3.connect(_meta_path(meta_ref)) as conn:
        conn.execute(
            "INSERT INTO dw_ontology_terms (term_id,name,definition,synonyms,status,owner,source,tags,"
            "fingerprint,scope_json,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (term_id, name, definition, "[]", "active", "", "manual", "", "", "{}", "2026-01-01", "2026-01-01"),
        )


def _seed_rule(meta_ref: str, asset_id: str, title: str) -> None:
    with sqlite3.connect(_meta_path(meta_ref)) as conn:
        conn.execute(
            "INSERT INTO dw_business_knowledge (asset_id,workspace_id,asset_type,title,content,scope_json,"
            "source_json,status,lineage_id,active,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (asset_id, WORKSPACE, "rule", title, "规则正文",
             json.dumps({"workspace_wide": True}), "{}", "published", asset_id, 1,
             "2026-01-01", "2026-01-01"),
        )


def _publish_release() -> str:
    with memory_store():
        status, payload = call("POST", f"{BASE}/releases:publish", {},
                               {"Idempotency-Key": f"release-{next(_KEYS)}"})
    assert status == 201, payload
    return str(data_of(payload)["release_id"])


def _start_analysis(question: str, session_id: str = "") -> dict:
    with memory_store():
        status, payload = call("POST", f"{BASE}/analyses", {"question_raw": question, "session_id": session_id})
    assert status == 200, payload
    return data_of(payload)


def _context(analysis_id: str, attempt_id: str) -> tuple[int, dict]:
    with memory_store():
        return call("POST", f"{BASE}/analyses/{analysis_id}:context", {"attempt_id": attempt_id})


def _host(operation: str, session_id: str, body: dict | None = None) -> dict:
    headers = {TOKEN_HEADER: get_struct_change_token()}
    with memory_store():
        status, payload = call("POST", f"{BASE}/analysis-sessions/{session_id}:{operation}", body or {},
                               headers, client_address="127.0.0.1")
    assert status == 200, payload
    return data_of(payload)


def _session(session_id: str) -> tuple[int, dict]:
    with memory_store():
        return call("GET", f"{BASE}/sessions/{session_id}")


def _create_metric() -> tuple[str, str]:
    body = {
        "metric_key": "commerce.gmv", "name": "成交额", "target_db_type": "sqlite",
        "expression": "SUM(orders.amount_cny)", "unit": "CNY", "time_dimension": "orders.paid_at",
        "allowed_dimensions": ["orders.region"],
        "binding": {"datasource_alias": "biz_sales", "source_table": "orders",
                    "column_map": {"amount_cny": "amount_cny", "region": "region", "paid_at": "paid_at"}},
    }
    with memory_store():
        status, payload = call("POST", f"{BASE}/metrics", body, {"Idempotency-Key": f"metric-{next(_KEYS)}"})
    assert status == 201, payload
    created = data_of(payload)
    return str(created["metric"]["metric_id"]), str(created["revision"]["revision_id"])


def _import_release_with_metric(meta_ref: str) -> str:
    metric_id, revision_id = _create_metric()
    with sqlite3.connect(_meta_path(meta_ref)) as conn:
        conn.row_factory = sqlite3.Row
        definition = dict(conn.execute("SELECT * FROM dw_metric_defs WHERE metric_id=?", (metric_id,)).fetchone())
        revision = dict(conn.execute("SELECT * FROM dw_metric_revisions WHERE revision_id=?",
                                     (revision_id,)).fetchone())
        binding = dict(conn.execute("SELECT * FROM dw_metric_bindings WHERE revision_id=?",
                                    (revision_id,)).fetchone())
    definition["current_revision_id"] = revision_id
    definition["status"] = "active"
    revision["status"] = "published"
    from dataswarm.knowledge.engine.release import protocol
    package = protocol.from_rows({"metric_defs": [definition], "metric_revisions": [revision], "metric_bindings": [binding]})
    with memory_store():
        task, _created = import_release_package(package, key=f"import-{next(_KEYS)}",
                                                workspace_id=WORKSPACE)
    assert task["status"] == "succeeded", task
    return str(task["result_ref"])


def test_host_begin_binds_product_session_to_active_release(e2e) -> None:
    meta_ref = e2e["meta_ref"]
    ensure_system_schema(meta_ref)
    _seed_term(meta_ref, "term_seed", "成交额")
    release_id = _publish_release()

    _host("begin", "host-s1")
    status, payload = _session("host-s1")
    assert status == 200
    assert data_of(payload)["release_id"] == release_id
    assert data_of(payload)["status"] == "open"


def test_host_begin_rejects_an_unbound_active_release(e2e) -> None:
    meta_ref = e2e["meta_ref"]
    ensure_system_schema(meta_ref)
    _seed_term(meta_ref, "term_seed", "成交额")
    release_id = _publish_release()
    _host("begin", "before-invalid")
    assert data_of(_session("before-invalid")[1])["release_id"] == release_id

    unbind_release(release_id, "引用的物理对象已删除")
    with memory_store():
        status, payload = call("POST", f"{BASE}/analysis-sessions/after-invalid:begin", {},
                               {TOKEN_HEADER: get_struct_change_token()}, client_address="127.0.0.1")
    assert status == 409 and payload["error"]["code"] == "RELEASE_BINDING_UNAVAILABLE"
    assert _session("after-invalid")[0] == 404


def test_host_begin_takes_the_fork_source_through_the_route(e2e) -> None:
    """fork 的 begin 请求体带 ``forked_from``：路由的请求体声明必须接受这个字段（B_10 的通道）。

    请求体只接受声明过的字段：rail 与引擎各有单测，但只要没有一条测试穿过路由，
    漏声明的字段就只会在 fork 任务的第一轮对话被发现（422）。
    """
    meta_ref = e2e["meta_ref"]
    ensure_system_schema(meta_ref)
    _seed_term(meta_ref, "term_seed", "成交额")
    release_id = _publish_release()

    # 来源固定了版本：fork 接管同一个版本
    _host("begin", "host-bound")
    assert data_of(_session("host-bound")[1])["release_id"] == release_id
    _host("begin", "fork-of-bound", {"forked_from": "host-bound"})
    assert data_of(_session("fork-of-bound")[1])["release_id"] == release_id

    # 来源未绑定（清空生效版本后开的任务）：fork 保持未绑定，即使此刻有生效版本
    with memory_store():
        status, payload = call("POST", f"{BASE}/sessions", {"session_id": "host-live"},
                               {"Idempotency-Key": f"sess-{next(_KEYS)}"})
    assert status == 201, payload
    _host("begin", "fork-of-live", {"forked_from": "host-live"})
    assert data_of(_session("fork-of-live")[1])["release_id"] is None

    # 请求体仍然只接受声明过的字段
    with memory_store():
        status, payload = call("POST", f"{BASE}/analysis-sessions/fork-typo:begin", {"forked_form": "host-bound"},
                               {TOKEN_HEADER: get_struct_change_token()}, client_address="127.0.0.1")
    assert (status, payload["error"]["code"]) == (422, "VALIDATION_FAILED")


def test_host_invoke_start_pins_active_release_and_reads_it(e2e) -> None:
    meta_ref = e2e["meta_ref"]
    ensure_system_schema(meta_ref)
    write_published_snapshot(e2e)
    _seed_term(meta_ref, "term_a", "成交额")
    release_id = _publish_release()
    _host("begin", "host-start")
    started = _host("invoke", "host-start", {
        "action": "start", "payload": {"question_raw": "成交额"}, "skill_loaded": True,
        "skill_available": True, "source_text": "成交额",
    })
    assert started["analysis_id"]
    receipt = started["receipt"]
    assert receipt["release_id"] == release_id
    assert receipt["context"]["semantic_versions"]["release_id"] == release_id
    assert any(item["term_id"] == "term_a" for item in receipt["context"]["packs"]["glossary"])


def test_analysis_start_pins_session_binding_only(e2e) -> None:
    meta_ref = e2e["meta_ref"]
    ensure_system_schema(meta_ref)
    _seed_term(meta_ref, "term_seed", "成交额")
    release_id = _publish_release()

    with memory_store():
        status, payload = call("POST", f"{BASE}/sessions",
                               {"session_id": "pinned", "release_id": release_id},
                               {"Idempotency-Key": f"sess-{next(_KEYS)}"})
    assert status == 201, payload

    bound = _start_analysis("成交额", session_id="pinned")
    assert bound["release_id"] == release_id
    # 未绑定会话不再按 active 补绑（F_44）：无绑定也是终态，保持活读（release_id 空）
    with memory_store():
        status, payload = call("POST", f"{BASE}/sessions", {"session_id": "unbound"},
                               {"Idempotency-Key": f"sess-{next(_KEYS)}"})
    assert status == 201, payload
    assert data_of(payload)["release_id"] is None
    selected = _start_analysis("成交额", session_id="unbound")
    assert selected["release_id"] == ""
    assert data_of(_session("unbound")[1])["release_id"] is None
    # 无会话启动同样活读（不读 active）
    assert _start_analysis("成交额")["release_id"] == ""


def test_analysis_start_rejects_unbound_when_require_release(e2e, monkeypatch) -> None:
    """企业实例（DATASWARM_REQUIRE_RELEASE）：未绑定不能活读启动分析；带绑定的照常。"""
    meta_ref = e2e["meta_ref"]
    ensure_system_schema(meta_ref)
    _seed_term(meta_ref, "term_seed", "成交额")
    release_id = _publish_release()

    with memory_store():
        status, payload = call("POST", f"{BASE}/sessions", {"session_id": "unbound"},
                               {"Idempotency-Key": f"sess-{next(_KEYS)}"})
    assert status == 201, payload
    monkeypatch.setenv("DATASWARM_REQUIRE_RELEASE", "1")
    # 未绑定的会话活读被拒：请先绑定或发布版本
    status, payload = call("POST", f"{BASE}/analyses", {"question_raw": "成交额", "session_id": "unbound"})
    assert status == 400, payload
    assert payload["error"]["code"] == "BAD_REQUEST"
    assert "DATASWARM_REQUIRE_RELEASE" in payload["error"]["message"]
    # 已绑定的会话不受开关影响
    with memory_store():
        status, payload = call("POST", f"{BASE}/sessions", {"session_id": "bound", "release_id": release_id},
                               {"Idempotency-Key": f"sess-{next(_KEYS)}"})
    assert status == 201, payload
    bound = _start_analysis("成交额", session_id="bound")
    assert bound["release_id"] == release_id


def test_analysis_without_any_release_stays_on_live_tables(e2e) -> None:
    meta_ref = e2e["meta_ref"]
    ensure_system_schema(meta_ref)
    _seed_term(meta_ref, "term_live", "成交额")
    started = _start_analysis("成交额")
    assert started["release_id"] == ""
    status, payload = _context(started["analysis_id"], "attempt-1")
    assert status == 200, payload
    data = data_of(payload)
    assert any(item["term_id"] == "term_live" for item in data["packs"]["glossary"])


def test_pinned_analysis_context_reads_release_content_only(e2e) -> None:
    meta_ref = e2e["meta_ref"]
    ensure_system_schema(meta_ref)
    write_published_snapshot(e2e)
    _seed_term(meta_ref, "term_a", "成交额")
    _seed_rule(meta_ref, "rule_a", "成交额口径规则")
    release1 = _publish_release()
    # 发布后修改 Working Copy：新术语、新规则不回溯进旧 Release
    _seed_term(meta_ref, "term_b", "新术语")
    _seed_rule(meta_ref, "rule_b", "新规则")
    release2 = _publish_release()
    assert release2 != release1

    # 会话固定旧版本
    with memory_store():
        call("POST", f"{BASE}/sessions", {"session_id": "pinned-old", "release_id": release1},
             {"Idempotency-Key": f"sess-{next(_KEYS)}"})
    started = _start_analysis("成交额和新术语", session_id="pinned-old")
    assert started["release_id"] == release1

    status, payload = _context(started["analysis_id"], "attempt-1")
    assert status == 200, payload
    data = data_of(payload)
    assert data["semantic_versions"]["release_id"] == release1
    glossary_ids = {item["term_id"] for item in data["packs"]["glossary"]}
    assert "term_a" in glossary_ids and "term_b" not in glossary_ids
    rule_ids = {item["asset_id"] for item in data["packs"]["knowledge_rules"]}
    assert "rule_a" in rule_ids and "rule_b" not in rule_ids

    # active 已切到 release2，但旧分析仍固定 release1；无会话的新分析活读 Working Copy（F_44）
    status, payload = _context(started["analysis_id"], "attempt-2")
    assert status == 200, payload
    assert data_of(payload)["semantic_versions"]["release_id"] == release1
    fresh = _start_analysis("成交额和新术语")
    assert fresh["release_id"] == ""
    status, payload = _context(fresh["analysis_id"], "attempt-1")
    assert status == 200, payload
    fresh_glossary = {item["term_id"] for item in data_of(payload)["packs"]["glossary"]}
    assert {"term_a", "term_b"} <= fresh_glossary

    # Release 失效后固定它的分析拒绝继续消费，不静默迁移到新版本
    unbind_release(release1, "test invalid")
    status, payload = _context(started["analysis_id"], "attempt-3")
    assert status == 400
    assert "无法绑定" in payload["error"]["message"]


def test_analysis_metric_compile_reads_pinned_release_content(e2e) -> None:
    meta_ref = e2e["meta_ref"]
    ensure_system_schema(meta_ref)
    write_published_snapshot(e2e)
    release_id = _import_release_with_metric(meta_ref)
    # 活表改归档后仍能从固定版本编译（证明读的是 Release 内容）
    with sqlite3.connect(_meta_path(meta_ref)) as conn:
        conn.execute("UPDATE dw_metric_defs SET status='archived' WHERE metric_key='commerce.gmv'")

    component = {"selected_metrics": ["commerce.gmv"], "dimensions": ["orders.region"], "source_id": "biz_sales",
                 "time": {"dimension": "orders.paid_at", "start": "2026-08-01", "end_exclusive": "2026-09-01"}}
    with release_context.pinned(release_id, workspace_id=WORKSPACE):
        compiled = compile_provider.compile_request({"component": component})
        recalled = metric_store.list_effective_published(WORKSPACE)
        contexts = semantic_link.build_semantic_context(WORKSPACE, "commerce.gmv", None)
        recall_candidates, _warnings = context_pack.metric_candidates(
            [RecallHit(kind="metric", entity_id="commerce.gmv", label="成交额")], WORKSPACE)
    assert compiled["covered"] is True, compiled
    assert compiled["release_id"] == release_id
    assert [metric.metric_key for metric, _revision in recalled] == ["commerce.gmv"]
    assert contexts.label == "成交额"
    assert len(recall_candidates) == 1
    # 固定版本内容里没有的指标不被召回/编译
    with release_context.pinned(release_id, workspace_id=WORKSPACE):
        missing = compile_provider.compile_request(
            {"component": {**component, "selected_metrics": ["commerce.other"]}})
    assert missing["covered"] is False and missing["action"] == "fix_plan"


def test_release_live_equivalence_for_published_dependent_metrics(e2e):
    """Compilation, dependency closure, concept maps and execution use the same service."""
    from dataswarm.knowledge.engine.metrics import service as metrics
    from dataswarm.knowledge.engine.metrics import store
    from dataswarm.knowledge.engine.release import context, protocol
    from dataswarm.knowledge.engine.release import service as release_service
    from tests.unit_tests.web.test_metrics_v2_e2e import _AOV_SPEC, _import_and_publish

    ensure_system_schema(e2e['meta_ref'])
    published = _import_and_publish(e2e)
    ids = published['revision_ids']
    live = metrics.query(_AOV_SPEC, WORKSPACE, source_id='biz_sales')
    maps = {rid: sorted((m.relation_type,m.target_ref) for m in store.list_concept_maps(rid, status='confirmed')) for rid in ids}
    assert any(maps.values()) and len(ids) == 3
    view = release_service.publish()
    assert view['is_active'] and view['status'] == 'ready', view
    document, _ = release_service.load_release_content(view['release_id'])
    data = protocol.canonical_bytes(document)
    assert e2e['business_ref'].encode() not in data and b'dataswarm:metric:demo:' not in data
    assert b'ossie_raw' not in data and b'verified_sql' not in data
    with context.pinned(view['release_id']):
        assert all(store.get_revision(rid).revision_id == rid for rid in ids)
        assert store.get_revision('unknown-revision') is None
        assert store.get_def_by_key('other-workspace', 'commerce.aov') is None
        assert not store.list_defs('other-workspace')
        assert {rid: sorted((m.relation_type,m.target_ref) for m in store.list_concept_maps(rid, status='confirmed')) for rid in ids} == maps
        pinned = metrics.query(_AOV_SPEC, WORKSPACE, source_id='biz_sales')
        assert pinned.compiled.release_id == view['release_id']
        assert pinned.compiled.sql == live.compiled.sql and pinned.compiled.params == live.compiled.params
        assert pinned.rows == live.rows and len(live.rows) == 3
        assert pinned.authoritative and pinned.path == live.path == 'compiler'
