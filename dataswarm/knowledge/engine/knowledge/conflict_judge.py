# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""知识冲突判定器——M3 门禁升级的判定核心。

设计文档：``docs/knowledge-schema-remediation-plan.md`` §3.3。
本模块把 ``store.conflicts()`` 的「一档匹配 × 一档动作」扩展为
「三档匹配 × 六类关系 × 三档动作」，供自动发布（``_auto_publish``）与
人工发布（``publication.publish_authority_asset``）两条路径共用。

判定口径：
- 匹配三档：精确 → 语义相似（相似度阈值 0.8）→ 模糊；
- 关系六类：exact/close/broad/narrow/related/独立；
- 动作三档：allow（直接放行）/ alert（标记待审）/ block（拒绝写入）；
- 实例证据：按实例取值比对判定同义/异义，支撑防误拆分规则。

**职责边界**：本模块只做判定（纯函数优先），动作落地/审计事件属发布链路（T7）。
LLM 与向量能力均为可打桩边界——``_call_llm`` / ``semantic_matches``。
"""
from __future__ import annotations

import json
import logging
import math
import os
import re
import threading
from dataclasses import dataclass
from difflib import SequenceMatcher
from enum import Enum
from typing import Any

from dataswarm.knowledge.engine.common import validation_feedback

logger = logging.getLogger(__name__)

#: 匹配档位（成本从低到高）
TIERS: tuple[str, ...] = ("exact", "fuzzy", "semantic")

#: 关系词汇（术语映射语义）
RELATIONS: tuple[str, ...] = (
    "exact_match",
    "close_match",
    "broad",
    "narrow",
    "conflict",
    "independent",
)

#: 动作分级（调研 §4.5）
ACTIONS: tuple[str, ...] = ("allow", "alert", "block")

#: 实例证据三态（调研 §5.2；防误拆分规则见方案 §3.3）
EVIDENCE_STATES: tuple[str, ...] = ("same", "different", "uncertain")

#: fuzzy 档 difflib 相似度下限（方案 §3.3 第 1 条；与 scope_suggestions 同源）。
#: 0.72：typo/括号/空格差异可达，繁简（0.5）与缩写（0.6）不可达。
_FUZZY_FLOOR = 0.72

#: 高置信阈值（含等号）；低于此值一律保守降级 alert。
_HIGH_CONFIDENCE = 0.8

#: 文档候选出处上下文的引句前后截取窗口（字符）。纯工程护栏：限制超长证据段
#: 进入终审 prompt 的体量，不是业务阈值；窗口内文本足够还原主体限定词的语境。
_EVIDENCE_CONTEXT_WINDOW = 200

#: 实例证据「明确不相容」判定用的日期形态。
_DATE_RE = re.compile(r"^\d{4}[-/.]\d{1,2}[-/.]\d{1,2}(?:[ T].*)?$")

#: 类型同族映射——仅当两侧都识别出类型且族不同才判 different。
_TYPE_FAMILIES: dict[str, str] = {
    "text": "text", "varchar": "text", "varchar2": "text", "char": "text",
    "nchar": "text", "nvarchar": "text", "string": "text", "clob": "text",
    "enum": "text", "uuid": "text", "json": "text", "jsonb": "text", "xml": "text",
    "int": "numeric", "integer": "numeric", "bigint": "numeric", "smallint": "numeric",
    "tinyint": "numeric", "mediumint": "numeric", "serial": "numeric", "int64": "numeric",
    "real": "numeric", "float": "numeric", "double": "numeric", "decimal": "numeric",
    "numeric": "numeric", "number": "numeric", "money": "numeric",
    "date": "temporal", "datetime": "temporal", "timestamp": "temporal",
    "timestamptz": "temporal", "time": "temporal",
    "bool": "boolean", "boolean": "boolean",
}

#: 可观测计数（Gate 2 降级路径指标，方案 §2.3）。
_STATS_LOCK = threading.Lock()
_STATS: dict[str, int] = {"evidence_checks": 0, "downgraded": 0, "llm_calls": 0}

_LLM_SYSTEM_PROMPT = (
    "你是数据术语消歧判定器。请判断候选条目与既有条目之间的关系。"
    "relation 只能是 exact_match / close_match / broad / narrow / conflict / independent 之一；"
    "若结论是不同主体或不同概念（即使名称、列名相似），relation 必须返回 independent；"
    "close_match 仅用于疑似同一概念、需要人工确认的情况。"
    "confidence 为 0..1 的数值，reason 直接陈述判定关系与依据（名称/证据/范围等），"
    "不要引用或复述条目的定义原文——定义在评审选项中已可见，复述只会让判定说明与"
    "评审选项重复。只输出 JSON，不要输出其他文字："
    '{"relation": "...", "confidence": 0.0, "reason": "..."}'
)


class SemanticUnavailableError(Exception):
    """语义能力不可用（``semantic_matches(strict=True)`` 专用）。

    Attributes:
        reason: 失败面（``"embedding"`` 等），供 API 层映射 503 的 ``reason``。
    """

    def __init__(self, reason: str = "embedding"):
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class RelationVerdict:
    """一条候选↔既有条目的判定结果。

    Attributes:
        other_id: 既有条目 ID（术语 ID 或知识资产 ID）。
        tier: 命中的匹配档（``TIERS`` 之一）。
        relation: 关系类型（``RELATIONS`` 之一）。
        confidence: 判定置信度（0..1）；低置信应降级为 ``alert``。
        action: 建议动作（``ACTIONS`` 之一）。
        reason: 人类可读依据（评审侧展示用）。
        degraded: 判定链路（LLM/embedding）不可用时的保守降级标记；
            新建入口据此映射 503（不入库），不进 ``conflict_verdicts`` 缓存。
    """

    other_id: str
    tier: str
    relation: str
    confidence: float
    action: str
    reason: str = ""
    degraded: bool = False


# ==========================================================================
# 通用归一化 / 字段提取
# ==========================================================================


def _normalize(text: Any) -> str:
    """复用 ``store.normalize``（NFKC + casefold + 空白折叠）。"""
    from .store import normalize

    return normalize(text)


def _asset_id(item: dict[str, Any]) -> str:
    """从知识资产/术语/候选三类 dict 形态提取稳定 ID。"""
    for key in ("asset_id", "term_id", "id"):
        value = item.get(key)
        if value:
            return str(value)
    return ""


def _asset_name(item: dict[str, Any]) -> str:
    """提取名称：知识资产用 ``title``，术语用 ``name``。"""
    for key in ("title", "name"):
        value = item.get(key)
        if value:
            return str(value)
    return ""


def _asset_definition(item: dict[str, Any]) -> str:
    """提取定义：知识资产用 ``content``，术语用 ``definition``。"""
    for key in ("content", "definition"):
        value = item.get(key)
        if value:
            return str(value)
    return ""


def _asset_source(item: dict[str, Any]) -> dict[str, Any]:
    source = item.get("source")
    return source if isinstance(source, dict) else {}


def _asset_schema(item: dict[str, Any]) -> dict[str, Any]:
    """取 ``source.schema``（或顶层 ``schema``；缺省空 dict）。"""
    source = _asset_source(item)
    schema = source.get("schema")
    if not isinstance(schema, dict):
        schema = item.get("schema")
    return dict(schema) if isinstance(schema, dict) else {}


def _asset_aliases(item: dict[str, Any]) -> tuple[str, ...]:
    """收集名称别名：glossary 的 ``synonyms_list`` 与 source 侧记录的同义词。"""
    aliases: list[str] = []
    source = _asset_source(item)
    for container in (source, item):
        for key in ("synonyms", "aliases", "synonyms_list"):
            values = container.get(key)
            if isinstance(values, (list, tuple)):
                aliases.extend(str(value) for value in values if str(value).strip())
    # 去重并保持顺序
    return tuple(dict.fromkeys(aliases))


def _asset_samples(item: dict[str, Any]) -> dict[str, list[str]] | None:
    """从资产来源读取已记录采样；未采样返回 None。"""
    source = _asset_source(item)
    for container in (source, item):
        samples = container.get("samples")
        if isinstance(samples, dict):
            normalized = {
                str(column): [str(value) for value in values]
                for column, values in samples.items()
                if isinstance(values, (list, tuple))
            }
            if normalized:
                return normalized
    return None


def _semantic_text(item: dict[str, Any]) -> str:
    """语义档文本模板：名称 + 定义 + 限定名/scope。"""
    parts = [_asset_name(item), _asset_definition(item)]
    scope = item.get("scope")
    if isinstance(scope, dict):
        columns = scope.get("column_ids")
        if isinstance(columns, (list, tuple)):
            parts.append(" ".join(str(column) for column in columns))
    schema = _asset_schema(item)
    if schema.get("table") and schema.get("column"):
        parts.append(f"{schema['table']}.{schema['column']}")
    return "\n".join(part for part in parts if part).strip()


# ==========================================================================
# 档位 1/2：确定性精确 + 模糊
# ==========================================================================


def match_tier(
    name_a: str,
    name_b: str,
    *,
    aliases_a: tuple[str, ...] = (),
    aliases_b: tuple[str, ...] = (),
) -> str | None:
    """确定性档位匹配：返回 ``"exact"`` / ``"fuzzy"`` / ``None``。

    规则（方案 §3.3 第 1 条；M3 锁定）：
    - exact：两侧名称或别名经 ``store.normalize``（NFKC + casefold + 空白折叠）
      后任一相等——**纯全半角字母、全角空格、全角括号经 NFKC 后相等，均归 exact**；
    - fuzzy：NFKC 归一后**仍不相等**的近形——typo 编辑距离、括号/后缀增删等
      可由 ``difflib.SequenceMatcher`` 判定的差异（阈值 ``_FUZZY_FLOOR``）；
    - **繁简（销售/銷售）与缩写（uid/user_id）不归本档**，由 semantic 档覆盖。

    Args:
        name_a / name_b: 两侧主名称。
        aliases_a / aliases_b: 两侧别名（归一化后参与 exact 比较）。

    Returns:
        ``"exact"`` / ``"fuzzy"`` / ``None``。
    """
    variants_a = {_normalize(name_a), *(_normalize(alias) for alias in aliases_a)}
    variants_b = {_normalize(name_b), *(_normalize(alias) for alias in aliases_b)}
    variants_a.discard("")
    variants_b.discard("")

    if variants_a & variants_b:
        return "exact"

    for value_a in variants_a:
        for value_b in variants_b:
            if SequenceMatcher(None, value_a, value_b).ratio() >= _FUZZY_FLOOR:
                return "fuzzy"
    return None


# ==========================================================================
# 实例证据：三态（确定性、零 LLM）
# ==========================================================================


def _type_family(column_type: Any) -> str | None:
    """列类型 → 同族（text/numeric/temporal/boolean）；未知返回 None。"""
    text = str(column_type or "").strip().lower()
    if not text:
        return None
    base = re.split(r"[\s(]", text, maxsplit=1)[0]
    return _TYPE_FAMILIES.get(base)


def _collect_values(samples: dict[str, list[str]] | list[str] | None) -> list[str]:
    """把 ``{列名: 值列表}``（或裸列表）摊平成非空字符串值。"""
    if not samples:
        return []
    if isinstance(samples, dict):
        iterable: list[Any] = []
        for values in samples.values():
            if isinstance(values, (list, tuple)):
                iterable.extend(values)
    elif isinstance(samples, (list, tuple)):
        iterable = list(samples)
    else:
        return []
    return [str(value) for value in iterable if value is not None and str(value).strip()]


def _value_kind(values: list[str]) -> str:
    """值域形态：temporal / numeric / boolean / text / empty。"""
    cleaned = [value.strip() for value in values if value.strip()]
    if not cleaned:
        return "empty"
    if all(_DATE_RE.match(value) for value in cleaned):
        return "temporal"
    if all(_is_number(value) for value in cleaned):
        return "numeric"
    if all(value.casefold() in {"true", "false", "yes", "no", "y", "n"} for value in cleaned):
        return "boolean"
    return "text"


def _is_number(value: str) -> bool:
    try:
        float(value.replace(",", ""))
        return True
    except ValueError:
        return False


def _formats_incompatible(kind_a: str, kind_b: str) -> bool:
    """值域格式是否「明显不相容」——仅 temporal 与其他形态冲突时判否。

    同概念不同语言词表（{待支付} vs {pending}）同属 text，必须留在 uncertain；
    数字型 ID 与文本 ID 也可能是同一物理含义，故 numeric vs text 同样保守降级。
    """
    if kind_a == kind_b:
        return False
    return "temporal" in (kind_a, kind_b)


def judge_instance_evidence(
    schema_a: dict[str, Any],
    schema_b: dict[str, Any],
    samples_a: dict[str, list[str]] | None = None,
    samples_b: dict[str, list[str]] | None = None,
) -> str:
    """实例证据三态判定：``same`` / ``different`` / ``uncertain``。

    规则（方案 §3.3 第 3 条，防误拆分）：
    - 类型不同 → ``different``；
    - 同类型 + 值域有重叠 → ``same``；
    - 同类型 + 值域不重叠 → **仅当值域格式明显不相容**（如日期 vs 枚举）才
      ``different``，否则 ``uncertain``（同概念不同语言词表必须落在 uncertain）；
    - 采样不可得 → ``uncertain``。

    动作语义（M3 锁定）：``different`` → ``alert`` + 拆分建议（**不自动合并**）；
    ``block`` 仅保留给 LLM 判定的 ``conflict``（口径矛盾）。

    Args:
        schema_a/schema_b: 至少含 ``table``/``column``/``column_type`` 的映射；
            可附加 ``db_ref``（M3 按需重采样，方案 A）。
        samples_a/samples_b: 列名 → 采样值列表；None 表示未采样（→ uncertain）。

    Returns:
        ``"same"`` / ``"different"`` / ``"uncertain"``。
    """
    result = _judge_instance_evidence_impl(schema_a, schema_b, samples_a, samples_b)
    with _STATS_LOCK:
        _STATS["evidence_checks"] += 1
        if result == "uncertain":
            _STATS["downgraded"] += 1
    return result


def _judge_instance_evidence_impl(
    schema_a: dict[str, Any],
    schema_b: dict[str, Any],
    samples_a: dict[str, list[str]] | None,
    samples_b: dict[str, list[str]] | None,
) -> str:
    family_a = _type_family(schema_a.get("column_type"))
    family_b = _type_family(schema_b.get("column_type"))
    if family_a and family_b and family_a != family_b:
        return "different"

    values_a = _collect_values(samples_a)
    values_b = _collect_values(samples_b)
    if not values_a or not values_b:
        return "uncertain"

    normalized_a = {_normalize(value) for value in values_a}
    normalized_b = {_normalize(value) for value in values_b}
    normalized_a.discard("")
    normalized_b.discard("")
    if normalized_a & normalized_b:
        return "same"

    kind_a = _value_kind(values_a)
    kind_b = _value_kind(values_b)
    if _formats_incompatible(kind_a, kind_b):
        return "different"
    return "uncertain"


# ==========================================================================
# 档位 3：语义（向量近邻）
# ==========================================================================


def semantic_matches(
    candidate: dict[str, Any],
    others: list[dict[str, Any]],
    *,
    threshold: float = 0.8,
    strict: bool = False,
) -> list[dict[str, Any]]:
    """语义档：向量近邻 top-k（cosine 阈值默认 0.8，调研 §6.2）。

    复用 ``glossary/sync.py`` 的 embedding 能力（与术语向量投影同配置同 provider）。
    **默认（``strict=False``）未配置 embedding 或调用失败时返回空列表**
    （不联网、不抛异常），由调用方继续走保守降级——既有发布/巡检路径依赖此契约。

    ``strict=True``（新建术语 auto 消歧专用）：未配置/调用异常/空向量/
    比较文本为空（``not all(texts)``）一律抛 :class:`SemanticUnavailableError`，
    由 ``judge_relation(semantic_required=True)`` 捕获并转合成 degraded verdict。

    Args:
        candidate: 候选条目（含 title/content 或 name/definition）。
        others: 既有条目列表。
        threshold: cosine 命中阈值。
        strict: True 时不可用即抛异常（而非返回空列表）。

    Returns:
        ``[{"other_id": str, "score": float}, ...]``，按分数降序。

    Raises:
        SemanticUnavailableError: ``strict=True`` 且语义能力不可用。
    """
    if not others:
        return []
    texts = [_semantic_text(candidate)] + [_semantic_text(other) for other in others]
    if not all(texts):
        if strict:
            raise SemanticUnavailableError("embedding")
        return []
    try:
        from ..metrics import embedding

        if not embedding.emb_available():
            raise SemanticUnavailableError("embedding")
        outcome = embedding.embed_texts(texts)
        if str(getattr(outcome, "error", "") or ""):
            raise SemanticUnavailableError("embedding")
        vectors = list(outcome.vectors)
    except SemanticUnavailableError:
        if strict:
            raise
        return []
    except Exception as exc:  # noqa: BLE001 —— 降级契约：无向量能力返回空
        if strict:
            raise SemanticUnavailableError("embedding") from exc
        logger.info("[conflict_judge] semantic tier degraded: %s: %s", type(exc).__name__, exc)
        return []
    if not vectors or len(vectors) != len(texts):
        if strict:
            raise SemanticUnavailableError("embedding")
        return []

    candidate_vector = [float(value) for value in vectors[0]]
    matches: list[dict[str, Any]] = []
    for other, vector in zip(others, vectors[1:]):
        other_id = _asset_id(other)
        if not other_id:
            continue
        score = round(embedding.cosine(candidate_vector, [float(value) for value in vector]), 4)
        if score >= threshold:
            matches.append({"other_id": other_id, "score": score})
    matches.sort(key=lambda item: item["score"], reverse=True)
    return matches


# ==========================================================================
# 六类关系 → 三档动作
# ==========================================================================


def relation_action(relation: str, confidence: float, *, high_confidence: float = _HIGH_CONFIDENCE) -> str:
    """六类关系 + 置信度 → 建议动作（方案 §3.3 第 2 条）。

    映射：
    - ``exact_match`` 且 ``confidence >= high_confidence`` → ``allow``（对齐/合并）；
    - ``close_match`` / ``broad`` / ``narrow`` → ``alert``（留评审+建议）；
    - ``conflict`` → ``block``（永不自动合并）；
    - ``independent`` 高置信 → ``allow``（新建）；
    - 非法关系 / 低置信 → ``alert``（宁保守）。

    Args:
        relation: ``RELATIONS`` 之一。
        confidence: 判定置信度（0..1）。
        high_confidence: 高置信阈值（含等号）。

    Returns:
        ``"allow"`` / ``"alert"`` / ``"block"``。
    """
    if relation not in RELATIONS:
        return "alert"
    try:
        score = float(confidence)
    except (TypeError, ValueError):
        return "alert"
    if math.isnan(score) or not 0.0 <= score <= 1.0:
        return "alert"
    if relation == "conflict":
        return "block"
    if relation in {"close_match", "broad", "narrow"}:
        return "alert"
    if relation in {"exact_match", "independent"}:
        return "allow" if score >= high_confidence else "alert"
    return "alert"


# ==========================================================================
# 新建术语决策（方案 §3.2.1；纯函数，返回枚举而非抛异常）
# ==========================================================================


class Decision(str, Enum):
    """新建术语消歧的最终决策（HTTP 映射：created→200 / blocked→409 / unavailable→503）。"""

    CREATED = "created"
    BLOCKED = "blocked"
    SEMANTIC_UNAVAILABLE = "semantic_unavailable"


def decide_create(verdicts: list[RelationVerdict], mode: str = "manual") -> Decision:
    """判定结果 + 消歧方式 → 新建决策（方案 §3.2.1 优先级表）。

    auto 的优先级：硬冲突（conflict/exact_match）→ 降级（degraded）→
    split（independent 且非 allow）→ close_match 高置信 ≥0.8；
    其余（close_match 低置信 / broad / narrow / 无命中 / independent allow）
    一律 created（由上层附 warning）。**degraded 排在冲突之后**：运行时
    embedding 失败不掩盖已拿到的 conflict 判定（P1-F）。

    manual 只做确定性检查（exact/fuzzy），exact 档撞名/别名由
    ``db.create_term`` 唯一性返回 400，故恒为 created（fuzzy 结果作 warning）。

    Args:
        verdicts: ``judge_relation`` 的输出（可为空列表）。
        mode: ``"auto"`` / ``"manual"``；非 auto 一律按 manual 处理。

    Returns:
        :class:`Decision` 枚举。
    """
    if mode != "auto":
        return Decision.CREATED
    if any(verdict.relation in {"conflict", "exact_match"} for verdict in verdicts):
        return Decision.BLOCKED
    if any(verdict.degraded for verdict in verdicts):
        return Decision.SEMANTIC_UNAVAILABLE
    if any(
        verdict.relation == "independent"
        and (verdict.action != "allow" or verdict.tier in {"exact", "fuzzy"})
        for verdict in verdicts
    ):
        # 名字撞档判「不同」：同名是结构性歧义，无论置信都走 409 面板——
        # 放行会撞 create_term 唯一性退化为裸 400；语义档判不同（action=allow）
        # 是结论，放行（上层附判定记录）
        return Decision.BLOCKED
    if any(verdict.relation == "close_match" and verdict.confidence >= _HIGH_CONFIDENCE for verdict in verdicts):
        return Decision.BLOCKED
    return Decision.CREATED


# ==========================================================================
# 关系判定（三档匹配 + LLM 多选终审）
# ==========================================================================


#: 真实模型可能输出常见近义写法/中文标签；归一化到六类枚举。
_RELATION_ALIASES = {
    "exact": "exact_match", "same": "exact_match", "相同": "exact_match",
    "同义": "exact_match", "重复": "exact_match",
    "close": "close_match", "similar": "close_match", "相近": "close_match",
    "近义": "close_match",
    "broad": "broad", "上位": "broad",
    "narrow": "narrow", "下位": "narrow",
    "conflict": "conflict", "矛盾": "conflict", "冲突": "conflict",
    "independent": "independent", "独立": "independent", "不同": "independent",
}


def _normalize_relation(value: Any) -> str:
    """关系标签归一化：英文枚举原样、常见别名/中文标签映射，其余返回空串。"""
    text = str(value or "").strip().lower()
    if text in RELATIONS:
        return text
    return _RELATION_ALIASES.get(text, "")


def _parse_verdict_entry(entry: Any) -> tuple[str, float, str] | None:
    """解析单条判定；非法返回 None（调用方降级 alert）。"""
    if not isinstance(entry, dict):
        return None
    relation = _normalize_relation(entry.get("relation"))
    if relation not in RELATIONS:
        return None
    confidence = entry.get("confidence")
    if isinstance(confidence, bool) or not isinstance(confidence, (int, float)):
        return None
    score = float(confidence)
    if math.isnan(score) or not 0.0 <= score <= 1.0:
        return None
    reason = entry.get("reason")
    return relation, score, str(reason) if reason else ""


def _parse_llm_verdicts(raw: str, expected_ids: list[str]) -> dict[str, tuple[str, float, str] | None]:
    """解析多选终审响应。

    新形态（首选）：``{"verdicts": [{"other_id", "relation", "confidence", "reason"}, ...]}``，
    按 ``other_id`` 对齐；缺失/非法条目记 None → 该条降级 alert。
    兼容旧形态：仅当只有一个待判条目时接受 ``{"relation", "confidence", "reason"}``。
    整体解析失败时所有条目均为 None。
    """
    result: dict[str, tuple[str, float, str] | None] = {other_id: None for other_id in expected_ids}
    if not raw:
        return result
    # 真实 chat 模型即使被要求「只输出 JSON」也常带代码块或前后说明；不做 json_repair：
    # 截断的判定补全出来会被当成有效结论，宁可整批降级 alert
    try:
        payload = validation_feedback.loads(raw, expect="dict", warnings=[], repair=False)
    except validation_feedback.LLMJsonError:
        return result

    verdict_items = payload.get("verdicts")
    if isinstance(verdict_items, list):
        for entry in verdict_items:
            if not isinstance(entry, dict):
                continue
            other_id = str(entry.get("other_id") or "")
            if other_id in result:
                result[other_id] = _parse_verdict_entry(entry)
        return result

    if len(expected_ids) == 1:
        result[expected_ids[0]] = _parse_verdict_entry(payload)
    return result


def _document_evidence(item: dict[str, Any]) -> dict[str, str] | None:
    """文档候选的判定证据（设计 §5「文档通道的 P1 判定证据」）。

    引句是文档候选的「实例证据等价物」——主体限定词（部门/产品/系统）只存在
    于引句中，不进终审输入则在抽取清洗后永久丢失。schema 通道候选（source 无
    ``document_version_id`` / ``evidence_quote``）返回 None，判定输入不变。
    出处上下文（引句外文本）取不到时优雅省略，只保留引句本身。
    """
    source = _asset_source(item)
    quote = source.get("evidence_quote")
    if not source.get("document_version_id") or not isinstance(quote, str) or not quote:
        return None
    evidence = {"evidence_quote": quote}
    context = _evidence_context(source)
    if context:
        evidence["evidence_context"] = context
    return evidence


def _evidence_context(source: dict[str, Any]) -> str:
    """取证据条目 text 中引句 span 之外的段落上下文；定位失败优雅省略（返回空）。

    经 ``documents.get_document`` 取文档版本的证据条目：优先按 ``evidence_id``
    匹配，失配时按候选 ``evidence_span``（文档绝对坐标，见
    ``documents._save_candidates`` 的锚定）与条目 span 的包含关系兜底；再把候选
    span 换算为条目内偏移取引句外文本，span 失真时回退为条目内逐字定位引句。
    引句前后各截 ``_EVIDENCE_CONTEXT_WINDOW`` 字符（工程护栏，非业务阈值）；
    两侧都有时以省略号连接，避免把引句前后两段拼成原文不存在的连续句。
    """
    from . import documents  # 函数级导入：包内互相依赖均走延迟导入，避免加载环

    version_id = source.get("document_version_id")
    if not version_id:
        return ""
    document = documents.get_document(str(version_id))
    entries = document.get("evidence") if isinstance(document, dict) else None
    if not isinstance(entries, list):
        return ""
    span = source.get("evidence_span")
    entry = next(
        (item for item in entries if isinstance(item, dict) and item.get("evidence_id") == source.get("evidence_id")),
        None,
    )
    if entry is None and isinstance(span, dict):
        entry = next((item for item in entries if isinstance(item, dict) and _span_within(span, item)), None)
    if entry is None:
        return ""
    text = str(entry.get("text") or "")
    offsets = _quote_offsets(text, entry, span, str(source.get("evidence_quote") or ""))
    if offsets is None:
        return ""
    start, end = offsets
    before = text[max(0, start - _EVIDENCE_CONTEXT_WINDOW):start]
    after = text[end:end + _EVIDENCE_CONTEXT_WINDOW]
    return f"{before}……{after}" if before and after else before + after


def _span_within(span: dict[str, Any], entry: dict[str, Any]) -> bool:
    """候选 span（文档绝对坐标）是否落在证据条目 span 内。"""
    start, end = span.get("start"), span.get("end")
    entry_start, entry_end = entry.get("start"), entry.get("end")
    return (
        isinstance(start, int) and isinstance(end, int)
        and isinstance(entry_start, int) and isinstance(entry_end, int)
        and entry_start <= start < end <= entry_end
    )


def _quote_offsets(
    text: str, entry: dict[str, Any], span: Any, quote: str
) -> tuple[int, int] | None:
    """把候选 span 换算为条目内的引句偏移；span 失真时回退为条目内逐字定位。

    Returns:
        ``(start, end)`` 条目内偏移；引句无法定位时 None。
    """
    if isinstance(span, dict) and isinstance(entry.get("start"), int):
        start, end = span.get("start"), span.get("end")
        if isinstance(start, int) and isinstance(end, int):
            local_start, local_end = start - entry["start"], end - entry["start"]
            if 0 <= local_start < local_end <= len(text) and text[local_start:local_end] == quote:
                return local_start, local_end
    index = text.find(quote) if quote else -1
    if index >= 0:
        return index, index + len(quote)
    return None


def _describe_asset(item: dict[str, Any]) -> dict[str, Any]:
    """LLM prompt 用的条目摘要（只出判定所需字段）。

    文档候选额外携带 ``document_evidence``（证据引句 + 出处上下文，见
    ``_document_evidence``）；schema 通道候选无该字段，描述形态不变。
    """
    schema = _asset_schema(item)
    scope = item.get("scope")
    described = {
        "name": _asset_name(item),
        "definition": _asset_definition(item),
        "aliases": list(_asset_aliases(item)),
        "schema": {key: schema.get(key) for key in ("table", "column", "column_type") if schema.get(key)},
        "scope": scope if isinstance(scope, dict) else {},
    }
    document_evidence = _document_evidence(item)
    if document_evidence:
        described["document_evidence"] = document_evidence
    return described


def _build_batch_llm_prompt(
    candidate: dict[str, Any],
    pending: list[tuple[str, dict[str, Any], str, str]],
) -> str:
    """构造单候选一次多选终审 prompt（candidate + 全部待判 others）。

    ``pending`` 元素：``(other_id, other, tier, evidence)``。
    """
    return json.dumps(
        {
            "candidate": _describe_asset(candidate),
            "others": [
                {
                    "other_id": other_id,
                    **_describe_asset(other),
                    "match_tier": tier,
                    "instance_evidence": evidence,
                }
                for other_id, other, tier, evidence in pending
            ],
            "relations": list(RELATIONS),
            "output_schema": {
                "verdicts": [
                    {"other_id": "<other_id>", "relation": "<RELATIONS 之一>",
                     "confidence": 0.0,
                     "reason": "<可选：直接陈述判定关系与依据（名称/证据/范围等），不要引用或复述条目的定义原文>"}
                ]
            },
        },
        ensure_ascii=False,
    )


def _split_verdict(
    other_id: str,
    tier: str,
    *,
    candidate: dict[str, Any],
    other: dict[str, Any],
) -> RelationVerdict:
    """实例证据 ``different``：alert + 拆分建议，绝不自动合并。"""
    name = _asset_name(candidate) or _asset_id(candidate)
    other_name = _asset_name(other) or other_id
    if tier == "semantic":
        # 语义档名字未撞，「同名异义」措辞不成立——按实例证据表述
        reason = (
            f"候选「{name}」与既有「{other_name}」实例证据不同"
            "（列类型/采样值不同），语义虽近但非同一概念，不自动合并"
        )
    else:
        reason = (
            f"表业务实体限定：候选「{name}」与既有「{other_name}」同名异义"
            "（实例证据 different），建议拆分并在名称/scope 中限定表业务实体，不自动合并"
        )
    return RelationVerdict(
        other_id=other_id,
        tier=tier,
        relation="independent",
        confidence=1.0,
        action="alert",
        reason=reason,
    )


def _evidence_distinct_verdict(
    other_id: str,
    tier: str,
    *,
    candidate: dict[str, Any],
    other: dict[str, Any],
) -> RelationVerdict:
    """实例证据 ``different``（非 exact 档）：判定为不同，allow 留档不拦评审。

    与 ``_split_verdict`` 的差别：exact 档是真同名异义（同名进召回必须人工
    确认拆分）；fuzzy/semantic 档名字本就不同，实例证据把「不同」钉实——
    再拦评审等于强迫人给机器结论盖章。
    """
    name = _asset_name(candidate) or _asset_id(candidate)
    other_name = _asset_name(other) or other_id
    return RelationVerdict(
        other_id=other_id,
        tier=tier,
        relation="independent",
        confidence=1.0,
        action="allow",
        reason=(
            f"候选「{name}」与既有「{other_name}」实例证据不同"
            "（列类型/采样值不同），判定为不同，不合并"
        ),
    )


def _degraded_verdict(other_id: str, tier: str, evidence: str) -> RelationVerdict:
    """LLM 响应缺失/非法：保守降级 alert，并标记 ``degraded``（新建入口据此 503）。"""
    return RelationVerdict(
        other_id=other_id,
        tier=tier,
        relation="independent",
        confidence=0.0,
        action="alert",
        reason="LLM 终审不可用或输出不符合契约，保守降级为 alert（实例证据：" + evidence + "）",
        degraded=True,
    )


def _semantic_degraded_verdict() -> RelationVerdict:
    """语义档 strict 运行时失败：合成一条 degraded verdict（不向上抛）。

    ``other_id`` 为空——它不对应任何既有条目，只表达「本次无法完成语义判定」；
    ``decide_create`` 先看硬冲突再消费 ``degraded``，故冲突仍优先生效（409）。
    """
    return RelationVerdict(
        other_id="",
        tier="semantic",
        relation="independent",
        confidence=0.0,
        action="alert",
        reason="embedding_unavailable",
        degraded=True,
    )


def _deterministic_verdict(
    other_id: str,
    tier: str,
    *,
    candidate: dict[str, Any],
    other: dict[str, Any],
) -> RelationVerdict:
    """manual 确定性档（exact/fuzzy，零 embedding/LLM）。

    - exact 档（名称/别名归一化相等）不参与决策，唯一性由 ``db.create_term``
      返回 400；仍产出判定供上层展示。
    - fuzzy 档按定义是否归一化相等定关系：相等 → ``exact_match``，
      不同 → ``close_match``（manual 两者都只作 warning）。
    """
    if tier == "fuzzy":
        same_definition = _normalize(_asset_definition(candidate)) == _normalize(_asset_definition(other))
        relation = "exact_match" if same_definition else "close_match"
        reason = f"确定性模糊命中（{tier}），定义{'相等' if same_definition else '不同'}"
        action = "allow" if relation == "exact_match" else "alert"
    else:
        relation = "exact_match"
        reason = "确定性精确命中（名称/别名归一化相等，唯一性由术语库校验）"
        action = "allow"
    return RelationVerdict(
        other_id=other_id,
        tier=tier,
        relation=relation,
        confidence=1.0,
        action=action,
        reason=reason,
    )


def _verdict_from_relation(
    other_id: str,
    tier: str,
    *,
    relation: str,
    confidence: float,
    reason: str,
    evidence: str,
) -> RelationVerdict:
    """合法判定 → 动作；分层判据是「要不要人拍板」，不是「是否相似」。

    - 语义档判「不同」（independent 且名字未撞）：是结论而非歧义 → ``allow``，
      结论随 ``conflict_verdicts`` 留档可审计。机器已有结论再拦评审等于强迫人
      盖章；错 allow 的代价是多一条可后续合并的候选，远低于逐条盖章的摩擦。
    - 名字已撞（exact/fuzzy 档）判「不同」且置信不足：同名 + 语义拿不准 =
      真歧义 → ``alert`` 留审（``decide_create`` split 行 / 评审拆分建议消费）。
    - 其余低置信（< ``_HIGH_CONFIDENCE``）：输出可信度不足，宁保守 ``alert``。
    """
    action = relation_action(relation, confidence)
    if relation == "independent" and tier == "semantic":
        # 名字未撞判「不同」= 结论而非歧义：任意置信放行留档，不拦评审。
        # exact/fuzzy 档不做此放行：同名是结构性歧义，「新建」入口由
        # ``decide_create`` 按档收口（409 面板），自动发布路径另有同名门禁
        # 先行——限定名前缀的 fuzzy 巧合命中不应拦停自动发布。
        action = "allow"
    elif confidence < _HIGH_CONFIDENCE:
        action = "alert"
    return RelationVerdict(
        other_id=other_id,
        tier=tier,
        relation=relation,
        confidence=confidence,
        action=action,
        reason=reason or f"LLM 判定 {relation}（实例证据：{evidence}）",
    )


def _call_llm_batch(
    candidate: dict[str, Any],
    pending: list[tuple[str, dict[str, Any], str, str]],
) -> str:
    """单候选一次多选终审（``_call_llm`` 每候选至多 1 次）。"""
    prompt = _build_batch_llm_prompt(candidate, pending)
    with _STATS_LOCK:
        _STATS["llm_calls"] += 1
    try:
        return _call_llm(prompt)
    except Exception as exc:  # noqa: BLE001 —— LLM 不可用按契约降级
        logger.warning("[conflict_judge] llm call failed: %s: %s", type(exc).__name__, exc)
        return ""


def judge_relation(
    candidate: dict[str, Any],
    others: list[dict[str, Any]],
    *,
    samples: dict[str, list[str]] | None = None,
    others_samples: dict[str, dict[str, list[str]]] | None = None,
    deterministic_only: bool = False,
    semantic_required: bool = False,
) -> list[RelationVerdict]:
    """对候选与既有条目做三档匹配 + 六类关系判定（LLM 多选终审）。

    判定顺序（方案 §3.3 第 3 条）：先实例证据（零 LLM）——明确 ``different``
    直接 alert（附拆分建议，不自动合并）；``same``/``uncertain`` 进入 LLM 终审。

    新建术语消歧（方案 §3.2.1）的两个开关：
    - ``deterministic_only=True``（manual）：只跑 exact/fuzzy 确定性档，
      跳过 semantic 与 LLM；fuzzy 按定义相等与否给 ``exact_match`` /
      ``close_match``，exact 档交 ``db.create_term`` 唯一性（400）。
    - ``semantic_required=True``（auto）：语义档用 strict 形式
      （``semantic_matches(..., strict=True)``），**内部捕获所有异常**转合成
      degraded verdict（不向上抛、不 early return），已收集的 exact/fuzzy
      pending 继续走 LLM，使硬冲突仍优先于降级。
    - 默认路径（两者均 False）调用形式与行为保持不变
      （``semantic_matches(candidate, remaining)``，不传 ``strict``）。

    Args:
        candidate: 候选条目（含 title/content/scope/source）。
        others: 既有条目列表。
        samples: 候选侧采样值（列名 → 值列表）。
        others_samples: 既有条目侧采样值（other_id → {列名: 值列表}）；
            缺省时读取条目 ``source.samples``。
        deterministic_only: 只做 exact/fuzzy 确定性判定（manual 消歧）。
        semantic_required: 语义档不可用时产出 degraded verdict 而非静默跳过。

    LLM 调用边界为模块内 ``_call_llm(prompt) -> str``，
    测试通过 ``monkeypatch.setattr(conflict_judge, "_call_llm", ...)`` 注入
    确定性响应。

    **LLM 输出契约（M3 锁定）**：单候选的**全部**待判条目合并为一次
    ``_call_llm``（每候选至多 1 次；无命中/全部 different 时为 0 次）。
    - 新形态：``{"verdicts": [{"other_id": ..., "relation": <RELATIONS 之一>,
      "confidence": 0.0..1.0, "reason": "<可选>"}, ...]}``；
    - 兼容旧形态：仅当只有一个待判条目时接受
      ``{"relation": ..., "confidence": ..., "reason": "<可选>"}``；
    - 缺失/非法/低置信（< 0.8）→ ``alert``（宁保守）。

    Returns:
        每个命中既有条目的 ``RelationVerdict``（同一 other_id 只出一条）。
    """
    candidate_name = _asset_name(candidate)
    candidate_aliases = _asset_aliases(candidate)
    candidate_schema = _asset_schema(candidate)
    candidate_samples = samples if samples is not None else _asset_samples(candidate)

    # 档位 1/2：确定性命中（exact/fuzzy）
    hits: dict[str, tuple[dict[str, Any], str]] = {}
    for other in others:
        other_id = _asset_id(other)
        if not other_id:
            continue
        tier = match_tier(
            candidate_name,
            _asset_name(other),
            aliases_a=candidate_aliases,
            aliases_b=_asset_aliases(other),
        )
        if tier is not None:
            hits[other_id] = (other, tier)

    # manual 消歧：只跑确定性档，不触达 embedding / LLM。
    if deterministic_only:
        return [
            _deterministic_verdict(other_id, tier, candidate=candidate, other=other)
            for other_id, (other, tier) in hits.items()
        ]

    # 档位 3：未确定性命中的条目才走向量近邻（成本从低到高）
    verdicts: list[RelationVerdict] = []
    remaining = [other for other in others if _asset_id(other) not in hits]
    if remaining:
        by_id = {_asset_id(other): other for other in remaining}
        if semantic_required:
            try:
                semantic_hits = semantic_matches(candidate, remaining, strict=True)
            except Exception as exc:  # noqa: BLE001 —— strict 失败转合成 degraded verdict
                logger.warning(
                    "[conflict_judge] semantic tier unavailable: %s: %s", type(exc).__name__, exc
                )
                semantic_hits = []
                verdicts.append(_semantic_degraded_verdict())
        else:
            # P1-E：默认路径调用形式不变（不得传 strict——既有桩签名不接受）。
            try:
                semantic_hits = semantic_matches(candidate, remaining)
            except Exception as exc:  # noqa: BLE001 —— 语义档失败按空候选降级
                logger.warning("[conflict_judge] semantic tier failed: %s: %s", type(exc).__name__, exc)
                semantic_hits = []
        for hit in semantic_hits:
            other_id = str(hit.get("other_id") or "")
            other = by_id.get(other_id)
            if other is not None and other_id not in hits:
                hits[other_id] = (other, "semantic")

    pending: list[tuple[str, dict[str, Any], str, str]] = []
    for other_id, (other, tier) in hits.items():
        other_samples = None
        if others_samples and other_id in others_samples:
            other_samples = others_samples[other_id]
        else:
            other_samples = _asset_samples(other)

        evidence = judge_instance_evidence(
            candidate_schema,
            _asset_schema(other),
            candidate_samples,
            other_samples,
        )
        if evidence == "different":
            if tier == "exact":
                # 真同名异义：alert + 拆分建议留人工（同名进召回必须人工确认拆分），
                # 不进入 LLM 终审。
                verdicts.append(_split_verdict(other_id, tier, candidate=candidate, other=other))
            else:
                # 近形/语义命中但实例证据明确不同（限定名前缀的 fuzzy 巧合、跨表
                # 近形列）：机器已下结论——判定为不同，allow 留档不拦评审。
                verdicts.append(_evidence_distinct_verdict(other_id, tier, candidate=candidate, other=other))
        else:
            pending.append((other_id, other, tier, evidence))

    if pending:
        # 多选终审：同一候选的全部待判条目合并为一次 LLM 调用。
        parsed = _parse_llm_verdicts(_call_llm_batch(candidate, pending), [item[0] for item in pending])
        for other_id, _other, tier, evidence in pending:
            entry = parsed.get(other_id)
            if entry is None:
                verdicts.append(_degraded_verdict(other_id, tier, evidence))
            else:
                relation, confidence, reason = entry
                verdicts.append(_verdict_from_relation(
                    other_id, tier,
                    relation=relation,
                    confidence=confidence,
                    reason=reason,
                    evidence=evidence,
                ))
    return verdicts


# ==========================================================================
# 发布门禁统一入口（判定；动作落地属 T7）
# ==========================================================================


def _scope_disjoint(scope: dict[str, Any], other_scope: dict[str, Any]) -> bool:
    """来源/场景显式互斥时跳过候选（与 ``store.conflicts`` 同口径）。"""
    for key in ("source_ids", "scenarios"):
        left = scope.get(key)
        right = other_scope.get(key)
        if left and right and not set(left) & set(right):
            return True
    return False


def _existing_others(asset: dict[str, Any]) -> list[dict[str, Any]]:
    """收集同类型既有知识资产 + （术语时）glossary 权威术语。

    已发布术语同时存在知识资产与 glossary 投影（``term_knowledge_<asset_id>``，
    见 ``publication.publish_authority_asset``），是同一逻辑条目的两种表达。
    术语候选的判定以 glossary 投影为准（召回与对齐的权威面，且携带别名），
    有活跃投影的知识资产不再作为独立判定对象——否则同一既有条目产出两份
    verdict、两条重复的对齐建议。对齐发布（``alignment_ref`` 指向活跃术语）
    的候选同理：内容已并入目标术语，由该术语代表判定。
    """
    asset_id = _asset_id(asset)
    asset_type = asset.get("asset_type")
    scope = asset.get("scope")
    scope = scope if isinstance(scope, dict) else {}

    others: list[dict[str, Any]] = []
    try:
        from . import store as knowledge_store

        for other in knowledge_store.list_assets():
            if not other or other.get("asset_id") == asset_id:
                continue
            if other.get("status") == "retired":
                continue
            if asset_type and other.get("asset_type") and other.get("asset_type") != asset_type:
                continue
            other_scope = other.get("scope")
            other_scope = other_scope if isinstance(other_scope, dict) else {}
            if _scope_disjoint(scope, other_scope):
                continue
            others.append(other)
    except Exception as exc:  # noqa: BLE001 —— 元库不可用时仍允许基于术语判定
        logger.warning("[conflict_judge] list knowledge assets failed: %s: %s", type(exc).__name__, exc)

    if asset_type == "term":
        try:
            from ..glossary import db as glossary_db

            terms = glossary_db.list_terms(status="active")
        except Exception as exc:  # noqa: BLE001 —— 术语库不可用时降级为空
            logger.warning("[conflict_judge] list glossary terms failed: %s: %s", type(exc).__name__, exc)
        else:
            projected = {str(term.get("term_id") or "") for term in terms}
            others = [
                other for other in others
                if f"term_knowledge_{_asset_id(other)}" not in projected
                and str((other.get("source") or {}).get("alignment_ref") or "").removeprefix("term:")
                not in projected
            ]
            others.extend(terms)
    return others


def evaluate(asset: dict[str, Any]) -> list[RelationVerdict]:
    """发布门禁统一入口（自动与人工两条发布路径共用）。

    兼容策略：不改 ``store.conflicts()`` 原签名与行为（回归 R1）；
    本函数是 M3 的新入口，M2 的 scope 投影作为判定输入。

    **本任务只做判定**：返回判定结果供发布链路（T7）按动作分流。

    动作落地的数据契约（M3 锁定，T7 生效）：
    - ``allow``（对齐/合并）：候选 ``source["alignment_ref"] = "term:<id>"``，
      候选别名并入 ``source["synonyms"]``（仅记录，生效属 M6）；
    - ``alert`` / ``block``：候选 ``source["alignment_suggestion"]`` =
      ``[{"other_id", "relation", "confidence", "action", "reason"}, ...]``；
    - 人工发布覆盖时显式确认沿用 ``source["alignment_decision"]``
      （``create_new_term`` / ``alignment_ref``），并写审计事件
      （payload 必含 ``alignment_suggestion``）。

    Args:
        asset: 候选资产（读取 title/content/scope/source）。

    Returns:
        候选与既有条目的 ``RelationVerdict`` 列表。
    """
    if not isinstance(asset, dict):
        return []
    return judge_relation(asset, _existing_others(asset))


# ==========================================================================
# 可观测计数
# ==========================================================================


def observation_stats() -> dict[str, int]:
    """判定链路的可观测计数（Gate 2 的降级路径指标，方案 §2.3）。

    Returns:
        ``{"evidence_checks": int, "downgraded": int, "llm_calls": int}``——
        实例证据检查次数、降级为 uncertain 的次数、LLM 终审调用次数。
    """
    with _STATS_LOCK:
        return dict(_STATS)


# ==========================================================================
# LLM 调用边界（测试打桩点）
# ==========================================================================


def conflict_llm_timeout_seconds() -> int:
    """判定器单次 LLM 超时（秒）：env ``KNOWLEDGE_CONFLICT_LLM_TIMEOUT_S``，默认 180。

    推理模型冷启动/排队时 60s 会返回空并降级 alert（真实模型冒烟实测），
    取与派生通道更接近的默认值；非法/越界回退 180（clamp 30..1800）。
    """
    try:
        value = int(os.environ.get("KNOWLEDGE_CONFLICT_LLM_TIMEOUT_S", "180"))
    except (TypeError, ValueError):
        return 180
    return min(1800, max(30, value))


def _call_llm(prompt: str) -> str:
    """LLM 调用边界（测试打桩点）。

    复用 ``metrics.llm`` 的同步通道；未配置/失败返回空串（由调用方按
    「解析失败 → alert」契约降级）。
    """
    try:
        from ..metrics.llm import call_llm_sync

        return call_llm_sync(
            _LLM_SYSTEM_PROMPT, prompt,
            temperature=0.0, timeout_s=conflict_llm_timeout_seconds(),
        )
    except Exception as exc:  # noqa: BLE001 —— 降级契约：永不抛
        logger.warning("[conflict_judge] llm boundary failed: %s: %s", type(exc).__name__, exc)
        return ""
