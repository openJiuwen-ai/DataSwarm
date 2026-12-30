# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""指标语义层的端到端接口测试（``/v1/workspaces/{workspace_id}/metrics/*``）。

请求经 ``/v1`` 路由发出（身份、参数校验、幂等和信封都是真实的路由行为，只是不启动 HTTP 服务）；
存储、业务库和语义图用 conftest 的 ``e2e`` 夹具，LLM 打桩。接口自己的契约（声明、校验、错误码、幂等）
由 ``tests/unit_tests/knowledge_engine/v1/test_edke_v1_metrics.py`` 锁定，这里看的是完整链路：
导入 → 确认候选映射 → 发布 → 语义上下文 → 查询 → 追溯 → 反馈，以及手工指标的增删改。
"""
from __future__ import annotations

import itertools
import json
from urllib.parse import urlparse

import pytest

from dataswarm.knowledge.engine.metrics import store
from tests.unit_tests.knowledge_engine.v1.edke_helpers import call, memory_store
from tests.unit_tests.web.conftest import OSSIE_EXAMPLE, WORKSPACE

AOV = "commerce.aov"
GMV = "commerce.gmv"
PREFIX = f"/v1/workspaces/{WORKSPACE}/metrics"
_KEYS = itertools.count()


class FakeResponse:
    """一次 ``/v1`` 响应。

    ``status`` 是 HTTP 状态码。``payload`` 沿用这些用例原来的读法：成功时是信封里的 ``data``；
    失败时是 ``{"error": 稳定错误码, "detail": 说明, "retryable}``（正式信封是 ``error: {code, message, retryable}``）。
    """

    def __init__(self, status: int, data: dict | None, failure: dict | None):
        self.status = status
        self._data, self._failure = data, failure

    @property
    def payload(self) -> dict:
        return self._data if self._failure is None else self._failure


class FakeHandler:
    """一次经 ``/v1`` 路由发出的请求：地址（可以带查询串）、请求体，以及发出后的响应。"""

    def __init__(self, path: str, body: dict | None = None):
        self.parsed = urlparse(path)
        self.body = body
        self._response: FakeResponse | None = None

    def _serve(self, method: str, **query: str) -> None:
        # 写请求带幂等键：每个请求一把新键，重试重放的语义由 /v1 的契约测试覆盖
        headers = {"Idempotency-Key": f"e2e-{next(_KEYS)}"} if method == "POST" else {}
        suffix = "".join(f"&{key}={value}" for key, value in query.items())
        with memory_store():
            status, payload = call(method, f"{self.parsed.path}?{self.parsed.query}{suffix}", self.body, headers)
        failure = payload.get("error")
        self._response = FakeResponse(
            status,
            None if failure else payload["data"],
            {"error": failure["code"], "detail": failure["message"], "retryable": failure["retryable"]}
            if failure else None,
        )

    @property
    def response(self) -> FakeResponse:
        assert self._response is not None, "request was not served"
        return self._response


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


def publish_ontology_release() -> str:
    """把当前 Working Copy（已发布的指标口径）打成一个 OntoNexus Release，返回 release_id。"""
    with memory_store():
        status, payload = call("POST", f"/v1/workspaces/{WORKSPACE}/releases:publish", {},
                               {"Idempotency-Key": f"release-{next(_KEYS)}"})
    assert status == 201, payload
    return payload["data"]["release_id"]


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
def _seed_term_and_publish_release() -> str:
    with memory_store():
        status, payload = call("POST", f"/v1/workspaces/{WORKSPACE}/glossary/terms",
                               {"name": "成交额", "definition": "已支付订单金额"},
                               {"Idempotency-Key": f"recall-term-{next(_KEYS)}"})
    assert status == 201, payload
    return publish_ontology_release()


def test_recall_returns_only_published_definitions_and_bounds_results(api, monkeypatch):
    from dataswarm.knowledge.engine.analysis import recall
    from dataswarm.knowledge.engine.analysis.model import RecallHit, RoadResult
    from dataswarm.knowledge.engine.metrics import versioning

    empty_release = _seed_term_and_publish_release()
    versioning.import_ossie(OSSIE_EXAMPLE.read_text(encoding="utf-8"), WORKSPACE,
                           target_db_type="sqlite")
    # Candidate revisions must not be offered as governed definitions.
    handler = _get(f"{PREFIX}/recall?q=sales&limit=1&source_id=biz_sales&release_id={empty_release}")
    handler._serve("GET")
    assert handler.response.status == 200
    assert handler.response.payload["candidates"] == []
    assert handler.response.payload["release_id"] == empty_release

    _confirm_all_candidates()
    versioning.publish_release(WORKSPACE, _imported_revision_ids(), published_by="tester")
    release_id = publish_ontology_release()
    hits = tuple(RecallHit(kind="metric", entity_id=key, label=key,
                          channels=[("lexical", .9)], matched_on=["lexical:name"])
                 for key in (GMV, AOV))
    monkeypatch.setattr(recall, "recall_all", lambda q, wid, roads: {
        "metrics": RoadResult("metric", hits, "ok")})
    handler = _get(f"{PREFIX}/recall?q=sales&limit=1&source_id=biz_sales&release_id={release_id}")
    handler._serve("GET")
    candidates = handler.response.payload["candidates"]
    assert len(candidates) == 1
    assert candidates[0]["revision_id"]
    assert candidates[0]["definition"]["expression"]
    assert candidates[0]["definition"]["time_dimension"] == "orders.paid_at"
    assert candidates[0]["bindings"][0]["source_id"] == "biz_sales"
    # 不指定数据源时，在当前工作空间的全部已注册源里召回
    handler = _get(f"{PREFIX}/recall?q=sales&limit=5&release_id={release_id}")
    handler._serve("GET")
    assert handler.response.status == 200
    assert {c["metric_key"] for c in handler.response.payload["candidates"]} == {GMV, AOV}
    assert all(c["bindings"][0]["source_id"] == "biz_sales" for c in handler.response.payload["candidates"])
    # 指定了没有登记的数据源：取回之前就拒绝，不区分「不存在」和「不属于这个空间」
    other = _get(f"{PREFIX}/recall?q=sales&limit=1&source_id=unregistered&release_id={release_id}")
    other._serve("GET")
    assert other.response.status == 404
    assert other.response.payload["error"] == "SOURCE_NOT_FOUND"
    # 不带 release_id 是实时召回（个人实例默认活读）：当前生效批次里就是这两个口径
    live = _get(f"{PREFIX}/recall?q=sales&limit=5")
    live._serve("GET")
    assert live.response.status == 200
    assert live.response.payload["release_id"] == ""
    assert {c["metric_key"] for c in live.response.payload["candidates"]} == {GMV, AOV}
    # 未知版本 404
    unknown = _get(f"{PREFIX}/recall?q=sales&release_id=rel_missing")
    unknown._serve("GET")
    assert (unknown.response.status, unknown.response.payload["error"]) == (404, "RELEASE_NOT_FOUND")


def test_recall_requires_a_question(api):
    release_id = _seed_term_and_publish_release()
    handler = _get(f"{PREFIX}/recall?release_id={release_id}")
    handler._serve("GET")
    assert handler.response.status == 422
    assert handler.response.payload["error"] == "VALIDATION_FAILED"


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
    release_id = publish_ontology_release()
    hit = RecallHit(kind="term", entity_id=term["term_id"], label="业务流水", matched_on=["alias"])
    monkeypatch.setattr(recall, "recall_all", lambda *a, **k: {
        "terms": RoadResult("term", (hit,), "ok"), "metrics": RoadResult("metric", (), "no_hit")})
    handler = _get(f"{PREFIX}/recall?q=业务流水&source_id=biz_sales&release_id={release_id}")
    handler._serve("GET")
    assert handler.response.status == 200, handler.response.payload
    candidates = handler.response.payload["candidates"]
    assert [c["metric_key"] for c in candidates] == [GMV]
    assert "selected_metrics" not in candidates[0]


def test_recall_rejects_unauthorized_source_before_retrieval(api, monkeypatch):
    release_id = _seed_term_and_publish_release()
    handler = _get(f"{PREFIX}/recall?q=sales&source_id=foreign&release_id={release_id}")
    handler._serve("GET")
    assert handler.response.status == 404
    assert handler.response.payload["error"] == "SOURCE_NOT_FOUND"


def test_recall_source_registry_failure_is_not_reported_as_unbound(api, monkeypatch):
    from dataswarm.knowledge.engine.datasource import store as sources

    release_id = _seed_term_and_publish_release()

    def offline(*args):
        raise RuntimeError("source registry offline")

    monkeypatch.setattr(sources, "list_sources", offline)
    handler = _get(f"{PREFIX}/recall?q=sales&source_id=biz_sales&release_id={release_id}")
    handler._serve("GET")
    assert handler.response.status == 200
    assert handler.response.payload["channel_status"] == "unavailable"
    assert handler.response.payload["warnings"] == ["metric_source_map_unavailable"]


def test_health_reports_semantic_layer(api):
    handler = _get(f"{PREFIX}/health")
    handler._serve("GET")
    assert handler.response.status == 200
    assert handler.response.payload["enabled"] is True
    assert "semantic" in handler.response.payload


def test_list_empty_then_import(api):
    handler = _get(f"{PREFIX}")
    handler._serve("GET")
    assert handler.response.status == 200
    assert handler.response.payload["items"] == []

    import_handler = _post(f"{PREFIX}:import-ossie",
                           {"content": OSSIE_EXAMPLE.read_text(encoding="utf-8"), "source_id": "biz_sales"})
    import_handler._serve("POST")
    assert import_handler.response.status == 200
    payload = import_handler.response.payload
    assert payload["created"] is True
    assert len(payload["revisions"]) == 3
    assert len(payload["candidate_mappings"]) == 7  # dependsOn×2 + num/den×2 + concept×3

    handler2 = _get(f"{PREFIX}")
    handler2._serve("GET")
    keys = {m["metric_key"] for m in handler2.response.payload["items"]}
    assert keys == {GMV, "commerce.paid_order_count", AOV}
    # 未发布：current_revision 为 None
    assert all(m["current_revision"] is None for m in handler2.response.payload["items"])


def test_list_pagination_and_status_filter(api):
    _post_import(api)

    # 不带 page 保持全量（dwcli 等旧调用方兼容）
    full = _get(f"{PREFIX}")
    full._serve("GET")
    assert len(full.response.payload["items"]) == 3
    assert full.response.payload["total"] == 3
    assert full.response.payload["status_counts"] == {"published": 0, "draft": 3, "outdated": 0}

    # 服务端分页：总数不随页大小变；第二页用第一页给的游标取
    page1 = _get(f"{PREFIX}?page_size=2")
    page1._serve("GET")
    assert len(page1.response.payload["items"]) == 2
    assert page1.response.payload["total"] == 3
    page2 = _get(f"{PREFIX}?page_size=2&page_token={page1.response.payload['next_page_token']}")
    page2._serve("GET")
    assert len(page2.response.payload["items"]) == 1
    assert page2.response.payload["total"] == 3
    assert page2.response.payload["next_page_token"] == ""

    # 状态筛选下推：未发布全命中，已发布为 0
    drafts = _get(f"{PREFIX}?status=draft&page_size=1")
    drafts._serve("GET")
    assert drafts.response.payload["total"] == 3
    published = _get(f"{PREFIX}?status=published")
    published._serve("GET")
    assert published.response.payload["total"] == 0

    # 发布一个原子指标后，published 命中且 counts 同步
    metric = store.get_def_by_key(WORKSPACE, GMV)
    revision_id = store.list_revisions(metric.metric_id)[0].revision_id
    pub = _post(f"{PREFIX}/releases:publish", {"revision_ids": [revision_id]})
    pub._serve("POST")
    assert pub.response.status == 200
    after = _get(f"{PREFIX}?status=published")
    after._serve("GET")
    assert after.response.payload["total"] == 1
    assert after.response.payload["status_counts"] == {"published": 1, "draft": 2, "outdated": 0}

    # keyword 与分页组合
    hit = _get(f"{PREFIX}?keyword=commerce&page_size=2")
    hit._serve("GET")
    assert hit.response.payload["total"] == 3
    assert len(hit.response.payload["items"]) == 2

    # 排序列只能取声明过的：别的列名在连元数据库之前就被拒绝
    bad_sort = _get(f"{PREFIX}?sort=drop_table&order=desc")
    bad_sort._serve("GET")
    assert (bad_sort.response.status, bad_sort.response.payload["error"]) == (422, "VALIDATION_FAILED")
    # 按最近更新倒序同样可用
    recent = _get(f"{PREFIX}?sort=updated_at&order=desc")
    recent._serve("GET")
    assert recent.response.status == 200
    assert len(recent.response.payload["items"]) == 3


def test_get_unknown_key_404(api):
    handler = _get(f"{PREFIX}/commerce.nope")
    handler._serve("GET")
    assert handler.response.status == 404


def test_import_requires_content(api):
    handler = _post(f"{PREFIX}:import-ossie", {})
    handler._serve("POST")
    assert handler.response.status == 422
    assert handler.response.payload["error"] == "VALIDATION_FAILED"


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


def test_context_reads_live_without_release_and_rejects_unknown_release(api):
    _post_import(api)
    # 不带 release_id 是实时读（个人实例默认活读），不按必填参数拒绝；
    # 口径还没发布时读不到上下文，报的是业务错误
    unpublished = _get(f"{PREFIX}/{AOV}/context")
    unpublished._serve("GET")
    assert (unpublished.response.status, unpublished.response.payload["error"]) == (400, "SEMANTIC_CONTEXT_EMPTY")
    _confirm_all_candidates()
    pub = _post(f"{PREFIX}/releases:publish", {"revision_ids": _imported_revision_ids()})
    pub._serve("POST")
    assert pub.response.status == 200
    release_id = publish_ontology_release()
    live = _get(f"{PREFIX}/{AOV}/context")
    live._serve("GET")
    assert live.response.status == 200
    assert live.response.payload["release_id"] == ""
    pinned = _get(f"{PREFIX}/{AOV}/context?release_id={release_id}")
    pinned._serve("GET")
    assert pinned.response.status == 200
    assert live.response.payload["context"] == pinned.response.payload["context"]
    # 未知版本 404
    missing = _get(f"{PREFIX}/{AOV}/context?release_id=rel_none")
    missing._serve("GET")
    assert missing.response.status == 404
    assert missing.response.payload["error"] == "RELEASE_NOT_FOUND"


def test_publish_then_context_and_query(api, monkeypatch):
    _post_import(api)
    _confirm_all_candidates()
    revision_ids = _imported_revision_ids()

    pub = _post(f"{PREFIX}/releases:publish",
                {"revision_ids": revision_ids, "label": "api-test", "published_by": "t"})
    pub._serve("POST")
    assert pub.response.status == 200
    assert pub.response.payload["release"]["status"] == "published"
    # 投影状态随部署环境（图开关/可达性）在 published/skipped/failed 间变化——
    # 发布本身成功即可，投影真相源是 dw_metric_releases 行，不读图；
    # skipped=开关关（刻意未做）、failed=真故障（reproject 可修复）
    assert pub.response.payload["projection"]["projection_status"] in {"published", "failed", "skipped"}

    release_id = publish_ontology_release()
    ctx = _get(f"{PREFIX}/{AOV}/context?release_id={release_id}")
    ctx._serve("GET")
    assert ctx.response.status == 200
    context = ctx.response.payload["context"]
    assert context["numerator"] == GMV
    assert context["denominator"] == "commerce.paid_order_count"

    # ask 链已退场：主 Agent 直构 QuerySpec 走 /query 权威通路（服务端零 LLM）
    exec_h = _post(f"{PREFIX}:query", {**json.loads(_spec_json(AOV))["spec"],
                                       "release_id": release_id, "source_id": "biz_sales"})
    exec_h._serve("POST")
    assert exec_h.response.status == 200
    exec_payload = exec_h.response.payload
    assert exec_payload["row_count"] == 3
    assert exec_payload["release_id"] == release_id
    # 召回打分口径断言随 V2 ask 退场删除（build_catalog 聚合器已退役，
    # 通道级行为由 test_metrics_v4_routing / test_metrics_embedding 挂
    # semantic_link 活函数覆盖）


def _post_import(api) -> None:
    handler = _post(f"{PREFIX}:import-ossie",
                    {"content": OSSIE_EXAMPLE.read_text(encoding="utf-8"), "source_id": "biz_sales"})
    handler._serve("POST")
    assert handler.response.status == 200


# ==========================================================================
# query 端点
# ==========================================================================
def test_query_endpoint_executes_and_logs(api, monkeypatch):
    _post_import(api)
    _confirm_all_candidates()
    pub = _post(f"{PREFIX}/releases:publish",
                {"revision_ids": _imported_revision_ids()})
    pub._serve("POST")
    assert pub.response.status == 200

    release_id = publish_ontology_release()
    body = {"metrics": [GMV], "group_by": ["orders.region"],
            "release_id": release_id, "source_id": "biz_sales",
            "time": {"dimension": "orders.paid_at", "start": "2026-08-01",
                     "end_exclusive": "2026-09-01"}}
    handler = _post(f"{PREFIX}:query", body)
    handler._serve("POST")
    assert handler.response.status == 200
    payload = handler.response.payload
    assert payload["path"] == "compiler"
    assert payload["authoritative"] is True
    assert payload["release_id"] == release_id
    by_region = {row["region"]: row for row in payload["rows"]}
    assert float(by_region["east"]["commerce_gmv"]) == 400.0
    assert float(by_region["north"]["commerce_gmv"]) == 0.0
    # 追溯可查
    logs = _get(f"{PREFIX}/query-log?limit=10")
    logs._serve("GET")
    assert logs.response.status == 200
    assert any(q["path"] == "compiler" for q in logs.response.payload["items"])


def test_query_invalid_spec_error_envelope(api):
    """规格不合法是 422：信封里带稳定错误码和本次请求的编号，说明文字不是判断依据。"""
    with memory_store():
        status, payload = call("POST", f"/v1/workspaces/{WORKSPACE}/glossary/terms",
                               {"name": "成交额", "definition": "已支付订单金额"},
                               {"Idempotency-Key": "invalid-spec-term"})
    assert status == 201, payload
    release_id = publish_ontology_release()
    status, payload = call("POST", f"{PREFIX}:query", {"metrics": [], "release_id": release_id},
                           {"Idempotency-Key": "invalid-spec"})
    assert status == 422
    assert set(payload) == {"request_id", "trace_id", "error"}
    assert payload["request_id"].startswith("req_") and payload["trace_id"]
    assert set(payload["error"]) == {"code", "message", "retryable"}
    assert payload["error"]["code"] == "QUERY_PLAN_INVALID" and payload["error"]["retryable"] is False


# ==========================================================================
# 反馈闭环
# ==========================================================================
def test_feedback_endpoint_creates_verified_sql(api, monkeypatch):
    _post_import(api)
    _confirm_all_candidates()
    pub = _post(f"{PREFIX}/releases:publish",
                {"revision_ids": _imported_revision_ids()})
    pub._serve("POST")
    release_id = publish_ontology_release()

    # ask 链已退场：直构 spec 走 /query 造执行记录（verified 只固化执行过的查询）
    exec_h = _post(f"{PREFIX}:query", {**json.loads(_spec_json(GMV))["spec"],
                                       "release_id": release_id, "source_id": "biz_sales"})
    exec_h._serve("POST")
    query_id = exec_h.response.payload["query_id"]

    fb = _post(f"{PREFIX}/query-log/{query_id}:feedback",
               {"feedback": "verified", "confirmed_by": "t"})
    fb._serve("POST")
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
    handler = _post(f"{PREFIX}", _manual_body(**kwargs))
    handler._serve("POST")
    assert handler.response.status == 201, handler.response.payload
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

    listing = _get(f"{PREFIX}")
    listing._serve("GET")
    item = next(m for m in listing.response.payload["items"]
                if m["metric_key"] == MANUAL_KEY)
    assert item["revision_count"] == 1
    assert item["has_published"] is False
    assert item["updated_at"]
    assert item["owner"] == "alice"

    # keyword 服务端过滤
    hit = _get(f"{PREFIX}?keyword=manual")
    hit._serve("GET")
    assert [m["metric_key"] for m in hit.response.payload["items"]] == [MANUAL_KEY]
    miss = _get(f"{PREFIX}?keyword=no-such-metric")
    miss._serve("GET")
    assert miss.response.payload["items"] == []

    detail = _get(f"{PREFIX}/{MANUAL_KEY}")
    detail._serve("GET")
    assert detail.response.status == 200
    assert detail.response.payload["metric"]["description"] == "手建指标"
    assert len(detail.response.payload["revisions"]) == 1


def test_create_metric_rejects_duplicate_key(api):
    _create_manual(api)
    handler = _post(f"{PREFIX}", _manual_body())
    handler._serve("POST")
    assert (handler.response.status, handler.response.payload["error"]) == (422, "DEFINITION_INVALID")
    assert "已存在" in handler.response.payload["detail"]


def test_update_metric_identity(api):
    _create_manual(api)
    handler = FakeHandler(f"{PREFIX}/{MANUAL_KEY}", {"name": "改名后的 GMV", "owner": "bob"})
    handler._serve("PATCH")
    assert handler.response.status == 200
    metric = handler.response.payload["metric"]
    assert metric["name"] == "改名后的 GMV"
    assert metric["owner"] == "bob"

    detail = _get(f"{PREFIX}/{MANUAL_KEY}")
    detail._serve("GET")
    assert detail.response.payload["metric"]["name"] == "改名后的 GMV"

    empty = FakeHandler(f"{PREFIX}/{MANUAL_KEY}", {"name": "  "})
    empty._serve("PATCH")
    assert (empty.response.status, empty.response.payload["error"]) == (422, "DEFINITION_INVALID")


def test_create_revision_carries_binding(api):
    _create_manual(api)
    handler = _post(f"{PREFIX}/{MANUAL_KEY}/revisions", {
        "source_id": "biz_sales",
        "metric_type": "atomic",
        "expression": "SUM(orders.amount_cny) * 2",
        "unit": "CNY",
        "time_dimension": "orders.paid_at",
        "allowed_dimensions": ["orders.region"],
        "time_grains": ["day"],
    })
    handler._serve("POST")
    assert handler.response.status == 201, handler.response.payload
    revision = handler.response.payload["revision"]
    assert revision["revision_no"] == 2
    assert revision["status"] == "candidate"
    # 未显式带绑定 → 复制上一修订（新修订发布后仍能取数）
    assert revision["binding"]["source_table"] == "orders"
    assert revision["binding"]["verify_status"] == "verified"

    detail = _get(f"{PREFIX}/{MANUAL_KEY}")
    detail._serve("GET")
    assert len(detail.response.payload["revisions"]) == 2
    # 身份未被修订流程改动
    assert detail.response.payload["metric"]["name"] == "手工 GMV"


def test_create_revision_ratio_requires_two_deps(api):
    _create_manual(api)
    handler = _post(f"{PREFIX}/{MANUAL_KEY}/revisions", {
        "source_id": "biz_sales",
        "metric_type": "ratio",
        "dependencies": ["commerce.gmv"],
    })
    handler._serve("POST")
    assert handler.response.status == 422
    assert "恰好声明 2 个" in handler.response.payload["detail"]


def test_delete_unpublished_cascades(api):
    _post_import(api)  # Ossie 导入产生候选映射，验证级联清理
    handler = FakeHandler(f"{PREFIX}/{GMV}")
    handler._serve("DELETE")
    assert handler.response.status == 200
    outcome = handler.response.payload
    assert outcome["deleted"] is True
    assert outcome["revisions"] >= 1
    assert outcome["mappings"] >= 1
    assert outcome["projection"]["status"] == "not_required"

    listing = _get(f"{PREFIX}")
    listing._serve("GET")
    assert GMV not in {m["metric_key"] for m in listing.response.payload["items"]}
    # 同批导入的其他指标不受影响
    assert AOV in {m["metric_key"] for m in listing.response.payload["items"]}

    gone = _get(f"{PREFIX}/{GMV}")
    gone._serve("GET")
    assert gone.response.status == 404


def test_delete_published_requires_force(api):
    created = _create_manual(api)
    revision_id = created["revision"]["revision_id"]
    pub = _post(f"{PREFIX}/releases:publish", {"revision_ids": [revision_id]})
    pub._serve("POST")
    assert pub.response.status == 200

    blocked = FakeHandler(f"{PREFIX}/{MANUAL_KEY}")
    blocked._serve("DELETE")
    assert blocked.response.status == 422
    assert "force" in blocked.response.payload["detail"]

    still_there = _get(f"{PREFIX}")
    still_there._serve("GET")
    assert MANUAL_KEY in {m["metric_key"] for m in still_there.response.payload["items"]}

    forced = FakeHandler(f"{PREFIX}/{MANUAL_KEY}")
    forced._serve("DELETE", force="true")
    assert forced.response.status == 200
    assert forced.response.payload["deleted"] is True
    # 无 Neo4j 环境时重投影降级 failed，但删除本身成功（真相源=元数据库）
    assert forced.response.payload["projection"]["status"] in ("ok", "failed")

    gone = _get(f"{PREFIX}/{MANUAL_KEY}")
    gone._serve("GET")
    assert gone.response.status == 404


# ==========================================================================
# 没有登记的地址
# ==========================================================================
def test_unknown_route_404(api):
    """没有登记的地址是 404 NOT_FOUND（和「资源不存在」的 METRIC_NOT_FOUND 不是一回事）。"""
    handler = _get(f"{PREFIX}/no-such-collection/x")
    handler._serve("GET")
    assert (handler.response.status, handler.response.payload["error"]) == (404, "NOT_FOUND")
