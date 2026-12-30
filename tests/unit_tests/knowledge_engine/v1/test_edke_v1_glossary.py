# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""/v1 的业务术语接口。术语表走测试进程自己的临时元库。

消歧的业务口径（同名、别名冲突、模糊命中、模型不可用时各返回什么）由就地迁移的老用例覆盖
（``tests/unit_tests/dataagent/test_glossary_disambiguation.py``、``test_glossary_sync.py``）。
这里只锁定 ``/v1`` 自己的契约：envelope、游标分页、幂等、请求体声明、稳定错误码和状态码，
以及技能脚本 ``glossary resolve`` 读取的字段。图和向量两个投影换成可记录的替身。
"""

from __future__ import annotations

import re
from pathlib import Path
from urllib.parse import quote

import dwcli.main as dwcli
import pytest

from dataswarm.knowledge.engine.common import workspace_context
from dataswarm.knowledge.engine.glossary import sync
from dataswarm.knowledge.engine.knowledge import conflict_judge
from dataswarm.knowledge.service.v1 import registry, retired, router
from dataswarm.knowledge.service.v1.domains import glossary
from dataswarm.knowledge.service.v1.request import Principal
from tests.unit_tests.dataagent.fixtures.knowledge_fixture import WORKSPACE, prepare_metadata_db, seed_terms
from tests.unit_tests.knowledge_engine.v1.edke_helpers import call, call_on, data_of

TEMPLATE = "/v1/workspaces/{workspace_id}/glossary"
ROOT = TEMPLATE.replace("{workspace_id}", WORKSPACE)
TERMS = f"{ROOT}/terms"
LEGACY_PREFIX = "/api/dataagent/glossary"
#: 基线上旧接口的完整清单，每个旧地址写成 ``"METHOD /路径"``
INVENTORY = Path(__file__).with_name("legacy_routes.txt")
CODE = re.compile(r"^[A-Z][A-Z0-9_]*$")
#: 旧的对账接口没有调用方，在 retired.py 里登记退役
RETIRED_ROUTE = "POST /api/dataagent/glossary/reconcile"
#: 只能读术语的调用方；能写术语但读不到、也不能重建投影的调用方
READER = Principal("reader", capabilities=frozenset({glossary.CAP_READ}))
WRITER = Principal("writer", capabilities=frozenset({glossary.CAP_WRITE}))
SKIPPED = {"status": "skipped", "reason": "embedding_not_configured"}


class _Projections:
    """术语两个投影（图、向量）的替身：记下调用，不碰图服务和向量索引。"""

    def __init__(self) -> None:
        self.published: list[tuple[str, bool]] = []
        self.reconciles = 0
        self.reindexes = 0

    def publish(self, term: dict, deleted: bool = False) -> dict:
        """发布一个术语；``deleted`` 为真表示撤销（图里写墓碑、删向量）。"""
        self.published.append((term["term_id"], deleted))
        return {"graph": {"status": "ok", "nodes": 1}, "vector": dict(SKIPPED)}

    def _summary(self) -> dict:
        return {"workspace": WORKSPACE, "terms": 1, "graph": {"status": "ok", "nodes": 1}, "vector": dict(SKIPPED)}

    def reconcile(self) -> dict:
        """当前工作空间的全量对账。"""
        self.reconciles += 1
        return self._summary()

    def reindex(self) -> dict:
        """清空后全量重建。"""
        self.reindexes += 1
        return {**self._summary(), "rebuilt": True}


@pytest.fixture()
def glossary_env(monkeypatch, tmp_path) -> _Projections:
    """临时元库 + 工作空间桩；两个投影换成可记录的替身。"""
    prepare_metadata_db(monkeypatch, tmp_path)
    context = workspace_context.current_workspace()
    monkeypatch.setattr(workspace_context, "resolve", lambda workspace_id=None: context)
    monkeypatch.setattr(workspace_context, "set_current", lambda workspace_id=None: None)
    monkeypatch.setattr(workspace_context, "reset", lambda token: None)
    # 没有向量索引：检索和详情里的向量通道一律按「索引是空的」处理
    monkeypatch.setattr(sync, "_faiss_store", lambda workspace_id, dims=None: None)
    projections = _Projections()
    monkeypatch.setattr(sync, "publish_term", projections.publish)
    monkeypatch.setattr(sync, "reconcile", projections.reconcile)
    monkeypatch.setattr(sync, "reindex", projections.reindex)
    return projections


def _operations() -> list:
    """术语域登记的全部接口：基线清单里术语那一段的旧地址由它们接手。"""
    registry.load()
    return [
        item for item in registry.ROUTER.operations()
        if any(route.partition(" ")[2].startswith(LEGACY_PREFIX) for route in item.legacy)
    ]


def _legacy_inventory() -> set[str]:
    lines = INVENTORY.read_text(encoding="utf-8").splitlines()
    return {line.strip() for line in lines if line.strip() and not line.startswith("#")}


def _create(body: dict, key: str) -> tuple[int, dict]:
    """带幂等键经 /v1 新建一个术语。"""
    return call("POST", TERMS, body, {"Idempotency-Key": key})


def _term_ids(query: str = "") -> list[str]:
    """列表（可以带筛选条件）里术语的编号。"""
    status, payload = call("GET", f"{TERMS}{query}")
    assert status == 200, payload
    return [row["term_id"] for row in data_of(payload)["items"]]


def _issues(payload: dict) -> list[tuple[str, str]]:
    """校验失败的字段位置和原因（说明文字不在断言里）。"""
    return [(field["name"], field["reason"]) for field in payload["error"]["details"]["fields"]]


def _models_decide(monkeypatch, relation: str) -> None:
    """自动消歧走通：前置探测通过，语义比对不可用，由对话模型把候选判成 ``relation``。"""
    from dataswarm.knowledge.engine.metrics import embedding, llm

    monkeypatch.setattr(embedding, "emb_available", lambda: True)
    monkeypatch.setattr(llm, "load_llm_config", lambda *args, **kwargs: {
        "model_name": "unit-model", "api_base": "http://unit.test/v1", "api_key": "unit-key",
    })
    monkeypatch.setattr(llm, "LLM_AVAILABLE", True, raising=False)
    monkeypatch.setattr(
        conflict_judge, "semantic_matches",
        lambda *args, **kwargs: (_ for _ in ()).throw(conflict_judge.SemanticUnavailableError("embedding")),
    )
    monkeypatch.setattr(
        conflict_judge, "_call_llm", lambda prompt, relation=relation: f'{{"relation": "{relation}", "confidence": 0.95}}',
    )


# ---------------------------------------------------------------------------
# 登记表
# ---------------------------------------------------------------------------


def test_every_glossary_operation_is_registered_with_its_legacy_route():
    operations = _operations()
    assert {f"{item.method} {item.path.removeprefix(TEMPLATE)}" for item in operations} == {
        "GET /terms", "POST /terms", "GET /terms/{term_id}", "PATCH /terms/{term_id}", "DELETE /terms/{term_id}",
        "POST /terms:import", "POST :reindex", "GET :resolve",
    }
    # 基线清单里术语的旧接口：除了登记退役的对账接口，其余都被接手，写法与清单逐字一致
    taken = {route for item in operations for route in item.legacy}
    inventory = {route for route in _legacy_inventory() if route.partition(" ")[2].startswith(LEGACY_PREFIX)}
    gone = {route for route in retired.RETIRED_LEGACY_ROUTES if route in inventory}
    assert gone == {RETIRED_ROUTE} and len(inventory) == 9 and taken == inventory - gone
    # 术语列表是游标分页的列表
    assert {item.path.removeprefix(TEMPLATE) for item in operations if item.listed} == {"/terms"}
    assert registry.ROUTER.match("GET", TERMS)[0].page_size == (50, 500)
    # 新建是 201；其余写接口（导入、重建投影）成功时是 200
    assert {item.operation_id for item in operations if item.success_status == 201} == {"createGlossaryTerm"}
    assert {item.path.removeprefix(TEMPLATE) for item in operations if item.side_effects} == {
        "/terms", "/terms:import", ":reindex",
    }
    declared = sorted(code for item in operations for code in item.errors)
    assert all(CODE.match(code) for code in declared), declared
    # 调用方据码分支的两类失败写在新建接口的错误声明里，状态和「能否重试」是固定的
    create = registry.ROUTER.match("POST", TERMS)[0]
    assert {"VALIDATION_FAILED", "DISAMBIGUATION_CONFLICT", "SEMANTIC_UNAVAILABLE"} <= set(create.errors)
    assert (glossary.DISAMBIGUATION_CONFLICT.status, glossary.DISAMBIGUATION_CONFLICT.retryable) == (409, False)
    assert (glossary.SEMANTIC_UNAVAILABLE.status, glossary.SEMANTIC_UNAVAILABLE.retryable) == (503, True)
    assert registry.ROUTER.match("POST", f"{ROOT}:reindex")[0].capability == glossary.CAP_ADMIN


def test_dwcli_resolve_matches_the_registration():
    """命令行写死的地址和查询参数和登记逐字一致。"""
    route = dwcli.ROUTES["glossary"]["resolve"]
    operation = registry.ROUTER.match(route["method"], route["path"])[0]
    assert route["path"] == "/v1/workspaces/{workspace_id}/glossary:resolve"
    assert set(route["query"]) == set(operation.query) == {"release_id", "q", "limit"}
    assert operation.query["limit"].type == "integer" and operation.query["q"].required and not operation.listed
    # 消费接口：可活读（F_44），命令行侧负责把会话注入的版本写进查询参数
    assert route["resolve_release"] is True and operation.release == "optional"


# ---------------------------------------------------------------------------
# 术语的增删改查
# ---------------------------------------------------------------------------


def test_terms_are_created_read_updated_and_retired(glossary_env):
    body = {
        "name": "订单状态", "definition": "订单当前所处的阶段", "synonyms": ["订单情况"], "owner": "张三", "tags": "交易",
    }

    status, payload = _create(body, "create-1")
    assert status == 201
    created = data_of(payload)
    # 写接口沿用旧实现的复合返回：术语、两个投影的同步结果、消歧结论
    assert set(created) == {"workspace_id", "term", "sync", "disambiguation"}
    assert created["workspace_id"] == WORKSPACE
    term = created["term"]
    assert set(term) == {
        "term_id", "name", "definition", "synonyms", "synonyms_list", "scope", "scope_json", "status", "owner",
        "source", "tags", "fingerprint", "physical_associations_invalid", "created_at", "updated_at",
    }
    assert term["term_id"].startswith("term_") and term["status"] == "active" and term["source"] == "manual"
    assert term["name"] == "订单状态" and term["definition"] == "订单当前所处的阶段"
    assert term["synonyms_list"] == ["订单情况"] and term["synonyms"] == '["订单情况"]'
    assert term["owner"] == "张三" and term["tags"] == "交易" and term["scope"] == {}
    assert term["physical_associations_invalid"] is False and term["fingerprint"]
    assert created["disambiguation"] == {"mode": "manual", "decision": "created", "warnings": []}
    assert created["sync"] == {"graph": {"status": "ok", "nodes": 1}, "vector": dict(SKIPPED)}
    assert glossary_env.published == [(term["term_id"], False)]

    # 单个资源不加包装：data 是术语行，外加它在向量投影里的条数
    path = f"{TERMS}/{term['term_id']}"
    status, payload = call("GET", path)
    assert status == 200 and data_of(payload) == {**term, "workspace_id": WORKSPACE, "vector_count": 0}

    status, payload = call("PATCH", path, {"definition": "订单所处的阶段", "tags": "订单"})
    assert status == 200
    patched = data_of(payload)
    assert set(patched) == {"workspace_id", "term", "sync"}
    # 只改请求体里带的字段
    assert patched["term"]["definition"] == "订单所处的阶段" and patched["term"]["tags"] == "订单"
    assert patched["term"]["name"] == "订单状态" and patched["term"]["owner"] == "张三"
    assert patched["term"]["synonyms_list"] == ["订单情况"]
    assert patched["term"]["term_id"] == term["term_id"] and patched["term"]["fingerprint"] != term["fingerprint"]
    assert patched["sync"] == created["sync"]
    assert glossary_env.published[-1] == (term["term_id"], False)

    # 别名撞上别的术语：业务层拒绝，说明是业务层的原话，术语不变
    other = data_of(_create({"name": "订单金额", "definition": "订单的总金额"}, "create-2")[1])["term"]
    status, payload = call("PATCH", f"{TERMS}/{other['term_id']}", {"synonyms": "订单情况"})
    assert status == 422 and payload["error"]["code"] == "VALIDATION_FAILED"
    assert payload["error"]["message"] == "别名冲突: 「订单情况」已是术语「订单状态」的别名"
    status, payload = call("GET", f"{TERMS}/{other['term_id']}")
    assert data_of(payload)["synonyms_list"] == [] and data_of(payload)["definition"] == "订单的总金额"

    status, payload = call("DELETE", path)
    assert status == 200
    retired_term = data_of(payload)
    assert set(retired_term) == {"workspace_id", "term", "sync"}
    assert retired_term["term"]["status"] == "deprecated" and retired_term["term"]["term_id"] == term["term_id"]
    # 软删除：撤销的是这个术语在投影里的内容，记录还在
    assert glossary_env.published[-1] == (term["term_id"], True)
    assert _term_ids() == [other["term_id"]]
    assert _term_ids("?status=deprecated") == [term["term_id"]]
    status, payload = call("GET", path)
    assert status == 200 and data_of(payload)["status"] == "deprecated"
    assert data_of(payload)["definition"] == "订单所处的阶段"

    for method in ("GET", "PATCH", "DELETE"):
        status, payload = call(method, f"{TERMS}/term_missing", {"name": "x"} if method == "PATCH" else None)
        assert status == 404 and payload["error"]["code"] == "NOT_FOUND", method


def test_listing_filters_and_pages_with_a_cursor(glossary_env):
    seeded = seed_terms([
        {"term_id": "term_status", "name": "订单状态", "definition": "订单当前所处的阶段", "synonyms": ["订单情况"]},
        {"term_id": "term_amount", "name": "订单金额", "definition": "订单的总金额"},
        {"term_id": "term_customer", "name": "客户", "definition": "下单的主体", "synonyms": "买家, 用户"},
    ])
    ids = {row["term_id"] for row in seeded}

    status, payload = call("GET", TERMS)
    page = data_of(payload)
    assert status == 200 and set(page) == {"workspace_id", "items", "next_page_token", "total"}
    assert page["workspace_id"] == WORKSPACE and page["total"] == 3 and page["next_page_token"] == ""
    # 关键词匹配名称、别名、定义；状态筛选
    assert _term_ids("?keyword=订单") and set(_term_ids("?keyword=订单")) == {"term_status", "term_amount"}
    assert _term_ids("?keyword=买家") == ["term_customer"] and _term_ids("?keyword=主体") == ["term_customer"]
    assert set(_term_ids("?status=active")) == ids and _term_ids("?status=inactive") == []
    assert _term_ids("?status=deprecated") == [] and set(_term_ids("?include_deprecated=true")) == ids

    status, payload = call("GET", f"{TERMS}?page_size=2")
    page = data_of(payload)
    assert len(page["items"]) == 2 and page["total"] == 3 and page["next_page_token"]
    status, payload = call("GET", f"{TERMS}?page_size=2&page_token={page['next_page_token']}")
    last = data_of(payload)
    assert len(last["items"]) == 1 and last["next_page_token"] == "" and last["total"] == 3
    assert {row["term_id"] for row in page["items"] + last["items"]} == ids
    # 带着上一页的游标却换了筛选条件：前后两页口径对不上
    status, payload = call("GET", f"{TERMS}?page_size=2&keyword=客户&page_token={page['next_page_token']}")
    assert status == 400 and payload["error"]["code"] == "INVALID_PAGE_TOKEN"

    # 旧的页码参数和查询串里的工作空间不再接受；状态、布尔开关的取值有枚举
    status, payload = call("GET", f"{TERMS}?page=1&page_size=10&workspace_id=other")
    assert status == 422 and _issues(payload) == [
        ("page", "unknown_parameter"), ("workspace_id", "unknown_parameter"),
    ]
    status, payload = call("GET", f"{TERMS}?status=enabled&include_deprecated=maybe")
    assert status == 422 and _issues(payload) == [("status", "enum"), ("include_deprecated", "type")]
    # 布尔开关按 1/0 解析
    assert set(_term_ids("?include_deprecated=1")) == ids


def _publish_release(monkeypatch, tmp_path, key: str = "publish") -> str:
    """发布当前 Working Copy 为 Release，返回 release_id（对象存储指向临时目录）。"""
    monkeypatch.setenv("JIUWENSWARM_RELEASE_OBJECT_DIR", str(tmp_path / "release-objects"))
    published = data_of(call("POST", f"/v1/workspaces/{WORKSPACE}/releases:publish", body={},
                             headers={"Idempotency-Key": key})[1])
    return str(published["release_id"])


def test_resolve_returns_what_the_skill_script_reads(glossary_env, monkeypatch, tmp_path):
    status_term, amount_term = seed_terms([
        {"term_id": "term_status", "name": "订单状态", "definition": "订单当前所处的阶段", "synonyms": ["订单情况"]},
        {"term_id": "term_amount", "name": "订单金额", "definition": "订单的总金额"},
    ])
    release_id = _publish_release(monkeypatch, tmp_path)

    status, payload = call("GET", f"{ROOT}:resolve?release_id={release_id}&q={quote('订单情况是什么')}&limit=5")
    assert status == 200, payload
    data = data_of(payload)
    assert set(data) == {"workspace_id", "query", "degraded", "query_vectors", "matches", "warnings"}
    assert data["workspace_id"] == WORKSPACE and data["query"] == "订单情况是什么"
    # 固定版本模式：向量通道按版本隔离原则降级（degraded 恒真），别名精确与模糊匹配照常
    assert data["degraded"] is True and data["query_vectors"] == []
    assert data["warnings"] == ["release 固定版本暂无版本内向量索引，向量通道已降级"]
    assert [match["term"]["term_id"] for match in data["matches"]] == [status_term["term_id"], amount_term["term_id"]]
    hit, near = data["matches"]
    # 技能脚本读的是每个命中的 term、score、match_type
    assert set(hit) == {
        "term", "qualified_name", "source", "score", "match_type", "matched_text", "matched_token", "emb_via", "scores",
    }
    assert hit["term"]["term_id"] == status_term["term_id"] and hit["term"]["name"] == "订单状态"
    assert hit["term"]["definition"] == "订单当前所处的阶段" and hit["term"]["synonyms_list"] == ["订单情况"]
    assert hit["term"]["status"] == "active" and hit["term"]["scope"] == {}
    assert hit["score"] == 1.0 and hit["match_type"] == "alias"
    assert hit["matched_text"] == hit["matched_token"] == "订单情况" and hit["emb_via"] == ""
    assert hit["qualified_name"] == "订单状态" and hit["source"] == {"source_ids": [], "table_ids": [], "column_ids": []}
    assert hit["scores"] == {"alias": 1.0, "vector": 0.0, "like": 0.9}
    assert near["match_type"] == "like" and near["score"] == 0.9 and near["matched_text"] == "name"
    assert set(near["scores"]) == {"alias", "vector", "like"}

    # limit 是融合排序后保留的条数
    status, payload = call("GET", f"{ROOT}:resolve?release_id={release_id}&q={quote('订单情况是什么')}&limit=1")
    assert [match["term"]["term_id"] for match in data_of(payload)["matches"]] == [status_term["term_id"]]

    status, payload = call("GET", f"{ROOT}:resolve?release_id={release_id}")
    assert status == 422 and _issues(payload) == [("q", "missing")]
    # 不显式带版本：不再拒绝，按 Working Copy 实时活读（F_44；企业实例由引擎在 pins 处拒绝）
    status, payload = call("GET", f"{ROOT}:resolve?q={quote('订单情况是什么')}")
    assert status == 200, payload
    live_data = data_of(payload)
    assert live_data["query"] == "订单情况是什么"
    assert live_data["matches"] and live_data["matches"][0]["match_type"] == "alias"
    assert live_data["matches"][0]["term"]["term_id"] == status_term["term_id"]
    status, payload = call("GET", f"{ROOT}:resolve?release_id=rel_none&q=x")
    assert status == 404 and payload["error"]["code"] == "RELEASE_NOT_FOUND"
    status, payload = call("GET", f"{ROOT}:resolve?release_id={release_id}&q=%20%20")
    assert status == 422 and payload["error"]["code"] == "VALIDATION_FAILED"
    assert payload["error"]["message"] == "query 不能为空"
    status, payload = call("GET", f"{ROOT}:resolve?release_id={release_id}&q=x&limit=0&scope=all")
    assert status == 422 and _issues(payload) == [("limit", "range"), ("scope", "unknown_parameter")]


def test_resolve_pins_the_published_state(glossary_env, monkeypatch, tmp_path):
    """发布后再编辑 Working Copy，消费检索仍读固定版本；数据源停用实时生效。"""
    seed_terms([
        {"term_id": "term_status", "name": "订单状态", "definition": "订单当前所处的阶段", "synonyms": ["订单情况"]},
    ])
    release_id = _publish_release(monkeypatch, tmp_path)
    # 发布后 Working Copy 新增的术语不进这个版本
    seed_terms([
        {"term_id": "term_late", "name": "订单金额", "definition": "订单的总金额"},
    ])
    data = data_of(call("GET", f"{ROOT}:resolve?release_id={release_id}&q={quote('订单金额')}")[1])
    assert data["matches"] == [] or all(
        match["term"]["term_id"] != "term_late" for match in data["matches"])
    data = data_of(call("GET", f"{ROOT}:resolve?release_id={release_id}&q={quote('订单情况')}")[1])
    assert [match["term"]["term_id"] for match in data["matches"]] == ["term_status"]


# ---------------------------------------------------------------------------
# 幂等和请求体声明
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("path", "body"), [
    ("terms", {"name": "订单状态", "definition": "订单当前所处的阶段"}),
    ("terms:import", {"items": [{"term": "订单状态", "definition": "订单当前所处的阶段"}]}),
    (":reindex", {}),
])
def test_side_effecting_posts_need_an_idempotency_key(glossary_env, path, body):
    status, payload = call("POST", f"{ROOT}/{path}".replace("/glossary/:", "/glossary:"), body)
    assert status == 400 and payload["error"]["code"] == "IDEMPOTENCY_KEY_REQUIRED"
    # 没有幂等键就没有执行
    assert glossary_env.published == [] and glossary_env.reconciles == 0 and glossary_env.reindexes == 0
    assert _term_ids() == []


def test_create_replays_the_first_result_under_the_same_key(glossary_env):
    body = {"name": "订单状态", "definition": "订单当前所处的阶段"}

    status, payload = _create(body, "create-1")
    assert status == 201 and data_of(payload)["term"]["status"] == "active"
    first = data_of(payload)
    status, payload = _create(body, "create-1")
    assert status == 201 and data_of(payload) == first
    status, payload = _create({"name": "订单金额", "definition": "订单的总金额"}, "create-1")
    assert status == 409 and payload["error"]["code"] == "IDEMPOTENCY_CONFLICT"
    assert _term_ids() == [first["term"]["term_id"]]
    assert glossary_env.published == [(first["term"]["term_id"], False)]


def test_create_rejects_fields_and_values_it_does_not_declare(glossary_env):
    def submit(body: dict, key: str) -> tuple[int, dict]:
        return _create(body, key)

    status, payload = submit({"name": "订单状态", "definition": "y", "term_id": "term_fixed"}, "declared-1")
    assert status == 422 and _issues(payload) == [("body.term_id", "unknown_field")]
    status, payload = submit({"name": "订单状态", "definition": "y", "disambiguation_mode": "AUTO"}, "declared-2")
    assert status == 422 and _issues(payload) == [("body.disambiguation_mode", "enum")]
    status, payload = submit({"definition": "y"}, "declared-3")
    assert status == 422 and _issues(payload) == [("body.name", "missing")]
    status, payload = submit({"name": "订单状态", "definition": "y", "scope": "db_a"}, "declared-4")
    assert status == 422 and _issues(payload) == [("body.scope", "type")]
    assert _term_ids() == []

    # 过了字段声明、没过业务层校验：422，说明文字是业务层的原话
    status, payload = submit({"name": "  ", "definition": "y"}, "business-1")
    assert status == 422 and payload["error"]["code"] == "VALIDATION_FAILED"
    assert payload["error"]["message"] == "术语名（name）不能为空"
    status, payload = submit({"name": "订单状态", "definition": "y", "synonyms": "[not json"}, "business-2")
    assert status == 422 and payload["error"]["message"].startswith("synonyms 不是合法 JSON 数组")
    assert _term_ids() == [] and glossary_env.published == []


def test_conflict_and_model_outage_are_reported_with_stable_codes(glossary_env, monkeypatch):
    existing = seed_terms([{"term_id": "term_amount", "name": "订单金额", "definition": "订单总金额"}])[0]

    # 自动消歧判定候选和既有术语冲突：409，不重试，details 里是可以展示给用户的既有术语
    _models_decide(monkeypatch, "conflict")
    status, payload = _create({"name": "订单 金额", "definition": "另一套口径", "disambiguation_mode": "auto"}, "create-1")
    assert status == 409
    error = payload["error"]
    assert error["code"] == "DISAMBIGUATION_CONFLICT" and error["retryable"] is False
    assert error["details"]["mode"] == "auto" and error["details"]["decision"] == "blocked"
    [suggestion] = error["details"]["suggestions"]
    assert suggestion == {
        "term_id": "term_amount", "name": "订单金额", "definition": "订单总金额", "qualified_name": "",
        "tier": "fuzzy", "relation": "conflict", "confidence": 0.95, "reason": "LLM 判定 conflict（实例证据：uncertain）",
    }
    assert _term_ids() == [existing["term_id"]] and glossary_env.published == []

    # 自动消歧需要的模型不可用：503，可重试，术语没有入库
    monkeypatch.setattr(glossary, "_semantic_preflight", lambda: "llm")
    status, payload = _create({"name": "退款金额", "definition": "退回的金额", "disambiguation_mode": "auto"}, "create-2")
    assert status == 503
    error = payload["error"]
    assert error["code"] == "SEMANTIC_UNAVAILABLE" and error["retryable"] is True
    assert error["details"] == {"reason": "llm"}
    assert _term_ids() == [existing["term_id"]]
    # 可以原样重试：改用人工消歧
    status, payload = _create({"name": "退款金额", "definition": "退回的金额"}, "create-3")
    assert status == 201 and data_of(payload)["disambiguation"]["mode"] == "manual"


# ---------------------------------------------------------------------------
# 批量导入和重建投影
# ---------------------------------------------------------------------------


def test_import_is_idempotent_by_name_and_reconciles_the_projections(glossary_env):
    existing = seed_terms([{"term_id": "term_status", "name": "订单状态", "definition": "旧定义"}])[0]
    items = [
        {"term": "订单状态", "definition": "订单当前所处的阶段", "synonyms": "订单情况"},
        {"name": "订单金额", "defenition": "订单的总金额", "owner": "张三", "tags": "交易"},
        {"term": "客户"},
        {"term": "退款金额", "definition": "退回的金额", "synonyms": "订单情况"},
    ]
    path = f"{ROOT}/terms:import"

    status, payload = call("POST", path, {"items": items}, {"Idempotency-Key": "import-1"})
    assert status == 200
    data = data_of(payload)
    assert set(data) == {"workspace_id", "imported", "updated", "failed", "sync"}
    # 按名称命中已有术语就更新它；单条失败不阻断整批
    assert (data["imported"], data["updated"]) == (1, 1)
    assert data["failed"] == [
        {"index": 2, "name": "客户", "reason": "定义（definition）缺失"},
        {"index": 3, "name": "退款金额", "reason": "别名冲突: 「订单情况」已是术语「订单状态」的别名"},
    ]
    assert data["sync"] == {
        "workspace": WORKSPACE, "terms": 1, "graph": {"status": "ok", "nodes": 1}, "vector": dict(SKIPPED),
    }
    # 导入直接写表，做完做一次全量对账；不经单条的发布钩子
    assert glossary_env.reconciles == 1 and glossary_env.published == []
    # 按名称命中的沿用原来的编号；新导入的术语由服务端生成编号
    assert _term_ids()[:1] == ["term_status"] and len(_term_ids()) == 2

    status, payload = call("GET", f"{TERMS}/{existing['term_id']}")
    assert data_of(payload)["definition"] == "订单当前所处的阶段" and data_of(payload)["synonyms_list"] == ["订单情况"]
    status, payload = call("GET", f"{TERMS}?keyword=订单金额")
    [imported] = data_of(payload)["items"]
    assert imported["source"] == "import" and imported["owner"] == "张三" and imported["tags"] == "交易"
    assert imported["definition"] == "订单的总金额"

    # 同一批再导一次：全部按名称命中，不再新建
    status, payload = call("POST", path, {"items": items}, {"Idempotency-Key": "import-2"})
    data = data_of(payload)
    assert (data["imported"], data["updated"], len(data["failed"])) == (0, 2, 2) and glossary_env.reconciles == 2

    # 整批的形状不对就整批不导
    for body, issues in (
        ({}, [("body.items", "missing")]),
        ({"items": []}, [("body.items", "length")]),
        ({"items": ["订单"]}, [("body.items[0]", "type")]),
        ({"items": [{"term": "订单", "definition": "x"}], "workspace_id": "other"}, [("body.workspace_id", "unknown_field")]),
    ):
        status, payload = call("POST", path, body, {"Idempotency-Key": "import-3"})
        assert status == 422 and _issues(payload) == issues, body
    status, payload = call("POST", path, {"items": [{"term": "订单", "definition": "x", "synonyms": 5}]},
                           {"Idempotency-Key": "import-4"})
    assert status == 422 and payload["error"]["code"] == "VALIDATION_FAILED"
    assert payload["error"]["message"] == "synonyms 必须是数组或字符串"
    assert len(_term_ids()) == 2 and glossary_env.reconciles == 2


def test_reindex_rebuilds_the_projections(glossary_env):
    seed_terms([{"name": "订单状态", "definition": "订单当前所处的阶段"}])

    status, payload = call("POST", f"{ROOT}:reindex", {}, {"Idempotency-Key": "reindex-1"})
    assert status == 200
    assert data_of(payload) == {
        "workspace_id": WORKSPACE, "workspace": WORKSPACE, "terms": 1, "rebuilt": True,
        "graph": {"status": "ok", "nodes": 1}, "vector": dict(SKIPPED),
    }
    assert glossary_env.reindexes == 1 and glossary_env.reconciles == 0 and glossary_env.published == []
    status, payload = call("POST", f"{ROOT}:reindex", {"force": True}, {"Idempotency-Key": "reindex-2"})
    assert status == 422 and _issues(payload) == [("body.force", "unknown_field")]


def test_each_operation_checks_its_capability(glossary_env, monkeypatch, tmp_path):
    seeded = seed_terms([{"name": "订单状态", "definition": "订单当前所处的阶段", "synonyms": ["订单情况"]}])
    term_id = seeded[0]["term_id"]
    path = f"{TERMS}/{term_id}"
    release_id = _publish_release(monkeypatch, tmp_path, key="cap-publish")

    for query in ("", "?status=active"):
        status, payload = call_on(router.ROUTER, "GET", f"{TERMS}{query}", principal=READER)
        assert status == 200, payload
    status, payload = call_on(router.ROUTER, "GET", path, principal=READER)
    assert status == 200 and data_of(payload)["term_id"] == term_id
    status, payload = call_on(router.ROUTER, "GET",
                              f"{ROOT}:resolve?release_id={release_id}&q={quote('订单情况')}", principal=READER)
    assert status == 200 and data_of(payload)["matches"][0]["term"]["term_id"] == term_id

    for method, target, body in [
        ("POST", TERMS, {"name": "新术语", "definition": "x"}),
        ("PATCH", path, {"tags": "y"}),
        ("DELETE", path, None),
        ("POST", f"{ROOT}/terms:import", {"items": [{"term": "新术语", "definition": "x"}]}),
        ("POST", f"{ROOT}:reindex", {}),
    ]:
        status, payload = call_on(router.ROUTER, method, target, body, {"Idempotency-Key": "denied"}, principal=READER)
        assert status == 403 and payload["error"]["code"] == "ACCESS_DENIED", (method, target, payload)
        assert payload["error"]["details"] == {"operation": registry.ROUTER.match(method, target)[0].operation_id}
    # 能写术语的调用方不能读，也不能重建投影（那需要单独的管理能力）
    status, payload = call_on(router.ROUTER, "GET", TERMS, principal=WRITER)
    assert status == 403 and payload["error"]["code"] == "ACCESS_DENIED"
    status, payload = call_on(router.ROUTER, "POST", f"{ROOT}:reindex", {}, {"Idempotency-Key": "w"}, principal=WRITER)
    assert status == 403 and payload["error"]["code"] == "ACCESS_DENIED"
    # 被拒绝的请求没有执行
    assert glossary_env.published == [] and glossary_env.reconciles == 0 and glossary_env.reindexes == 0
    assert _term_ids() == [term_id]

    status, payload = call_on(
        router.ROUTER, "POST", TERMS, {"name": "新术语", "definition": "x"}, {"Idempotency-Key": "writer-1"},
        principal=WRITER,
    )
    assert status == 201 and data_of(payload)["term"]["name"] == "新术语"
    assert glossary_env.published == [(data_of(payload)["term"]["term_id"], False)]
