# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""L1 落库判定：文档候选落库即判定一次，结果随候选 source 缓存。

设计文档 ``knowledge-document-upload-ambiguity-design.md`` §4-L1：文档候选落库后
立即执行已验证的 conflict_judge 三档流水线，判定明细（``conflict_verdicts``，每条
携带 ``judged_revision`` = 判定时的候选 revision）与评审建议（alert/block 子集）
经 ``store.merge_candidate_source`` 合并进候选 source——不推进 revision（缓存与
内容版本对齐）。落库、编辑重判、发布复用共用本模块：

- ``judge_landed``：抽取落库钩子（幂等——已带判定缓存的候选跳过）；
- ``refresh_verdicts``：编辑重判的唯一写回入口（update_candidate 内容变更后调用）；
  判定命中同伴候选时作废其身上的空判定缓存（概念组完整性，见
  ``_invalidate_empty_peer_caches``）；
- 发布路径 ``publication._cached_verdicts`` 校验 ``judged_revision`` 与当前
  revision 一致，一致复用、失配重跑 evaluate——每个内容版本恰好一次 LLM 终审。

本期边界：term 候选全量判定；rule / mapping 的判定语义单列（设计 §5：仅 conflict
检测），不进入本管道。判定失败被隔离为跳过留评审（WARNING 日志），不阻断抽取
与编辑流程。
"""
from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)


def _verdicts_payload(asset: dict[str, Any], verdicts: list[Any]) -> list[dict[str, Any]]:
    """判定结果序列化：六字段 + ``judged_revision``（判定时的候选 revision）。"""
    revision = int(asset.get("revision") or 1)
    entries = [
        {
            "other_id": verdict.other_id,
            "tier": verdict.tier,
            "relation": verdict.relation,
            "confidence": verdict.confidence,
            "action": verdict.action,
            "reason": verdict.reason,
            "judged_revision": revision,
        }
        for verdict in verdicts
    ]
    return entries


def _suggestions_payload(verdicts: list[Any]) -> list[dict[str, Any]]:
    """alert/block 评审建议（六字段，无 judged_revision——与既有评审通道契约一致）。"""
    return [
        {
            "other_id": verdict.other_id,
            "relation": verdict.relation,
            "confidence": verdict.confidence,
            "action": verdict.action,
            "reason": verdict.reason,
        }
        for verdict in verdicts
        if verdict.action in {"alert", "block"}
    ]


def _merged_suggestions(asset: dict[str, Any], verdicts: list[Any]) -> list[dict[str, Any]]:
    """合并本次判定建议与既有来源独立的建议（如 L0 别名冲突提案的建议）。

    判定建议按本次 verdicts 重算；既有建议中 other_id 未被本次 verdicts 覆盖的
    条目保留——别名冲突等信号与判定来源独立，不因判定覆写而丢失（A10 的评审
    可见性依赖此语义）。被覆盖的条目以新鲜判定为准：同一对方条目的最新判定
    替代旧建议，编辑重判不在 alignment_suggestion 里累积旧档。

    注意：内容编辑会先清空 alignment_suggestion（update_candidate 的失效语义），
    重判后别名冲突建议随之清空——别名提案本体（alias_proposals）仍在 source
    中可评审，其冲突裁决走评审采纳动作。
    """
    fresh = _suggestions_payload(verdicts)
    covered = {str(item.get("other_id") or "") for item in fresh}
    kept = [
        item
        for item in (asset.get("source") or {}).get("alignment_suggestion") or []
        if isinstance(item, dict) and str(item.get("other_id") or "") not in covered
    ]
    return fresh + kept


def _invalidate_empty_peer_caches(verdicts: list[Any]) -> None:
    """作废判定命中的同伴候选身上的空判定缓存（概念组完整性，设计 §4-L1）。

    时序缺口：同伴候选先落库判定时无同伴 → 缓存空列表（合法「已判定无命中」）；
    本候选后落库判定出与同伴同义重复 → 结果只落在本候选 source 上，同伴仍挂着
    过期空缓存——评审卡无信号、发布复用空缓存看不见本候选。作废让同伴回到未
    判定态：发布路径 ``_cached_verdicts`` 缺缓存即重跑 evaluate，届时可见同伴。

    平衡依据（概念组完整性 vs 每内容版本一次终审）：作废只针对空缓存这一形态；
    已有真实判定（非空列表）的候选与 glossary 术语 id（``store.get_asset`` 不命中）
    一律不动——真实判定是终审契约产物，永不因他人的判定被删除。作废走 CAS
    （expected_revision = 同伴当前 revision），失败静默跳过，不影响主流程。

    作废只清判定缓存（``conflict_verdicts``），不删建议键（``alignment_suggestion``）：
    建议通道可能携带 L0 别名冲突建议（tier=alias，只存在于建议通道、alias_proposals
    无本体），删除即信号永久丢失、发布并入会静默跳过冲突提案。同伴重判写回走
    ``_merged_suggestions``——未被新鲜判定覆盖的既有建议自动保留，保留不累积旧档。
    """
    from . import store

    for other_id in dict.fromkeys(str(verdict.other_id or "") for verdict in verdicts):
        if not other_id:
            continue
        try:
            peer = store.get_asset(other_id)
            if not peer or peer.get("status") != "candidate" or peer.get("asset_type") != "term":
                continue
            if (peer.get("source") or {}).get("conflict_verdicts") != []:
                continue
            store.merge_candidate_source(
                other_id,
                {"conflict_verdicts": None},
                expected_revision=int(peer.get("revision") or 1),
            )
        except Exception as exc:  # noqa: BLE001 — 作废失败不影响落库/编辑主流程
            logger.warning("作废同伴空判定缓存失败 %s: %s: %s", other_id, type(exc).__name__, exc)


def refresh_verdicts(asset: dict[str, Any]) -> dict[str, Any] | None:
    """对候选当前内容执行一次判定并写回缓存（不推进 revision）。

    「编辑后重判」流程的唯一写回入口（``store.update_candidate`` 内容变更后调用）：
    以读取时的 revision 做 CAS 合并；并发编辑返回 None（留评审，不强行覆盖）。
    判定失败被隔离——候选保持原状，调用方（抽取/编辑流程）不中断。

    Args:
        asset: 候选资产 dict（读取时快照，revision 与内容一致）。

    Returns:
        更新后的资产 dict；判定失败或并发编辑返回 None。
    """
    from . import lifecycle, store

    try:
        from . import conflict_judge

        verdicts = conflict_judge.evaluate(asset)
    except lifecycle.Superseded:
        raise
    except Exception as exc:  # noqa: BLE001 — 判定失败留评审，不破坏落库/编辑链路
        logger.warning(
            "落库判定失败 %s: %s: %s", asset.get("asset_id"), type(exc).__name__, exc
        )
        return None
    # 判定命中同伴候选时，作废同伴身上的过期空缓存（概念组完整性；失败静默跳过，
    # 不影响本候选的判定写回）。同伴的空缓存源自「先落库时无同伴」的时序缺口。
    _invalidate_empty_peer_caches(verdicts)
    fields = {
        "conflict_verdicts": _verdicts_payload(asset, verdicts),
        "alignment_suggestion": _merged_suggestions(asset, verdicts),
    }
    return store.merge_candidate_source(
        asset["asset_id"], fields, expected_revision=int(asset.get("revision") or 1)
    )


def judge_landed(asset_ids: list[str]) -> list[str]:
    """落库即判定：对本批落库的 term 候选逐条判定并缓存（幂等）。

    已带 ``conflict_verdicts`` 键的候选跳过（空列表也是合法的「已判定无命中」
    缓存）——同 run 内的去重命中与此前已判定的候选不重判，保证每个内容版本
    恰好一次 LLM 终审（R3 成本约束）。

    Args:
        asset_ids: 本批落库候选的 asset_id 列表（新建与去重命中混合）。

    Returns:
        本次新完成判定的 asset_id 列表。
    """
    from . import store

    judged: list[str] = []
    for asset_id in asset_ids:
        asset = store.get_asset(asset_id)
        if not asset or asset["status"] != "candidate" or asset.get("asset_type") != "term":
            continue
        if "conflict_verdicts" in (asset.get("source") or {}):
            continue
        if refresh_verdicts(asset) is not None:
            judged.append(asset_id)
    return judged
