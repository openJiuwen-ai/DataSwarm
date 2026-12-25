# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""T14 新词条入库消歧开关（方案 §3.2.1 v4，已评审 APPROVED 2026-11-17）。

覆盖两类边界：

- ``conflict_judge``：``decide_create`` 优先级表、strict 语义档异常内部消化
  （不向 API 抛、不 early return）、默认路径调用形式不变（P1-E）；
- ``POST /v1/workspaces/{workspace_id}/glossary/terms``（``service/v1/domains/glossary.py``）：mode 校验、
  auto 前置探测（embedding + LLM 配置）、manual 零模型调用、409/503/422 映射、active-only 比对集合、
  审计 payload。

环境沿用 ``fixtures/knowledge_fixture.prepare_metadata_db``（tmp SQLite + 真 DDL +
打桩 workspace）；graph/vector 投影与模型边界全部打桩，单测不联网。
"""
from __future__ import annotations

import json
import uuid

import pytest

from dataswarm.knowledge.engine.glossary import db as glossary_db
from dataswarm.knowledge.engine.glossary import sync as glossary_sync
from dataswarm.knowledge.engine.knowledge import conflict_judge, store
from dataswarm.knowledge.service.v1.domains import glossary as glossary_v1
from tests.unit_tests.dataagent.fixtures.knowledge_fixture import (
    WORKSPACE,
    prepare_metadata_db,
    seed_candidate,
    seed_terms,
)
from tests.unit_tests.knowledge_engine.v1.edke_helpers import call, memory_store

#: 新建术语的 /v1 接口（工作空间编号来自夹具）
TERMS = f"/v1/workspaces/{WORKSPACE}/glossary/terms"

Decision = conflict_judge.Decision


# ==========================================================================
# 测试基础设施
# ==========================================================================


@pytest.fixture()
def api_env(monkeypatch, tmp_path):
    """tmp 元库 + 打桩 workspace；术语双投影打桩（不碰图/向量）。"""
    from dataswarm.knowledge.engine.common import workspace_context

    prepare_metadata_db(monkeypatch, tmp_path)
    # 路由按路径里的工作空间编号进入工作空间：解析和进入都换成夹具里的同一个上下文
    context = workspace_context.current_workspace()
    monkeypatch.setattr(workspace_context, "resolve", lambda workspace_id=None: context)
    monkeypatch.setattr(workspace_context, "set_current", lambda workspace_id=None: None)
    monkeypatch.setattr(workspace_context, "reset", lambda token: None)
    monkeypatch.setattr(
        glossary_sync,
        "publish_term",
        lambda term, deleted=False: {"graph": {"status": "skipped"}, "vector": {"status": "skipped"}},
    )
    with memory_store():  # 幂等记录放内存，不写数据目录
        yield tmp_path


def _post(body: dict) -> tuple[int, dict]:
    """经 /v1 新建术语，返回状态码和响应（成功时 data 里是 term、sync、disambiguation）。"""
    return call("POST", TERMS, body, {"Idempotency-Key": uuid.uuid4().hex})


def _data(payload: dict) -> dict:
    """成功响应的 data；是错误响应时在这里直接报出来。"""
    assert "error" not in payload, payload
    return payload["data"]


def _model_available(monkeypatch, *, emb_available: bool = True, missing: str = ""):
    """auto 前置探测通过：embedding 可用 + LLM 配置齐备（可指定缺少的键）。"""
    from dataswarm.knowledge.engine.metrics import embedding, llm

    monkeypatch.setattr(embedding, "emb_available", lambda: emb_available)
    config = {"model_name": "unit-model", "api_base": "http://unit.test/v1", "api_key": "unit-key"}
    if missing:
        config[missing] = ""
    monkeypatch.setattr(llm, "load_llm_config", lambda *args, **kwargs: dict(config))
    monkeypatch.setattr(llm, "LLM_AVAILABLE", True, raising=False)


def _verdict(relation: str, confidence: float = 0.9, *, action: str | None = None,
             degraded: bool = False, tier: str = "semantic") -> conflict_judge.RelationVerdict:
    return conflict_judge.RelationVerdict(
        other_id="" if degraded else "term_other",
        tier=tier,
        relation=relation,
        confidence=confidence,
        action=action or conflict_judge.relation_action(relation, confidence),
        reason="unit-test",
        degraded=degraded,
    )


def _degraded_semantic() -> conflict_judge.RelationVerdict:
    return _verdict("independent", 0.0, action="alert", degraded=True)


# ==========================================================================
# decide_create：优先级表（方案 §3.2.1 七行 + 优先级）
# ==========================================================================


@pytest.mark.parametrize(
    ("verdicts", "mode", "expected"),
    [
        ([_verdict("conflict")], "auto", Decision.BLOCKED),                                  # 行 1
        ([_verdict("exact_match", 0.95)], "auto", Decision.BLOCKED),                         # 行 1
        ([_verdict("independent", 0.5, action="alert", tier="exact")], "auto", Decision.BLOCKED),  # 行 3 split：名字撞档
        ([_verdict("independent", 0.5, action="allow")], "auto", Decision.CREATED),          # 行 7：语义档判不同=结论
        ([_verdict("close_match", 0.85)], "auto", Decision.BLOCKED),                         # 行 4
        ([_verdict("close_match", 0.6)], "auto", Decision.CREATED),                          # 行 5
        ([_verdict("broad", 0.9)], "auto", Decision.CREATED),                                # 行 6
        ([_verdict("narrow", 0.9)], "auto", Decision.CREATED),                               # 行 6
        ([], "auto", Decision.CREATED),                                                      # 行 7 无命中
        ([_verdict("independent", 0.95)], "auto", Decision.CREATED),                         # 行 7 allow
        ([_verdict("conflict"), _degraded_semantic()], "auto", Decision.BLOCKED),            # 冲突优先于降级
        ([_degraded_semantic()], "auto", Decision.SEMANTIC_UNAVAILABLE),                     # 仅降级
        ([_verdict("conflict")], "manual", Decision.CREATED),                                # manual 仅 warning
        ([_degraded_semantic()], "manual", Decision.CREATED),
    ],
    ids=[
        "conflict", "exact", "split-name-collision", "independent-semantic-low-conf",
        "close-high", "close-low", "broad", "narrow",
        "no-hit", "independent-allow", "degraded-with-conflict", "degraded-only",
        "manual-conflict", "manual-degraded",
    ],
)
def test_decide_create_priority_table(verdicts, mode, expected):
    assert conflict_judge.decide_create(verdicts, mode) is expected


def test_degraded_flag_defaults_false_for_existing_constructors():
    """既有构造（publication._cached_verdicts 等）不传 degraded 仍兼容。"""
    verdict = conflict_judge.RelationVerdict(
        other_id="t", tier="fuzzy", relation="close_match", confidence=0.5, action="alert")
    assert verdict.degraded is False


# ==========================================================================
# 判定器默认路径 / strict 语义档
# ==========================================================================


def test_default_path_calls_semantic_matches_without_strict(monkeypatch):
    """P1-E：默认路径必须保持 ``semantic_matches(candidate, remaining)`` 调用形式。"""
    seen: list[tuple] = []

    def fake(cand, other_list, *, threshold=0.8):  # 不接受 strict —— 传了会 TypeError
        seen.append((len(other_list), threshold))
        return []

    monkeypatch.setattr(conflict_judge, "semantic_matches", fake)
    monkeypatch.setattr(conflict_judge, "_call_llm", lambda prompt: "")
    verdicts = conflict_judge.judge_relation(
        {"name": "销售", "definition": "销售额"},
        [{"id": "t1", "name": "銷售", "definition": "营业额"}],
    )
    assert seen == [(1, 0.8)]
    assert verdicts == []


def test_semantic_required_passes_strict_and_swallows_failure(monkeypatch):
    """P1-F：strict 失败不向上抛；已收集 exact/fuzzy pending 继续走 LLM。"""
    seen: dict[str, bool] = {}

    def fake(cand, other_list, *, threshold=0.8, strict=False):
        seen["strict"] = strict
        raise conflict_judge.SemanticUnavailableError("embedding")

    monkeypatch.setattr(conflict_judge, "semantic_matches", fake)
    monkeypatch.setattr(
        conflict_judge, "_call_llm",
        lambda prompt: json.dumps({"relation": "conflict", "confidence": 0.95}),
    )
    verdicts = conflict_judge.judge_relation(
        {"name": "订单 金额", "definition": "订单总金额"},
        [
            {"id": "t-hit", "name": "订单金额", "definition": "订单总金额"},
            {"id": "t-sem", "name": "库存数量", "definition": "库存"},
        ],
        semantic_required=True,
    )
    assert seen["strict"] is True
    degraded = [v for v in verdicts if v.degraded]
    assert len(degraded) == 1
    assert (degraded[0].other_id, degraded[0].tier, degraded[0].reason) == (
        "", "semantic", "embedding_unavailable")
    # pending 没被 early return 吞掉：LLM 冲突仍产出（409 优先于 503）
    assert any(v.other_id == "t-hit" and v.relation == "conflict" for v in verdicts)
    assert conflict_judge.decide_create(verdicts, "auto") is Decision.BLOCKED


def test_deterministic_only_skips_semantic_and_llm(monkeypatch):
    def boom(*args, **kwargs):
        raise AssertionError("manual 确定性档不得调用语义/LLM")

    monkeypatch.setattr(conflict_judge, "semantic_matches", boom)
    monkeypatch.setattr(conflict_judge, "_call_llm", boom)
    verdicts = conflict_judge.judge_relation(
        {"name": "订单 金额", "definition": "订单总金额"},
        [{"id": "t1", "name": "订单金额", "definition": "订单总金额"}],
        deterministic_only=True,
    )
    assert [(v.other_id, v.tier, v.relation) for v in verdicts] == [("t1", "fuzzy", "exact_match")]


def test_deterministic_only_fuzzy_with_different_definition_is_close(monkeypatch):
    monkeypatch.setattr(conflict_judge, "semantic_matches", lambda *a, **k: [])
    verdicts = conflict_judge.judge_relation(
        {"name": "订单 金额", "definition": "另一口径"},
        [{"id": "t1", "name": "订单金额", "definition": "订单总金额"}],
        deterministic_only=True,
    )
    assert verdicts[0].relation == "close_match"


# ==========================================================================
# API：manual（默认）路径
# ==========================================================================


def test_manual_exact_hit_is_rejected_without_any_model_call(api_env, monkeypatch):
    seed_terms([{"term_id": "term_gmv", "name": "GMV", "definition": "成交总额"}])
    monkeypatch.setattr(
        conflict_judge, "_call_llm",
        lambda prompt: pytest.fail("manual exact 不得调用 LLM"),
    )

    from dataswarm.knowledge.engine.metrics import embedding

    monkeypatch.setattr(
        embedding, "emb_available",
        lambda: pytest.fail("manual 不得触达 embedding"),
    )
    status, payload = _post({"name": "GMV", "definition": "另一套口径", "disambiguation_mode": "manual"})
    assert status == 422, payload
    assert payload["error"]["code"] == "VALIDATION_FAILED"
    assert "GMV" in payload["error"]["message"]


def test_manual_fuzzy_creates_with_warning(api_env):
    seed_terms([{"term_id": "term_amount", "name": "订单金额", "definition": "订单总金额"}])
    status, payload = _post({
        "name": "订单 金额", "definition": "另一套口径", "disambiguation_mode": "manual",
    })
    assert status == 201, payload
    created = _data(payload)
    assert created["disambiguation"]["mode"] == "manual"
    assert created["disambiguation"]["decision"] == "created"
    [warning] = created["disambiguation"]["warnings"]
    assert warning["term_id"] == "term_amount"
    assert warning["relation"] == "close_match"
    assert warning["tier"] == "fuzzy"
    assert "action" not in warning          # suggestions/warnings 不含 allow/alert/block
    assert created["term"]["name"] == "订单 金额"


def test_missing_mode_behaves_like_legacy_manual(api_env, monkeypatch):
    monkeypatch.setattr(
        conflict_judge, "_call_llm",
        lambda prompt: pytest.fail("不传 mode 应为 manual（零 LLM）"),
    )
    status, payload = _post({"name": "全新术语", "definition": "新定义"})
    assert status == 201, payload
    created = _data(payload)
    assert created["term"]["term_id"].startswith("term_")
    assert created["disambiguation"]["mode"] == "manual"
    assert created["sync"] is not None


def test_invalid_mode_returns_422_and_creates_nothing(api_env):
    status, payload = _post({"name": "任意术语", "definition": "任意定义", "disambiguation_mode": "llm"})
    assert status == 422, payload
    assert payload["error"]["code"] == "VALIDATION_FAILED"
    [issue] = payload["error"]["details"]["fields"]
    assert (issue["name"], issue["reason"]) == ("body.disambiguation_mode", "enum")
    assert glossary_db.list_terms(keyword="任意术语") == []


def test_client_term_id_is_rejected(api_env):
    """术语编号由服务端生成：请求体里的 term_id 是接口不接受的字段，不会再被静默忽略。"""
    status, payload = _post({
        "name": "服务端生成 ID", "definition": "定义", "term_id": "term_client_supplied",
    })
    assert status == 422, payload
    assert payload["error"]["code"] == "VALIDATION_FAILED"
    assert payload["error"]["details"]["fields"][0]["name"] == "body.term_id"
    assert glossary_db.list_terms(keyword="服务端生成 ID") == []


# ==========================================================================
# API：auto 路径
# ==========================================================================


def test_auto_empty_llm_response_returns_503_without_create(api_env, monkeypatch):
    seed_terms([{"term_id": "term_amount", "name": "订单金额", "definition": "订单总金额"}])
    _model_available(monkeypatch)
    monkeypatch.setattr(conflict_judge, "_call_llm", lambda prompt: "")

    status, payload = _post({
        "name": "订单 金额", "definition": "另一套口径", "disambiguation_mode": "auto",
    })
    assert status == 503, payload
    assert payload["error"]["code"] == "SEMANTIC_UNAVAILABLE"
    assert payload["error"]["details"]["reason"] == "llm"
    assert payload["error"]["retryable"] is True
    assert glossary_db.list_terms(keyword="订单 金额") == []


def test_auto_split_returns_409_with_suggestions(api_env, monkeypatch):
    seed_terms([{"term_id": "term_amount", "name": "订单金额", "definition": "订单总金额"}])
    _model_available(monkeypatch)
    monkeypatch.setattr(
        conflict_judge, "_call_llm",
        lambda prompt: json.dumps({"relation": "independent", "confidence": 0.5}),
    )

    status, payload = _post({
        "name": "订单 金额", "definition": "另一套口径", "disambiguation_mode": "auto",
    })
    assert status == 409, payload
    assert payload["error"]["code"] == "DISAMBIGUATION_CONFLICT"
    details = payload["error"]["details"]
    assert details["mode"] == "auto"
    assert details["decision"] == "blocked"
    [suggestion] = details["suggestions"]
    assert suggestion["term_id"] == "term_amount"
    assert suggestion["relation"] == "independent"
    assert "action" not in suggestion
    assert glossary_db.list_terms(keyword="订单 金额") == []


def test_auto_conflict_suggestion_qualified_name_is_human_readable(api_env, monkeypatch):
    """409 建议展示「表.列」限定名，不得暴露内部 column_id。"""
    seed_terms([{
        "term_id": "term_amount",
        "name": "订单金额",
        "definition": "订单总金额",
        "scope": {"column_ids": ["col:mysql:test:demo.orders.amount"]},
    }])
    _model_available(monkeypatch)
    monkeypatch.setattr(
        conflict_judge, "_call_llm",
        lambda prompt: json.dumps({"relation": "independent", "confidence": 0.5}),
    )

    status, payload = _post({
        "name": "订单 金额", "definition": "另一套口径", "disambiguation_mode": "auto",
    })
    assert status == 409, payload
    [suggestion] = payload["error"]["details"]["suggestions"]
    assert suggestion["qualified_name"] == "orders.amount"


def test_auto_runtime_embedding_failure_with_conflict_returns_409(api_env, monkeypatch):
    """P1-F：运行时 strict 失败 + 硬冲突 → 409（不是 503）。"""
    seed_terms([
        {"term_id": "term_amount", "name": "订单金额", "definition": "订单总金额"},
        {"term_id": "term_stock", "name": "库存数量", "definition": "库存件数"},
    ])
    _model_available(monkeypatch)
    from dataswarm.knowledge.engine.metrics import embedding

    monkeypatch.setattr(
        embedding, "embed_texts",
        lambda texts, **kwargs: (_ for _ in ()).throw(RuntimeError("embed boom")),
    )
    monkeypatch.setattr(
        conflict_judge, "_call_llm",
        lambda prompt: json.dumps({"relation": "conflict", "confidence": 0.95}),
    )

    status, payload = _post({
        "name": "订单 金额", "definition": "另一套口径", "disambiguation_mode": "auto",
    })
    assert status == 409, payload
    details = payload["error"]["details"]
    assert details["decision"] == "blocked"
    assert any(item["relation"] == "conflict" for item in details["suggestions"])
    assert glossary_db.list_terms(keyword="订单 金额") == []


def test_auto_runtime_embedding_failure_only_returns_503(api_env, monkeypatch):
    seed_terms([{"term_id": "term_stock", "name": "库存数量", "definition": "库存件数"}])
    _model_available(monkeypatch)
    from dataswarm.knowledge.engine.metrics import embedding

    monkeypatch.setattr(
        embedding, "embed_texts",
        lambda texts, **kwargs: (_ for _ in ()).throw(RuntimeError("embed boom")),
    )

    status, payload = _post({"name": "销售额", "definition": "销售额合计", "disambiguation_mode": "auto"})
    assert status == 503, payload
    assert payload["error"]["details"]["reason"] == "embedding"
    assert glossary_db.list_terms(keyword="销售额") == []


def test_auto_empty_comparison_text_returns_503(api_env, monkeypatch):
    """比较文本为空（``not all(texts)``）同样视为 embedding 不可用。"""
    seed_terms([{"term_id": "term_stock", "name": "库存数量", "definition": "库存件数"}])
    _model_available(monkeypatch)

    status, payload = _post({"name": " ", "definition": "", "disambiguation_mode": "auto"})
    assert status == 503, payload
    assert payload["error"]["code"] == "SEMANTIC_UNAVAILABLE"
    assert len(glossary_db.list_terms()) == 1  # 只有 seed 的既有术语，候选未入库


@pytest.mark.parametrize("missing", ["model_name", "api_base", "api_key"])
def test_auto_missing_llm_config_returns_503_reason_llm(api_env, monkeypatch, missing):
    seed_terms([{"term_id": "term_stock", "name": "库存数量", "definition": "库存件数"}])
    _model_available(monkeypatch, missing=missing)

    status, payload = _post({"name": "销售额", "definition": "销售额合计", "disambiguation_mode": "auto"})
    assert status == 503, payload
    assert payload["error"]["details"]["reason"] == "llm"
    assert glossary_db.list_terms(keyword="销售额") == []


def test_auto_embedding_unavailable_returns_503_reason_embedding(api_env, monkeypatch):
    seed_terms([{"term_id": "term_stock", "name": "库存数量", "definition": "库存件数"}])
    _model_available(monkeypatch, emb_available=False)

    status, payload = _post({"name": "销售额", "definition": "销售额合计", "disambiguation_mode": "auto"})
    assert status == 503
    assert payload["error"]["details"]["reason"] == "embedding"


def test_auto_without_existing_terms_skips_model_probe(api_env, monkeypatch):
    from dataswarm.knowledge.engine.metrics import embedding

    monkeypatch.setattr(
        embedding, "emb_available",
        lambda: pytest.fail("others 为空时 auto 不得探测模型"),
    )
    monkeypatch.setattr(
        conflict_judge, "_call_llm",
        lambda prompt: pytest.fail("others 为空时 auto 不得调用 LLM"),
    )
    status, payload = _post({"name": "首个术语", "definition": "定义", "disambiguation_mode": "auto"})
    assert status == 201, payload
    assert _data(payload)["disambiguation"] == {"mode": "auto", "decision": "created", "warnings": []}


# ==========================================================================
# API：比对集合只取 active 术语（deprecated / 未发布候选不参与）
# ==========================================================================


def test_auto_compares_active_terms_only(api_env, monkeypatch):
    seed_terms([{"term_id": "term_active", "name": "有效术语", "definition": "有效定义"}])
    deprecated = seed_terms([{"term_id": "term_old", "name": "废弃术语", "definition": "旧定义"}])[0]
    glossary_db.delete_term(deprecated["term_id"])
    seed_candidate({
        "asset_id": "candidate_unpublished", "asset_type": "term", "title": "未发布候选",
        "content": "候选定义", "status": "draft",
    })

    captured: dict[str, list[str]] = {}

    def fake_judge(candidate, others, **kwargs):
        captured["names"] = [item.get("name") for item in others]
        return []

    monkeypatch.setattr(conflict_judge, "judge_relation", fake_judge)
    monkeypatch.setattr(glossary_v1, "_semantic_preflight", lambda: "")

    status, payload = _post({"name": "新术语", "definition": "新定义", "disambiguation_mode": "auto"})
    assert status == 201, payload
    assert captured["names"] == ["有效术语"]


# ==========================================================================
# 审计：created / blocked 两条事件（无正文、candidate_only 标记）
# ==========================================================================


def test_audit_created_event_has_no_term_text(api_env, monkeypatch):
    monkeypatch.setattr(glossary_db, "new_term_id", lambda: "term_fixed_candidate")
    seed_terms([{"term_id": "term_amount", "name": "订单金额", "definition": "订单总金额"}])

    status, payload = _post({
        "name": "订单 金额", "definition": "另一套口径", "disambiguation_mode": "manual",
    })
    assert status == 201, payload
    assert _data(payload)["term"]["term_id"] == "term_fixed_candidate"
    [event] = store.events("term_fixed_candidate")
    assert event["action"] == "glossary_term_create"
    assert event["actor"] == "glossary-create"
    payload = json.loads(event["payload_json"])
    assert payload["mode"] == "manual"
    assert payload["decision"] == "created"
    assert payload["name_sha256"] != ""
    assert payload["definition_sha256"] != ""
    assert payload["warnings"] and "action" not in payload["warnings"][0]
    assert "订单 金额" not in event["payload_json"]
    assert "另一套口径" not in event["payload_json"]


def test_audit_blocked_event_marks_candidate_only(api_env, monkeypatch):
    monkeypatch.setattr(glossary_db, "new_term_id", lambda: "term_fixed_candidate")
    seed_terms([{"term_id": "term_amount", "name": "订单金额", "definition": "订单总金额"}])
    _model_available(monkeypatch)
    monkeypatch.setattr(
        conflict_judge, "_call_llm",
        lambda prompt: json.dumps({"relation": "independent", "confidence": 0.5}),
    )

    status, payload = _post({
        "name": "订单 金额", "definition": "另一套口径", "disambiguation_mode": "auto",
    })
    assert (status, payload["error"]["code"]) == (409, "DISAMBIGUATION_CONFLICT")
    [event] = store.events("term_fixed_candidate")
    assert event["action"] == "glossary_term_create_blocked"
    payload = json.loads(event["payload_json"])
    assert payload["candidate_only"] is True
    assert payload["decision"] == "blocked"
    assert payload["suggestions"] == [
        {"term_id": "term_amount", "tier": "fuzzy", "relation": "independent", "confidence": 0.5}
    ]
    assert "订单 金额" not in event["payload_json"]
    assert "另一套口径" not in event["payload_json"]


def test_audit_failure_does_not_block_creation(api_env, monkeypatch):
    monkeypatch.setattr(
        store, "record_event",
        lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("event sink down")),
    )
    status, payload = _post({"name": "纯新术语", "definition": "定义"})
    assert status == 201, payload
    assert _data(payload)["term"]["name"] == "纯新术语"
