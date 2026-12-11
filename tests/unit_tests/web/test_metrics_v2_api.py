# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""V2 HTTP API 端点测试（/api/dataagent/metrics/v2/*）。

FakeHandler 直测 controller 入口（模式照 test_inspection_endpoints.py）；
存储/业务库/语义图用 conftest 的 ``e2e`` fixture，LLM 打桩。旧端点（/metrics
无 v2 前缀）不受影响的回归由旧 api 的消费方（dashboard 前端）与既有测试保证。
"""
from __future__ import annotations

import json
from urllib.parse import parse_qs, urlparse

import pytest

from dataswarm.knowledge.engine.metrics import api_v2
from dataswarm.knowledge.engine.metrics import store
from tests.unit_tests.web.conftest import OSSIE_EXAMPLE, WORKSPACE

AOV = "commerce.aov"
GMV = "commerce.gmv"
PREFIX = "/api/dataagent/metrics/v2"


class FakeResponse:
    def __init__(self):
        self.status = None
        self.payload = None

    def capture(self, status, payload):
        self.status = status
        self.payload = payload


class FakeHandler:
    """满足 api_v2 所需的最小 handler 面：_write_json / _query_arg / headers / rfile。"""

    def __init__(self, path: str, body: dict | None = None):
        self.parsed = urlparse(path)
        self.path = self.parsed.path
        self.headers = {"Content-Length": str(len(json.dumps(body))) if body else "0"}
        self.rfile = _FakeRfile(json.dumps(body).encode() if body else b"")
        self._resp = FakeResponse()

    def _write_json(self, status, payload):
        self._resp.capture(status, payload)

    def _query_arg(self, parsed, name):
        return {k: v[0] for k, v in parse_qs(parsed.query).items()}.get(name)

    @property
    def response(self):
        return self._resp


class _FakeRfile:
    def __init__(self, data: bytes):
        self._data = data

    def read(self, _length):
        return self._data


def _get(path: str) -> FakeHandler:
    return FakeHandler(path)


def _post(path: str, body: dict) -> FakeHandler:
    return FakeHandler(path, body)


def _spec_json(metric: str, grain: str = "") -> str:
    time_obj = {"dimension": "orders.paid_at", "start": "2026-08-01",
                "end_exclusive": "2026-09-01"}
    if grain:
        time_obj["grain"] = grain
    return json.dumps({"spec": {"metrics": [metric], "group_by": ["orders.region"],
                                "time": time_obj}, "clarifications": []})


@pytest.fixture
def api(e2e, monkeypatch):
    """e2e 环境 + LLM 桩 + 语义层指向 e2e 的图目录。"""
    monkeypatch.setenv("DATASWARM_METRICS_SEMANTICA_ENABLED", "true")
    from tests.unit_tests.web.conftest import write_published_snapshot

    write_published_snapshot(e2e)
    yield e2e


# ==========================================================================
# health / list / get
# ==========================================================================
def test_recall_returns_only_published_definitions_and_bounds_results(api, monkeypatch):
    from dataswarm.knowledge.engine.analysis import recall
    from dataswarm.knowledge.engine.analysis.model import RecallHit, RoadResult
    from dataswarm.knowledge.engine.metrics import versioning

    versioning.import_ossie(OSSIE_EXAMPLE.read_text(encoding="utf-8"), WORKSPACE,
                           target_db_type="sqlite")
    # Candidate revisions must not be offered as governed definitions.
    handler = _get(f"{PREFIX}/recall?q=sales&limit=1&source_id=biz_sales")
    api_v2.handle_get(handler, handler.parsed)
    assert handler.response.status == 200
    assert handler.response.payload["candidates"] == []

    _confirm_all_candidates()
    versioning.publish_release(WORKSPACE, _imported_revision_ids(), published_by="tester")
    hits = tuple(RecallHit(kind="metric", entity_id=key, label=key,
                          channels=[("lexical", .9)], matched_on=["lexical:name"])
                 for key in (GMV, AOV))
    monkeypatch.setattr(recall, "recall_all", lambda q, wid, roads: {
        "metrics": RoadResult("metric", hits, "ok")})
    handler = _get(f"{PREFIX}/recall?q=sales&limit=1&source_id=biz_sales")
    api_v2.handle_get(handler, handler.parsed)
    candidates = handler.response.payload["candidates"]
    assert len(candidates) == 1
    assert candidates[0]["revision_id"]
    assert candidates[0]["definition"]["expression"]
    assert candidates[0]["definition"]["time_dimension"] == "orders.paid_at"
    assert candidates[0]["bindings"][0]["source_id"] == "biz_sales"
    # 不指定数据源时，在当前工作空间的全部已注册源里召回
    handler = _get(f"{PREFIX}/recall?q=sales&limit=5")
    api_v2.handle_get(handler, handler.parsed)
    assert handler.response.status == 200
    assert {c["metric_key"] for c in handler.response.payload["candidates"]} == {GMV, AOV}
    assert all(c["bindings"][0]["source_id"] == "biz_sales" for c in handler.response.payload["candidates"])
    other = _get(f"{PREFIX}/recall?q=sales&limit=1&source_id=unregistered")
    api_v2.handle_get(other, other.parsed)
    assert other.response.status == 400
    assert other.response.payload["error"] == "source_unavailable"


def test_recall_requires_a_question(api):
    handler = _get(f"{PREFIX}/recall")
    api_v2.handle_get(handler, handler.parsed)
    assert handler.response.status == 400


def test_metric_tokens_preserve_acronyms_in_chinese():
    assert "GMV" in store._tokenize("统计支付GMV")
    assert "付G" not in store._tokenize("统计支付GMV")


def test_recall_follows_confirmed_term_binding_without_selecting_metric(api, monkeypatch):
    from dataswarm.knowledge.engine.analysis import recall
    from dataswarm.knowledge.engine.analysis.model import RecallHit, RoadResult
    from dataswarm.knowledge.engine.glossary import db as glossary
    from dataswarm.knowledge.engine.metrics import versioning

    versioning.import_ossie(OSSIE_EXAMPLE.read_text(encoding="utf-8"), WORKSPACE, target_db_type="sqlite")
    _confirm_all_candidates()
    versioning.publish_release(WORKSPACE, _imported_revision_ids(), published_by="tester")
    term = glossary.create_term({"name": "业务流水", "definition": "已确认成交额"})
    versioning.bind_term(WORKSPACE, GMV, term["term_id"])
    hit = RecallHit(kind="term", entity_id=term["term_id"], label="业务流水", matched_on=["alias"])
    monkeypatch.setattr(recall, "recall_all", lambda *a, **k: {
        "terms": RoadResult("term", (hit,), "ok"), "metrics": RoadResult("metric", (), "no_hit")})
    handler = _get(f"{PREFIX}/recall?q=业务流水&source_id=biz_sales")
    api_v2.handle_get(handler, handler.parsed)
    assert handler.response.status == 200, handler.response.payload
    candidates = handler.response.payload["candidates"]
    assert [c["metric_key"] for c in candidates] == [GMV]
    assert "selected_metrics" not in candidates[0]


def test_recall_rejects_unauthorized_source_before_retrieval(api, monkeypatch):
    handler = _get(f"{PREFIX}/recall?q=sales&source_id=foreign")
    api_v2.handle_get(handler, handler.parsed)
    assert handler.response.status == 400
    assert handler.response.payload["error"] == "source_unavailable"


def test_recall_source_registry_failure_is_not_reported_as_unbound(api, monkeypatch):
    from dataswarm.knowledge.engine.datasource import store as sources

    def offline(*args):
        raise RuntimeError("source registry offline")

    monkeypatch.setattr(sources, "list_sources", offline)
    handler = _get(f"{PREFIX}/recall?q=sales&source_id=biz_sales")
    api_v2.handle_get(handler, handler.parsed)
    assert handler.response.status == 200
    assert handler.response.payload["channel_status"] == "unavailable"
    assert handler.response.payload["warnings"] == ["metric_source_map_unavailable"]


def test_health_reports_semantic_layer(api):
    handler = _get(f"{PREFIX}/health")
    api_v2.handle_get(handler, handler.parsed)
    assert handler.response.status == 200
    assert handler.response.payload["enabled"] is True
    assert "semantic" in handler.response.payload


def test_list_empty_then_import(api):
    handler = _get(f"{PREFIX}/metrics")
    api_v2.handle_get(handler, handler.parsed)
    assert handler.response.status == 200
    assert handler.response.payload["metrics"] == []

    import_handler = _post(f"{PREFIX}/ossie/import",
                           {"content": OSSIE_EXAMPLE.read_text(encoding="utf-8"), "source_id": "biz_sales"})
    api_v2.handle_post(import_handler, import_handler.parsed)
    assert import_handler.response.status == 200
    payload = import_handler.response.payload
    assert payload["created"] is True
    assert len(payload["revisions"]) == 3
    assert len(payload["candidate_mappings"]) == 7  # dependsOn×2 + num/den×2 + concept×3

    handler2 = _get(f"{PREFIX}/metrics")
    api_v2.handle_get(handler2, handler2.parsed)
    keys = {m["metric_key"] for m in handler2.response.payload["metrics"]}
    assert keys == {GMV, "commerce.paid_order_count", AOV}
    # 未发布：current_revision 为 None
    assert all(m["current_revision"] is None for m in handler2.response.payload["metrics"])


def test_list_pagination_and_status_filter(api):
    _post_import(api)

    # 不带 page 保持全量（dwcli 等旧调用方兼容）
    full = _get(f"{PREFIX}/metrics")
    api_v2.handle_get(full, full.parsed)
    assert len(full.response.payload["metrics"]) == 3
    assert full.response.payload["total"] == 3
    assert full.response.payload["status_counts"] == {"published": 0, "draft": 3, "outdated": 0}

    # 服务端分页：总数不随页大小变
    page1 = _get(f"{PREFIX}/metrics?page=1&page_size=2")
    api_v2.handle_get(page1, page1.parsed)
    assert len(page1.response.payload["metrics"]) == 2
    assert page1.response.payload["total"] == 3
    page2 = _get(f"{PREFIX}/metrics?page=2&page_size=2")
    api_v2.handle_get(page2, page2.parsed)
    assert len(page2.response.payload["metrics"]) == 1
    assert page2.response.payload["total"] == 3

    # 状态筛选下推：未发布全命中，已发布为 0
    drafts = _get(f"{PREFIX}/metrics?status=draft&page=1&page_size=1")
    api_v2.handle_get(drafts, drafts.parsed)
    assert drafts.response.payload["total"] == 3
    published = _get(f"{PREFIX}/metrics?status=published")
    api_v2.handle_get(published, published.parsed)
    assert published.response.payload["total"] == 0

    # 发布一个原子指标后，published 命中且 counts 同步
    metric = store.get_def_by_key(WORKSPACE, GMV)
    revision_id = store.list_revisions(metric.metric_id)[0].revision_id
    pub = _post(f"{PREFIX}/releases/publish", {"revision_ids": [revision_id]})
    api_v2.handle_post(pub, pub.parsed)
    assert pub.response.status == 200
    after = _get(f"{PREFIX}/metrics?status=published")
    api_v2.handle_get(after, after.parsed)
    assert after.response.payload["total"] == 1
    assert after.response.payload["status_counts"] == {"published": 1, "draft": 2, "outdated": 0}

    # keyword 与分页组合
    hit = _get(f"{PREFIX}/metrics?keyword=commerce&page=1&page_size=2")
    api_v2.handle_get(hit, hit.parsed)
    assert hit.response.payload["total"] == 3
    assert len(hit.response.payload["metrics"]) == 2

    # 排序白名单：非法列回退 metric_key，不报错也不注入
    bad_sort = _get(f"{PREFIX}/metrics?sort=drop_table&order=desc&page=1&page_size=3")
    api_v2.handle_get(bad_sort, bad_sort.parsed)
    assert bad_sort.response.status == 200
    assert len(bad_sort.response.payload["metrics"]) == 3
    # 按最近更新倒序同样可用
    recent = _get(f"{PREFIX}/metrics?sort=updated_at&order=desc&page=1&page_size=3")
    api_v2.handle_get(recent, recent.parsed)
    assert recent.response.status == 200


def test_get_unknown_key_404(api):
    handler = _get(f"{PREFIX}/metrics/commerce.nope")
    api_v2.handle_get(handler, handler.parsed)
    assert handler.response.status == 404


def test_import_requires_content(api):
    handler = _post(f"{PREFIX}/ossie/import", {})
    api_v2.handle_post(handler, handler.parsed)
    assert handler.response.status == 400
    assert "content" in handler.response.payload["detail"]


# ==========================================================================
# 发布与语义上下文
# ==========================================================================
def _imported_revision_ids() -> list[str]:
    return [r.revision_id for m in store.list_defs(WORKSPACE)
            for r in store.list_revisions(m.metric_id)]


def _confirm_all_candidates() -> None:
    for revision_id in _imported_revision_ids():
        for mapping in store.list_concept_maps(revision_id, status="candidate"):
            if mapping.relation_type in ("numerator", "denominator"):
                from dataswarm.knowledge.engine.metrics import versioning
                versioning.confirm_mapping(mapping.mapping_id, confirmed_by="api-test")


def test_context_before_publish_reports_projection_required(api):
    _post_import(api)
    handler = _get(f"{PREFIX}/metrics/{AOV}/context")
    api_v2.handle_get(handler, handler.parsed)
    assert handler.response.status == 400
    assert handler.response.payload["error"] == "PROJECTION_REQUIRED"


def test_publish_then_context_and_query(api, monkeypatch):
    _post_import(api)
    _confirm_all_candidates()
    revision_ids = _imported_revision_ids()

    pub = _post(f"{PREFIX}/releases/publish",
                {"revision_ids": revision_ids, "label": "api-test", "published_by": "t"})
    api_v2.handle_post(pub, pub.parsed)
    assert pub.response.status == 200
    assert pub.response.payload["release"]["status"] == "published"
    # 投影状态随部署环境（图开关/可达性）在 published/skipped/failed 间变化——
    # 发布本身成功即可，投影真相源是 dw_metric_releases 行，不读图；
    # skipped=开关关（刻意未做）、failed=真故障（reproject 可修复）
    assert pub.response.payload["projection"]["projection_status"] in {"published", "failed", "skipped"}

    ctx = _get(f"{PREFIX}/metrics/{AOV}/context")
    api_v2.handle_get(ctx, ctx.parsed)
    assert ctx.response.status == 200
    context = ctx.response.payload["context"]
    assert context["numerator"] == GMV
    assert context["denominator"] == "commerce.paid_order_count"

    # ask 链已退场：主 Agent 直构 QuerySpec 走 /query 权威通路（服务端零 LLM）
    exec_h = _post(f"{PREFIX}/query", {**json.loads(_spec_json(AOV))["spec"], "source_id": "biz_sales"})
    api_v2.handle_post(exec_h, exec_h.parsed)
    assert exec_h.response.status == 200
    exec_payload = exec_h.response.payload
    assert exec_payload["row_count"] == 3
    # 召回打分口径断言随 V2 ask 退场删除（build_catalog 聚合器已退役，
    # 通道级行为由 test_metrics_v4_routing / test_metrics_embedding 挂
    # semantic_link 活函数覆盖）


def _post_import(api) -> None:
    handler = _post(f"{PREFIX}/ossie/import",
                    {"content": OSSIE_EXAMPLE.read_text(encoding="utf-8"), "source_id": "biz_sales"})
    api_v2.handle_post(handler, handler.parsed)
    assert handler.response.status == 200


# ==========================================================================
# query 端点
# ==========================================================================
def test_query_endpoint_executes_and_logs(api, monkeypatch):
    _post_import(api)
    _confirm_all_candidates()
    pub = _post(f"{PREFIX}/releases/publish",
                {"revision_ids": _imported_revision_ids()})
    api_v2.handle_post(pub, pub.parsed)
    assert pub.response.status == 200

    body = {"metrics": [GMV], "group_by": ["orders.region"],
            "source_id": "biz_sales",
            "time": {"dimension": "orders.paid_at", "start": "2026-08-01",
                     "end_exclusive": "2026-09-01"}}
    handler = _post(f"{PREFIX}/query", body)
    api_v2.handle_post(handler, handler.parsed)
    assert handler.response.status == 200
    payload = handler.response.payload
    assert payload["path"] == "compiler"
    assert payload["authoritative"] is True
    by_region = {row["region"]: row for row in payload["rows"]}
    assert float(by_region["east"]["commerce_gmv"]) == 400.0
    assert float(by_region["north"]["commerce_gmv"]) == 0.0
    # 追溯可查
    logs = _get(f"{PREFIX}/query-log?limit=10")
    api_v2.handle_get(logs, logs.parsed)
    assert logs.response.status == 200
    assert any(q["path"] == "compiler" for q in logs.response.payload["queries"])


def test_query_invalid_spec_400_envelope(api):
    handler = _post(f"{PREFIX}/query", {"metrics": []})
    api_v2.handle_post(handler, handler.parsed)
    assert handler.response.status == 400
    payload = handler.response.payload
    assert payload["error"] == "QUERY_PLAN_INVALID"
    assert set(payload) >= {"error", "detail", "request_id", "retryable"}


# ==========================================================================
# 反馈闭环
# ==========================================================================
def test_feedback_endpoint_creates_verified_sql(api, monkeypatch):
    _post_import(api)
    _confirm_all_candidates()
    pub = _post(f"{PREFIX}/releases/publish",
                {"revision_ids": _imported_revision_ids()})
    api_v2.handle_post(pub, pub.parsed)

    # ask 链已退场：直构 spec 走 /query 造执行记录（verified 只固化执行过的查询）
    exec_h = _post(f"{PREFIX}/query", {**json.loads(_spec_json(GMV))["spec"], "source_id": "biz_sales"})
    api_v2.handle_post(exec_h, exec_h.parsed)
    query_id = exec_h.response.payload["query_id"]

    fb = _post(f"{PREFIX}/query-log/{query_id}/feedback",
               {"feedback": "verified", "confirmed_by": "t"})
    api_v2.handle_post(fb, fb.parsed)
    assert fb.response.status == 200
    assert fb.response.payload["verified_id"]

    # verified 池可查（第三路召回信号）
    assert store.list_verified_sql(WORKSPACE)


# ==========================================================================
# 指标 CRUD：手动建 / 改身份 / 新修订 / 删除
# ==========================================================================
MANUAL_KEY = "commerce.manual_gmv"


def _manual_body(*, key: str = MANUAL_KEY, expression: str = "SUM(orders.amount_cny)") -> dict:
    return {
        "metric_key": key,
        "source_id": "biz_sales",
        "name": "手工 GMV",
        "description": "手建指标",
        "owner": "alice",
        "revision": {
            "metric_type": "atomic",
            "expression": expression,
            "unit": "CNY",
            "synonyms": ["手建成交额"],
            "time_dimension": "orders.paid_at",
            "allowed_dimensions": ["orders.region"],
            "time_grains": ["day", "month"],
        },
        "binding": {"datasource_alias": "biz_sales", "source_table": "orders"},
    }


def _create_manual(api, **kwargs) -> dict:
    handler = _post(f"{PREFIX}/metrics", _manual_body(**kwargs))
    api_v2.handle_post(handler, handler.parsed)
    assert handler.response.status == 200, handler.response.payload
    return handler.response.payload


def test_create_metric_lists_with_crud_columns(api):
    payload = _create_manual(api)
    revision = payload["revision"]
    assert revision["revision_no"] == 1
    assert revision["status"] == "candidate"
    # 表达式经 sqlglot 解析：算子与字段回给表单（写错在保存时暴露）
    assert revision["parsed_operator"] == "sum"
    assert "orders.amount_cny" in revision["parsed_fields"]
    assert revision["unparsed_reason"] is None
    # 绑定经已注册数据源解析为 verified，列映射默认恒等
    assert revision["binding"]["verify_status"] == "verified"
    assert revision["binding"]["column_map"]["amount_cny"] == "amount_cny"

    listing = _get(f"{PREFIX}/metrics")
    api_v2.handle_get(listing, listing.parsed)
    item = next(m for m in listing.response.payload["metrics"]
                if m["metric_key"] == MANUAL_KEY)
    assert item["revision_count"] == 1
    assert item["has_published"] is False
    assert item["updated_at"]
    assert item["owner"] == "alice"

    # keyword 服务端过滤
    hit = _get(f"{PREFIX}/metrics?keyword=manual")
    api_v2.handle_get(hit, hit.parsed)
    assert [m["metric_key"] for m in hit.response.payload["metrics"]] == [MANUAL_KEY]
    miss = _get(f"{PREFIX}/metrics?keyword=no-such-metric")
    api_v2.handle_get(miss, miss.parsed)
    assert miss.response.payload["metrics"] == []

    detail = _get(f"{PREFIX}/metrics/{MANUAL_KEY}")
    api_v2.handle_get(detail, detail.parsed)
    assert detail.response.status == 200
    assert detail.response.payload["metric"]["description"] == "手建指标"
    assert len(detail.response.payload["revisions"]) == 1


def test_create_metric_rejects_duplicate_key(api):
    _create_manual(api)
    handler = _post(f"{PREFIX}/metrics", _manual_body())
    api_v2.handle_post(handler, handler.parsed)
    assert handler.response.status == 400
    assert "已存在" in handler.response.payload["detail"]


def test_update_metric_identity(api):
    _create_manual(api)
    handler = _post(f"{PREFIX}/metrics/{MANUAL_KEY}/update",
                    {"name": "改名后的 GMV", "owner": "bob"})
    api_v2.handle_post(handler, handler.parsed)
    assert handler.response.status == 200
    metric = handler.response.payload["metric"]
    assert metric["name"] == "改名后的 GMV"
    assert metric["owner"] == "bob"

    detail = _get(f"{PREFIX}/metrics/{MANUAL_KEY}")
    api_v2.handle_get(detail, detail.parsed)
    assert detail.response.payload["metric"]["name"] == "改名后的 GMV"

    empty = _post(f"{PREFIX}/metrics/{MANUAL_KEY}/update", {"name": "  "})
    api_v2.handle_post(empty, empty.parsed)
    assert empty.response.status == 400


def test_create_revision_carries_binding(api):
    _create_manual(api)
    handler = _post(f"{PREFIX}/metrics/{MANUAL_KEY}/revisions", {
        "source_id": "biz_sales",
        "metric_type": "atomic",
        "expression": "SUM(orders.amount_cny) * 2",
        "unit": "CNY",
        "time_dimension": "orders.paid_at",
        "allowed_dimensions": ["orders.region"],
        "time_grains": ["day"],
    })
    api_v2.handle_post(handler, handler.parsed)
    assert handler.response.status == 200, handler.response.payload
    revision = handler.response.payload["revision"]
    assert revision["revision_no"] == 2
    assert revision["status"] == "candidate"
    # 未显式带绑定 → 复制上一修订（新修订发布后仍能取数）
    assert revision["binding"]["source_table"] == "orders"
    assert revision["binding"]["verify_status"] == "verified"

    detail = _get(f"{PREFIX}/metrics/{MANUAL_KEY}")
    api_v2.handle_get(detail, detail.parsed)
    assert len(detail.response.payload["revisions"]) == 2
    # 身份未被修订流程改动
    assert detail.response.payload["metric"]["name"] == "手工 GMV"


def test_create_revision_ratio_requires_two_deps(api):
    _create_manual(api)
    handler = _post(f"{PREFIX}/metrics/{MANUAL_KEY}/revisions", {
        "source_id": "biz_sales",
        "metric_type": "ratio",
        "dependencies": ["commerce.gmv"],
    })
    api_v2.handle_post(handler, handler.parsed)
    assert handler.response.status == 400
    assert "恰好声明 2 个" in handler.response.payload["detail"]


def test_delete_unpublished_cascades(api):
    _post_import(api)  # Ossie 导入产生候选映射，验证级联清理
    handler = _post(f"{PREFIX}/metrics/{GMV}/delete", {})
    api_v2.handle_post(handler, handler.parsed)
    assert handler.response.status == 200
    outcome = handler.response.payload
    assert outcome["deleted"] is True
    assert outcome["revisions"] >= 1
    assert outcome["mappings"] >= 1
    assert outcome["projection"]["status"] == "not_required"

    listing = _get(f"{PREFIX}/metrics")
    api_v2.handle_get(listing, listing.parsed)
    assert GMV not in {m["metric_key"] for m in listing.response.payload["metrics"]}
    # 同批导入的其他指标不受影响
    assert AOV in {m["metric_key"] for m in listing.response.payload["metrics"]}

    gone = _get(f"{PREFIX}/metrics/{GMV}")
    api_v2.handle_get(gone, gone.parsed)
    assert gone.response.status == 404


def test_delete_published_requires_force(api):
    created = _create_manual(api)
    revision_id = created["revision"]["revision_id"]
    pub = _post(f"{PREFIX}/releases/publish", {"revision_ids": [revision_id]})
    api_v2.handle_post(pub, pub.parsed)
    assert pub.response.status == 200

    blocked = _post(f"{PREFIX}/metrics/{MANUAL_KEY}/delete", {})
    api_v2.handle_post(blocked, blocked.parsed)
    assert blocked.response.status == 400
    assert "force" in blocked.response.payload["detail"]

    still_there = _get(f"{PREFIX}/metrics")
    api_v2.handle_get(still_there, still_there.parsed)
    assert MANUAL_KEY in {m["metric_key"] for m in still_there.response.payload["metrics"]}

    forced = _post(f"{PREFIX}/metrics/{MANUAL_KEY}/delete", {"force": True})
    api_v2.handle_post(forced, forced.parsed)
    assert forced.response.status == 200
    assert forced.response.payload["deleted"] is True
    # 无 Neo4j 环境时重投影降级 failed，但删除本身成功（真相源=元数据库）
    assert forced.response.payload["projection"]["status"] in ("ok", "failed")

    gone = _get(f"{PREFIX}/metrics/{MANUAL_KEY}")
    api_v2.handle_get(gone, gone.parsed)
    assert gone.response.status == 404


# ==========================================================================
# 未知路由 404 / 旧前缀不受影响
# ==========================================================================
def test_unknown_v2_route_404(api):
    handler = _get(f"{PREFIX}/nonexistent")
    api_v2.handle_get(handler, handler.parsed)
    assert handler.response.status == 404


def test_v2_dispatch_leaves_legacy_routes(api):
    """v2 分发命中后旧路由不执行——旧端点契约不受新代码影响。"""
    from dataswarm.knowledge.engine.metrics import api as legacy_api

    assert api_v2.is_v2(f"{PREFIX}/query") is True
    assert api_v2.is_v2("/api/dataagent/metrics/query") is False
    assert api_v2.is_v2("/api/dataagent/metrics") is False
    # 旧 is_route 仍认整个前缀
    assert legacy_api.is_route("/api/dataagent/metrics/v2/health") is True
