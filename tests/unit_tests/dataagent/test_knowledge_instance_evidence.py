# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""M1 先红用例：P1 实例证据判定器（方案 §2.2 P1-U1..U4、§3.3 第 3 条）。

本模块只消费 ``knowledge/conflict_judge.py`` 的接口桩与 M1 fixture
（``fixtures/knowledge_fixture.py``）：M1 阶段全部预期因 ``NotImplementedError``
失败，M3 实现后转绿。

判定规则（方案 §3.3 第 3 条，防误拆分）：
- 类型不同 → ``different``；
- 同类型 + 值域有重叠 → ``same``；
- 同类型 + 值域不重叠 → 仅当格式明显不相容（日期 vs 枚举）才 ``different``，
  否则 ``uncertain``（同概念不同语言词表必须落在 ``uncertain``）；
- 采样不可得 → ``uncertain``。
"""
from __future__ import annotations

import sqlite3
from typing import Any

from dataswarm.knowledge.engine.knowledge import conflict_judge
from tests.unit_tests.dataagent.fixtures.knowledge_fixture import (
    load_pairs,
    prepare_metadata_db,
    seed_candidate,
    seed_source_dbs,
    seed_terms,
)

_SAMPLE_LIMIT = 5


def _schema_from_side(side: dict[str, Any]) -> dict[str, Any]:
    """把标注集的一侧转成判定器 schema 参数（table/column/column_type）。"""
    column = str(side.get("column") or side.get("name") or "")
    column_type = side.get("column_type")
    if not column_type:
        column_type = "TEXT" if side.get("values") else ""
    return {"table": str(side.get("table") or ""), "column": column, "column_type": str(column_type)}


def _samples_from_side(side: dict[str, Any]) -> dict[str, list[str]] | None:
    """标注集自带 values 时转成 ``{列名: 采样值}``；无值返回 None（采样不可得）。"""
    values = side.get("values")
    if not values:
        return None
    column = str(side.get("column") or side.get("name") or "")
    return {column: [str(value) for value in values]}


def _source_column(db_refs: dict[str, str], table: str, column: str) -> tuple[str, list[str]] | None:
    """从已 seed 的源库取列类型与至多 5 个样例值。"""
    for db_ref in db_refs.values():
        path = db_ref.split("sqlite://", 1)[-1]
        conn = sqlite3.connect(path)
        try:
            types = {row[1]: row[2] or "" for row in conn.execute(f'PRAGMA table_info("{table}")')}
            if column not in types:
                continue
            rows = conn.execute(
                f'SELECT "{column}" FROM "{table}" WHERE "{column}" IS NOT NULL LIMIT ?',
                (_SAMPLE_LIMIT,),
            ).fetchall()
            return str(types[column]), [str(row[0]) for row in rows]
        finally:
            conn.close()
    return None


def _sample_side(
    db_refs: dict[str, str], schema: dict[str, Any]
) -> dict[str, list[str]] | None:
    """按 schema 的 table/column 从 seed 源库补齐采样值。"""
    if not (schema["table"] and schema["column"]):
        return None
    sampled = _source_column(db_refs, schema["table"], schema["column"])
    if sampled is None:
        return None
    column_type, values = sampled
    schema["column_type"] = schema["column_type"] or column_type
    return {schema["column"]: values} if values else None


def _instance_case(
    pair: dict[str, Any], db_refs: dict[str, str] | None = None
) -> tuple[dict[str, Any], dict[str, Any], dict[str, list[str]] | None,
           dict[str, list[str]] | None] | None:
    """构造一对标注的实例证据输入；无任何实例信息时返回 None（不可判定）。"""
    left, right = pair["left"], pair["right"]
    schema_a, schema_b = _schema_from_side(left), _schema_from_side(right)
    samples_a, samples_b = _samples_from_side(left), _samples_from_side(right)
    if db_refs is not None:
        if samples_a is None:
            samples_a = _sample_side(db_refs, schema_a)
        if samples_b is None:
            samples_b = _sample_side(db_refs, schema_b)
    if not (samples_a or samples_b):
        return None
    return schema_a, schema_b, samples_a, samples_b


def _expected_evidence(pair: dict[str, Any]) -> str:
    """标注集 → 实例证据期望（缺省不约束时按「同一物理列 → same，否则 uncertain」）。"""
    expected = pair.get("expected") or {}
    if expected.get("evidence"):
        return str(expected["evidence"])
    if "different" in (expected.get("forbid") or ()):
        return "uncertain"
    left, right = pair["left"], pair["right"]
    same_column = (
        bool(left.get("table"))
        and left.get("table") == right.get("table")
        and left.get("column") == right.get("column")
    )
    return "same" if same_column else "uncertain"


# ---------------------------------------------------------------------------
# P1-U1 实例证据三态（直接调用纯函数）
# ---------------------------------------------------------------------------


def test_p1_u1_type_mismatch_is_different():
    """P1-U1：类型不同 → different。"""
    verdict = conflict_judge.judge_instance_evidence(
        {"table": "orders", "column": "status", "column_type": "TEXT"},
        {"table": "orders", "column": "created_at", "column_type": "DATE"},
        {"status": ["待支付", "已完成"]},
        {"created_at": ["2026-01-01", "2026-01-02"]},
    )
    assert verdict == "different"


def test_p1_u1_same_type_overlapping_values_is_same():
    """P1-U1：同类型 + 值域有重叠 → same。"""
    verdict = conflict_judge.judge_instance_evidence(
        {"table": "orders", "column": "status", "column_type": "TEXT"},
        {"table": "order_hdr", "column": "status", "column_type": "TEXT"},
        {"status": ["待支付", "已完成"]},
        {"status": ["已完成", "已发货"]},
    )
    assert verdict == "same"


def test_p1_u1_disjoint_incompatible_values_is_different():
    """P1-U1：同类型 + 值域不重叠且格式明显不相容（日期 vs 枚举）→ different。"""
    verdict = conflict_judge.judge_instance_evidence(
        {"table": "orders", "column": "status", "column_type": "TEXT"},
        {"table": "orders", "column": "status", "column_type": "TEXT"},
        {"status": ["2026-01-01", "2026-01-02", "2026-01-03"]},
        {"status": ["待支付", "已完成"]},
    )
    assert verdict == "different"


def test_p1_u1_disjoint_compatible_values_is_uncertain():
    """P1-U1：同类型 + 值域不重叠但格式相容（中英枚举）→ uncertain。"""
    verdict = conflict_judge.judge_instance_evidence(
        {"table": "orders", "column": "status", "column_type": "TEXT"},
        {"table": "order_hdr", "column": "status", "column_type": "TEXT"},
        {"status": ["待支付", "已完成"]},
        {"status": ["pending", "done"]},
    )
    assert verdict == "uncertain"


def test_p1_u1_sampling_unavailable_is_uncertain():
    """P1-U1：采样不可得 → uncertain。"""
    verdict = conflict_judge.judge_instance_evidence(
        {"table": "orders", "column": "status", "column_type": "TEXT"},
        {"table": "order_hdr", "column": "status", "column_type": "TEXT"},
        None,
        None,
    )
    assert verdict == "uncertain"


# ---------------------------------------------------------------------------
# P1-U2 同名异义自动拆分：different 只 alert + 拆分建议，不静默合并
# ---------------------------------------------------------------------------


def test_p1_u2_different_instance_evidence_alerts_with_entity_qualified_split(monkeypatch, tmp_path):
    """P1-U2：实例证据 different 时产出 alert，reason 含「表业务实体限定」拆分建议。"""
    prepare_metadata_db(monkeypatch, tmp_path)
    existing = seed_candidate({
        "asset_type": "term",
        "title": "订单状态",
        "content": "订单物流状态，取值为待发货/已签收",
        "source": {"schema": {"table": "orders", "column": "status", "column_type": "TEXT"}},
        "scope": {"column_ids": ["orders.status"]},
    })
    candidate = {
        "asset_id": "cand-p1-u2",
        "asset_type": "term",
        "title": "订单状态",
        "content": "订单支付状态，取值为待支付/已完成",
        "source": {"schema": {"table": "order_hdr", "column": "status", "column_type": "TEXT"}},
        "scope": {"column_ids": ["order_hdr.status"]},
    }
    monkeypatch.setattr(conflict_judge, "judge_instance_evidence", lambda *args, **kwargs: "different")

    verdicts = conflict_judge.judge_relation(candidate, [existing], samples={"status": ["待支付", "已完成"]})

    matched = [verdict for verdict in verdicts if verdict.other_id == existing["asset_id"]]
    assert matched, "同名异义候选必须产出针对既有术语的判定"
    assert all(verdict.action == "alert" for verdict in matched), "实例证据 different 不得 allow 合并"
    assert all("表业务实体限定" in verdict.reason for verdict in matched), \
        "拆分建议须沿用「表业务实体限定」前缀"


# ---------------------------------------------------------------------------
# P1-U3 镜像对（防误拆分）：值域词表不同不得判 different
# ---------------------------------------------------------------------------


def test_p1_u3_synonym_mirror_pairs_are_never_different():
    """P1-U3：同概念不同语言/编码值域 → uncertain，不得 different。"""
    mirror_pairs = [pair for pair in load_pairs() if pair["kind"] == "synonym_mirror"]
    assert mirror_pairs, "标注集缺少 synonym_mirror 对"

    for pair in mirror_pairs:
        case = _instance_case(pair)
        assert case is not None, f"{pair['id']} 应带 values 可判定"
        verdict = conflict_judge.judge_instance_evidence(*case)
        expected = pair.get("expected") or {}
        assert verdict == expected.get("evidence", "uncertain"), f"{pair['id']} 期望 uncertain"
        assert verdict not in (expected.get("forbid") or ()), f"{pair['id']} 不得判 different"


# ---------------------------------------------------------------------------
# P1-U4 降级路径：采样不可得 → uncertain，继续进入语义档，不得直接 block
# ---------------------------------------------------------------------------


def test_p1_u4_missing_samples_and_unreachable_source_degrade_to_uncertain(monkeypatch, tmp_path):
    """P1-U4：samples=None 或 db_ref 不可达时实例证据一律 uncertain。"""
    prepare_metadata_db(monkeypatch, tmp_path)
    db_refs = seed_source_dbs(tmp_path)
    schema_a = {"table": "orders", "column": "status", "column_type": "TEXT", "db_ref": db_refs["db_a"]}
    schema_b = {"table": "orders", "column": "status", "column_type": "TEXT", "db_ref": db_refs["db_b"]}

    assert conflict_judge.judge_instance_evidence(schema_a, schema_b, None, None) == "uncertain"

    unreachable = {**schema_a, "db_ref": f"sqlite://{tmp_path / 'unreachable.sqlite'}"}
    assert conflict_judge.judge_instance_evidence(unreachable, schema_b, None, None) == "uncertain"


def test_p1_u4_degraded_evidence_enters_semantic_tier_without_block(monkeypatch, tmp_path):
    """P1-U4：降级为 uncertain 后仍走语义档终审（解析失败 → alert），不得直接 block。"""
    prepare_metadata_db(monkeypatch, tmp_path)
    existing = seed_terms([{"name": "订单状态", "definition": "订单支付状态"}])[0]
    asset = {
        "asset_id": "cand-p1-u4",
        "asset_type": "term",
        "title": "订单状态",
        "content": "订单物流状态",
        "source": {"schema": {"table": "orders", "column": "status", "column_type": "TEXT",
                              "db_ref": f"sqlite://{tmp_path / 'unreachable.sqlite'}"}},
        "scope": {"column_ids": ["orders.status"]},
    }
    monkeypatch.setattr(conflict_judge, "judge_instance_evidence", lambda *args, **kwargs: "uncertain")
    monkeypatch.setattr(
        conflict_judge,
        "semantic_matches",
        lambda candidate, others, **kwargs: [{"other_id": existing["term_id"], "score": 0.95}],
    )
    llm_calls: list[str] = []
    monkeypatch.setattr(conflict_judge, "_call_llm", lambda prompt: llm_calls.append(prompt) or "invalid-json")

    verdicts = conflict_judge.evaluate(asset)

    assert llm_calls, "降级后必须继续进入语义档 LLM 终审"
    assert verdicts, "降级后仍须产出语义档判定"
    assert all(verdict.action != "block" for verdict in verdicts), "降级路径不得直接 block"


# ---------------------------------------------------------------------------
# 附加指标：P1 判定准确率与误拆分率（标注集单测，Gate 2）
# ---------------------------------------------------------------------------


def test_p1_labeled_pairs_accuracy_and_mis_split_metrics(tmp_path):
    """用 synonym/synonym_mirror/distinct 标注对计算 P1 判定指标（§2.3）。

    准确率分母只计「有实例证据可判定」的对（自带 values 或两侧同物理列可由
    seed 源库采样）——无采样对按规则恒为 uncertain，计入会稀释指标且不检验
    same 判定；它们由 P1-U1/U3 的 uncertain 断言单独覆盖。
    """
    db_refs = seed_source_dbs(tmp_path)
    kinds = {"synonym", "synonym_mirror", "distinct"}
    judged: list[tuple[dict[str, Any], str]] = []
    for pair in load_pairs():
        if pair["kind"] not in kinds:
            continue
        case = _instance_case(pair, db_refs)
        if case is None:
            continue
        judged.append((pair, conflict_judge.judge_instance_evidence(*case)))

    assert judged, "标注集应存在可做实例证据判定的对"
    correct = sum(1 for pair, verdict in judged if verdict == _expected_evidence(pair))
    accuracy = correct / len(judged)

    synonym_judged = [(pair, verdict) for pair, verdict in judged
                      if pair["kind"] in {"synonym", "synonym_mirror"}]
    assert synonym_judged, "标注集应存在可判定的同义对（误拆分率分母）"
    mis_split = sum(1 for _, verdict in synonym_judged if verdict == "different") / len(synonym_judged)

    assert accuracy >= 0.90, f"P1 判定准确率 {accuracy:.2%} < 90%"
    assert mis_split <= 0.02, f"P1 误拆分率 {mis_split:.2%} > 2%"
