# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""HTTP API for business knowledge candidates, approvals and published assets."""

from __future__ import annotations

import json
import re
from urllib.parse import unquote

from dataswarm.knowledge.engine.common import workspace_context
from ..access.connectors.errors import (
    CapabilityUnsupportedError,
    QueryValidationError,
    SourceDisabledError,
    SourceNotFoundError,
)
from .extraction_admission import AdmissionRequired

from . import store
from .document_cleaning import DocumentQualityError
from .schema_candidates import is_l1_template

_PREFIX = "/api/dataagent/knowledge"

# 分组连边口径：同义判定链只在 exact/close/conflict + alert/block 上连组——
# narrow/broad 上下位在候选自己卡上裁决，independent/allow 无需含义选择
_GROUP_RELATIONS = {"exact_match", "close_match", "conflict"}
_GROUP_ACTIONS = {"alert", "block"}
# 评审阶段状态：分组连边与待决策筛选只看未完成决策的条目
_REVIEW_STATUSES = {"candidate", "approved"}
# 待决策口径 c 的适用范围键（全空且未声明 workspace_wide = 无可生效目标）
_PENDING_SCOPE_KEYS = (
    "metric_keys",
    "term_ids",
    "entity_ids",
    "column_ids",
    "table_ids",
    "dimensions",
    "scenarios",
)


def _resolve_other(other_id: str) -> tuple[str, str, bool, str, dict | None, str]:
    """解析既有条目的展示身份、可对齐目标与原始对象。

    知识资产 id 不向界面暴露；对齐目标只认 glossary 权威（对齐决策
    ``alignment_ref = "term:<id>"``）。

    Returns:
        ``(other_name, other_definition, alignable, align_target, other_item,
        other_status)``——
        glossary 术语或已发布资产的活跃投影（``term_knowledge_<asset_id>``）
        可对齐，``align_target`` 为术语 id；无投影的资产候选只可展示；
        解析不到全部留空。``other_item`` 是对方的原始字典（资产或术语），
        供结构对比提取；解析不到为 None。``other_status`` 是对方的实时状态
        （资产取发布状态，术语取 active/disabled，解析不到留空）——判定说明
        行引用的对方条目可能已退役，评审据此知道判定是否还有约束力。
    """
    if not other_id:
        return "", "", False, "", None, ""
    other = store.get_asset(other_id)
    if other:
        alignable = False
        align_target = ""
        projection = f"term_knowledge_{other_id}"
        try:
            from ..glossary import db as glossary_db

            term = glossary_db.get_term(projection)
            if term and str(term.get("status") or "active") == "active":
                alignable = True
                align_target = projection
        except Exception:  # noqa: BLE001 — 术语库不可用时不可对齐，不阻断列表
            pass
        return (
            str(other.get("title") or ""),
            str(other.get("content") or ""),
            alignable,
            align_target,
            other,
            str(other.get("status") or ""),
        )
    try:
        from ..glossary import db as glossary_db

        term = glossary_db.get_term(other_id)
    except Exception:  # noqa: BLE001 — 术语库不可用时留空，不阻断列表
        term = None
    if term:
        active = str(term.get("status") or "active") == "active"
        return (
            str(term.get("name") or ""),
            str(term.get("definition") or ""),
            active,
            other_id if active else "",
            term,
            str(term.get("status") or "active"),
        )
    return "", "", False, "", None, ""


def _table_samples(table: str, samples_by_table: dict[str, dict[str, list[str]]], business_ref: str) -> dict:
    """按表实时采样业务库列值（评审展示面兜底），结果进共享缓存按页去重。

    画像/落库样例缺失时，评审页仍需展示取值才能支撑业务判断——按表 LIMIT
    采样一次（毫秒级）；失败静默降级为空，不阻断评审列表。
    """
    if table in samples_by_table:
        return samples_by_table[table]
    sampled: dict[str, list[str]] = {}
    if business_ref and table:
        try:
            from .schema_enrichment import _sample_rows

            sampled = _sample_rows(business_ref, table) or {}
        except Exception:  # noqa: BLE001 —— 采样不可用不影响列表其余部分
            sampled = {}
    samples_by_table[table] = sampled
    return sampled


def _column_structure(
    item: dict | None,
    samples_by_table: dict[str, dict[str, list[str]]] | None = None,
    business_ref: str = "",
) -> dict | None:
    """提取条目的列结构面（限定名/类型/采样值），供评审对比视图。

    schema 派生资产带 ``source.schema`` + ``source.samples``；glossary 术语只有
    ``scope.column_ids``（解析为「表.列」），样例反查其来源资产
    （``term_knowledge_<asset_id>``，发布投影不搬运采样值）。落库样例缺失时
    回退实时采样（``_table_samples``，按表缓存）。无任何结构信息返回 None。
    """
    if not isinstance(item, dict):
        return None
    term_id = str(item.get("term_id") or "")
    if term_id.startswith("term_knowledge_"):
        asset = store.get_asset(term_id.removeprefix("term_knowledge_"))
        if asset:
            item = asset
    source = item.get("source")
    source = source if isinstance(source, dict) else {}
    schema = source.get("schema")
    schema = schema if isinstance(schema, dict) else {}
    qualified = ""
    if schema.get("table") and schema.get("column"):
        qualified = f"{schema['table']}.{schema['column']}"
    samples: list[str] = []
    table = str(schema.get("table") or "")
    if not qualified:
        scope = item.get("scope")
        columns = scope.get("column_ids") if isinstance(scope, dict) else None
        if isinstance(columns, (list, tuple)) and columns:
            from ..glossary import recall

            qualified = recall.human_qualified_name(str(columns[0]))
    # 表名优先取 schema；反查失败（如对方是跨工作空间的术语投影）时从
    # qualified 前段恢复——实时采样只依赖「表名 + 业务库连接」，不该因
    # 资产反查失败而整个丢失样例
    if not table and qualified and "." in qualified:
        table = qualified.split(".", 1)[0]
    raw = source.get("samples") or item.get("samples")
    if not isinstance(raw, dict) and table:
        raw = _table_samples(table, samples_by_table or {}, business_ref)
    if isinstance(raw, dict):
        column = str(schema.get("column") or "")
        if not column and qualified and "." in qualified:
            column = qualified.rsplit(".", 1)[1]  # 限定名尾段即列名（反查失败时恢复）
        values = raw.get(column)
        if not isinstance(values, (list, tuple)) and len(raw) == 1:
            values = next(iter(raw.values()))
        if isinstance(values, (list, tuple)):
            samples = [str(value) for value in values[:3]]
    if not qualified:
        return None
    return {
        "qualified": qualified,
        "column_type": str(schema.get("column_type") or ""),
        "samples": samples,
    }


def _alignment_view(
    asset: dict,
    samples_by_table: dict[str, dict[str, list[str]]] | None = None,
    business_ref: str = "",
) -> list[dict]:
    """把 ``source.alignment_suggestion`` 投影为评审视图：解析对方条目，标记可对齐目标。

    ``other_id`` 只在对方存在权威对齐面时下发术语 id（见 ``_resolve_other``），
    ``alignable`` 标记前端能否渲染「对齐到该条目」选项，``other_name`` /
    ``other_definition`` 供评审比对口径，``other_status`` 标注对方实时状态
    （对方已退役时判定说明行已无约束力）。``degraded`` 透传：判定不可用的条目
    不可对齐，前端按单独文案展示。历史数据可能对同一逻辑条目存了资产 + 投影
    两份建议，解析后指向同一可对齐目标的收敛为一条。判定文本 ``reason`` 属于
    呈现层：判定器输出的内部条目 id（``bk_*`` / ``term_knowledge_*``）替换为
    对方条目名——原始判定随 ``conflict_verdicts`` 留档，清洗只发生在展示投影。
    """
    raw = (asset.get("source") or {}).get("alignment_suggestion")
    if not isinstance(raw, list):
        return []
    resolved: list[tuple[dict, str, str, bool, str, dict | None, str]] = []
    id_names: dict[str, str] = {}
    for item in raw:
        if not isinstance(item, dict):
            continue
        other_id = str(item.get("other_id") or "")
        other_name, other_definition, alignable, align_target, other_item, other_status = _resolve_other(other_id)
        resolved.append((item, other_name, other_definition, alignable, align_target, other_item, other_status))
        if other_id and other_name:
            id_names[other_id] = other_name
            if other_id.startswith("term_knowledge_"):
                # 投影形态建议的判定文本可能引用资产形态 id（term_knowledge_<asset_id>
                # 与 <asset_id> 同指一条目），两种形态都登记替换
                stripped = other_id.removeprefix("term_knowledge_")
                if stripped:
                    id_names[stripped] = other_name
    view: list[dict] = []
    seen_targets: set[str] = set()
    for item, other_name, other_definition, alignable, align_target, other_item, other_status in resolved:
        if alignable and align_target in seen_targets:
            continue  # 同一可对齐目标的重复建议（历史数据的资产/投影双份，relation 可能不同）收敛为一条
        if alignable:
            seen_targets.add(align_target)
        reason = str(item.get("reason") or "")
        for raw_id, display in sorted(id_names.items(), key=lambda kv: len(kv[0]), reverse=True):
            if raw_id and raw_id in reason:
                # lambda repl：display 含反斜杠序列时不会被解释为组引用；连同 id 两侧
                # 空白一起替换（LLM 输出常按西文习惯留空格）；长 id 优先，防前缀截断
                reason = re.sub(r"\s*" + re.escape(raw_id) + r"\s*", lambda _m, d=display: f"「{d}」", reason)
        view.append(
            {
                "relation": str(item.get("relation") or ""),
                "action": str(item.get("action") or ""),
                "confidence": item.get("confidence"),
                "tier": str(item.get("tier") or ""),
                "reason": reason,
                "degraded": bool(item.get("degraded", False)),
                "other_id": align_target,
                "other_name": other_name,
                "other_definition": other_definition,
                "other_status": other_status,
                "alignable": alignable,
                # 字段级结构对比只带对方侧；候选侧结构对每条建议都相同，
                # 由 asset 级 candidate_structure 组级下发一次，不逐条重复
                "comparison": {"other": _column_structure(other_item, samples_by_table, business_ref)},
            }
        )
    return view


def _verdict_entries(asset: dict) -> list[dict]:
    """候选判定链原始条目（``conflict_verdicts`` ∪ ``alignment_suggestion``）。"""
    source = asset.get("source")
    source = source if isinstance(source, dict) else {}
    entries: list[dict] = []
    for key in ("conflict_verdicts", "alignment_suggestion"):
        raw = source.get(key)
        if isinstance(raw, list):
            entries.extend(item for item in raw if isinstance(item, dict))
    return entries


def _clarify_done(asset: dict) -> bool:
    """候选是否已完成前置决策（前端各流程完成时写入 ``source.clarify_done``）。"""
    source = asset.get("source")
    return isinstance(source, dict) and bool(source.get("clarify_done"))


def _review_stage_name_peer(entry: dict) -> bool:
    """同名冲突条目的对方是否处于评审阶段（candidate / approved）。

    只服务 ``document_definition_conflict``（知识资产同名 peer，条目带
    asset_id）：peer 经 ``store.get_asset`` 查实时 status——新评审阶段 peer
    落库后冲突重新成立的原语义保留。
    """
    peer = store.get_asset(str(entry.get("asset_id") or ""))
    return peer is not None and str(peer.get("status") or "") in _REVIEW_STATUSES


def _is_resolution_pending(asset: dict, index: store.ConflictIndex | None = None) -> bool:
    """候选是否有未完成的前置流程（待决策，按活跃状态实时计算）。

    只看评审阶段的条目（candidate / approved；published / retired 已完成决策），
    判定链：``pending = a OR (NOT clarify_done AND (a' OR b OR c))``——
    a. 同名冲突存在评审阶段的 peer，始终覆盖 ``clarify_done``：新评审阶段 peer
       落库后冲突重新成立，条目应回到待澄清；
    a'. 同名冲突对方全为非评审阶段（已发布）：决策未完成即待澄清——前端单卡
       统一确认段（确认两个并存/放弃新词条）定裁写 ``clarify_done`` 后出列，
       与 b/c 同门，不存在恒 pending 死锁；
    b. 判定链存在未调和的 alert/block 且对方条目仍活跃（``store._verdict_blocks``：
       含双向调和——对方同 relation 的更高置信 allow 判定不阻塞）；
    c. rule/mapping 候选七类适用范围键全空且未声明 workspace_wide（无可生效目标）。

    a'/b/c 在候选携带决策完成标记（``source.clarify_done``）后不再命中：
    narrow/broad 是真关系判定，改写定义后重判结果不变，标记代表评审已对该
    情形做出选择；是否清除/续写标记由前端各流程负责。
    existing_term_conflict / existing_metric_requires_alignment 不进 a/a' 分支
    （术语/指标侧无反向 verdict 可调和，定裁流程只写 clarify_done），同名发布
    门禁（conflicts + resolution）照常在发布时承担拦截。

    Args:
        asset: 待判定的候选（评审阶段外的条目直接 False）。
        index: 一次请求内复用的同名比对素材；None 时 ``store.conflicts`` 自行现查。
    """
    if str(asset.get("status") or "") not in _REVIEW_STATUSES:
        return False
    name_conflicts = [
        entry for entry in store.conflicts(asset, index)
        if str(entry.get("kind") or "") == "document_definition_conflict"
    ]
    # a. 同名冲突存在评审阶段 peer：始终待澄清（新 peer 落库冲突重新成立，覆盖 clarify_done）
    if any(_review_stage_name_peer(entry) for entry in name_conflicts):
        return True
    if _clarify_done(asset):
        return False
    # a'. 同名冲突对方全为非评审阶段（已发布）：决策未完成即待澄清——前端单卡
    # 统一确认段（确认两个并存/放弃新词条）定裁写 clarify_done 后出列，与 b/c
    # 同门，不存在恒 pending 死锁
    if name_conflicts:
        return True
    for entry in _verdict_entries(asset):
        if store._verdict_blocks(entry, str(asset.get("asset_id") or "")):
            return True
    if asset.get("asset_type") in {"rule", "mapping"}:
        scope = asset.get("scope")
        scope = scope if isinstance(scope, dict) else {}
        if scope.get("workspace_wide") is not True and not any(scope.get(key) for key in _PENDING_SCOPE_KEYS):
            return True
    return False


def _pending_count(index: store.ConflictIndex | None = None) -> int:
    """工作空间候选全集的待决策数量（【待澄清】页签角标，与当前筛选无关）。

    Args:
        index: 调用方已装载的比对素材；传入则复用同一份全集，不再重扫一次库。
    """
    rows = store.list_assets() if index is None else index.assets
    return sum(1 for row in rows if _is_resolution_pending(row, index))


def _scope_catalog(rows: list[dict]) -> dict | None:
    """整页共享的 scope 引用解析目录（语义快照 + 指标键集），无引用需求返回 None。

    同一次列表调用只装载一次快照 / 指标目录（逐页 10 行 × 每行几次解析复用
    同一份）；任一目录不可用或异常时对应维度降级为不判缺失（与
    ``normalize_scope_refs`` 的降级契约一致），不阻断列表。

    Returns:
        ``{"snapshots": {source_id -> MetadataSnapshot}, "metric_keys": set}``；
        ``rows`` 均无 column_ids/table_ids/metric_keys 引用时返回 None。
    """
    needs_refs = needs_metrics = False
    for row in rows:
        scope = row.get("scope")
        scope = scope if isinstance(scope, dict) else {}
        if scope.get("column_ids") or scope.get("table_ids"):
            needs_refs = True
        if scope.get("metric_keys"):
            needs_metrics = True
        if needs_refs and needs_metrics:
            break
    if not needs_refs and not needs_metrics:
        return None
    snapshots: dict = {}
    if needs_refs:
        try:
            from ..metrics import semantic_link

            _refs, snapshots = semantic_link.current_snapshots([])
        except Exception:  # noqa: BLE001 —— 快照不可用：列/表引用不判缺失，不阻断列表
            snapshots = {}
    metric_keys: set[str] = set()
    if needs_metrics:
        try:
            from ..metrics import store as metric_store

            metric_keys = {item.metric_key for item in metric_store.list_defs(store._workspace())}
        except Exception:  # noqa: BLE001 —— 指标目录不可用时指标引用不判缺失
            metric_keys = set()
    return {"snapshots": snapshots, "metric_keys": metric_keys}


def _scope_issues(asset: dict, catalog: dict | None) -> list[dict]:
    """评审卡的 scope 引用失效投影：不可解析的绑定引用按 ``{kind, ref}`` 列出。

    列/表引用与 ``publication.normalize_scope_refs`` 同口径解析（复用该函数本身，
    快照整页共享）：逻辑引用未被改写为 node_id 即目录中不可唯一解析（不存在、
    歧义或超出 source_ids 限定），按原文列入 issues；node_id 方言（col:/tbl:/view:
    前缀，发布已钉定）不判缺失——schema 通道候选因此恒为空数组。metric_keys
    经指标目录比对。无 scope 引用、目录缺失（快照未采集/加载失败、指标目录
    异常）或解析链异常时降级为空数组。

    Args:
        asset: 候选资产（含 ``scope``）。
        catalog: ``_scope_catalog`` 的整页共享目录；None 表示本页无引用需求。

    Returns:
        ``[{"kind": "column"|"table"|"metric", "ref": "<原文引用>"}]``，
        ``ref`` 为候选 scope 中的原始引用原文；全部可解析时为空数组。
    """
    scope = asset.get("scope")
    scope = scope if isinstance(scope, dict) else {}
    if not (scope.get("column_ids") or scope.get("table_ids") or scope.get("metric_keys")) or catalog is None:
        return []
    issues: list[dict] = []
    try:
        snapshots = catalog.get("snapshots") or {}
        if snapshots:
            from .publication import normalize_scope_refs

            normalized = normalize_scope_refs(asset, snapshots=snapshots).get("scope") or {}
            # 改写为 node_id = 目录中唯一活跃匹配成功；保持原文即不可解析
            # （node_id 方言本来就透传，前缀守卫排除其被误判为缺失）
            for kind, key in (("column", "column_ids"), ("table", "table_ids")):
                original = [str(value) for value in scope.get(key) or []]
                resolved = [str(value) for value in normalized.get(key) or []]
                for ref, after in zip(original, resolved):
                    if ref == after and not ref.startswith(("col:", "tbl:", "view:")):
                        issues.append({"kind": kind, "ref": ref})
        known = catalog.get("metric_keys") or set()
        issues.extend(
            {"kind": "metric", "ref": str(value)}
            for value in scope.get("metric_keys") or []
            if str(value) not in known
        )
    except Exception:  # noqa: BLE001 —— 解析链异常整卡降级为无 issue，不阻断列表
        return []
    return issues


def _group_candidates(assets: list[dict]) -> list[list[dict]]:
    """同标题 ∪ 同义判定链相连的并查集分组（供同词多义/口径冲突的含义选择流程）。

    初始组按归一化标题（``store.normalize``，与同名门禁同口径）；再沿成员判定链
    连边——``conflict_verdicts`` / ``alignment_suggestion`` 中 relation ∈
    {exact_match, close_match, conflict} 且 action ∈ {alert, block} 的 other_id，
    经 asset_id 与 ``term_knowledge_<asset_id>`` 两形态匹配到池内其他候选（glossary
    术语 id 不连组）；边两端均须处于评审阶段（candidate/approved）。组序按组内
    最新 ``updated_at`` 降序；组内成员保持池内次序（updated_at DESC, asset_id）。
    """
    parent: dict[str, str] = {}

    def find(node: str) -> str:
        root = node
        while parent[root] != root:
            root = parent[root]
        while parent[node] != root:
            parent[node], node = root, parent[node]
        return root

    def union(left: str, right: str) -> None:
        left_root, right_root = find(left), find(right)
        if left_root != right_root:
            parent[right_root] = left_root

    by_id: dict[str, dict] = {}
    for asset in assets:
        asset_id = str(asset.get("asset_id") or "")
        parent[asset_id] = asset_id
        by_id[asset_id] = asset
    by_projection = {f"term_knowledge_{asset_id}": asset for asset_id, asset in by_id.items()}
    first_by_title: dict[str, str] = {}
    for asset in assets:
        asset_id = str(asset.get("asset_id") or "")
        head = first_by_title.setdefault(store.normalize(str(asset.get("title") or "")), asset_id)
        union(head, asset_id)
    for asset in assets:
        asset_id = str(asset.get("asset_id") or "")
        if str(asset.get("status") or "") not in _REVIEW_STATUSES:
            continue
        for entry in _verdict_entries(asset):
            if str(entry.get("relation") or "") not in _GROUP_RELATIONS:
                continue
            if str(entry.get("action") or "") not in _GROUP_ACTIONS:
                continue
            other_id = str(entry.get("other_id") or "")
            other = by_id.get(other_id) or by_projection.get(other_id)
            if other is None:
                continue  # glossary 术语 id（非池成员两形态）不连组
            other_asset_id = str(other.get("asset_id") or "")
            if other_asset_id == asset_id or str(other.get("status") or "") not in _REVIEW_STATUSES:
                continue
            union(asset_id, other_asset_id)
    ordered_roots: list[str] = []
    members_by_root: dict[str, list[dict]] = {}
    for asset in assets:
        root = find(str(asset.get("asset_id") or ""))
        if root not in members_by_root:
            members_by_root[root] = []
            ordered_roots.append(root)
        members_by_root[root].append(asset)
    # 池已按 updated_at DESC 排，组内首个成员即组最新；显式按组内最新排序以固化契约
    ordered_roots.sort(
        key=lambda root: max(str(item.get("updated_at") or "") for item in members_by_root[root]),
        reverse=True,
    )
    return [members_by_root[root] for root in ordered_roots]


def _grouped_payload(
    assets: list[dict],
    aggregate: dict,
    page: int,
    page_size: int,
    *,
    pending_only: bool = False,
    index: store.ConflictIndex | None = None,
) -> dict:
    """按组分页响应（page/page_size 语义为每页组数；<=0 不分页返回全部组）。

    ``pending_only``（待澄清目录形态）：组内任一成员待决策则整组保留，其余组
    在分页前滤除——组在评审阶段全量池上聚合，判定链锚点候选自身非待决策时
    仍作为组成员随组返回，供含义选择流程定裁。``index`` 为本次请求复用的同名
    比对素材（逐成员判定不再每人重扫一次全库）。
    """
    all_groups = _group_candidates(assets)
    if pending_only:
        all_groups = [
            group for group in all_groups if any(_is_resolution_pending(item, index) for item in group)
        ]
    window = all_groups
    if page > 0 and page_size > 0:
        window = all_groups[(page - 1) * page_size : page * page_size]
    return {
        "ok": True,
        "groups": [
            {"members": group, "member_count": len(group), "title": str(group[0].get("title") or "")}
            for group in window
        ],
        "total_groups": len(all_groups),
        "total": sum(len(group) for group in all_groups),
        "page": page,
        "page_size": page_size,
        "status_counts": aggregate["status_counts"],
        "type_counts": aggregate["type_counts"],
    }


def _body(handler) -> dict | None:
    try:
        size = int(handler.headers.get("Content-Length", "0") or "0")
        if size > 42 * 1024 * 1024:
            return None
        value = json.loads(handler.rfile.read(size).decode("utf-8")) if size else {}
        return value if isinstance(value, dict) else None
    except ValueError:
        return None


def handle_get(handler, parsed) -> None:
    parts = parsed.path.rstrip("/").removeprefix(_PREFIX).strip("/").split("/")
    try:
        if parts == ["retired", "sources"]:
            handler._write_json(200, {"sources": store.retired_sources()})
            return
        if parts == [""] or parts == ["assets"]:
            from .retention import maybe_sweep

            maybe_sweep()  # 保留期清理的惰性触发点（内部按工作空间节流）

            # 同名比对素材整请求装载一次（活跃资产全集 + 术语 / 指标目录）：逐行
            # conflicts 与待决策判定原先每人重扫一遍全库，一页十行 + 角标全集就是
            # 几十遍全表扫描——评审列表的首屏耗时几乎全部来自这里。
            index = store.build_conflict_index()

            def _int_arg(name: str) -> int:
                raw = handler._query_arg(parsed, name) or ""
                try:
                    return int(raw)
                except (TypeError, ValueError):
                    return 0

            status_arg = handler._query_arg(parsed, "status") or None
            type_arg = handler._query_arg(parsed, "type") or None
            grouped = (handler._query_arg(parsed, "grouped") or "").strip() == "1"
            pending_only = (handler._query_arg(parsed, "resolution_pending") or "").strip() == "1"
            # exclude_pending=1：排除待决策候选（【待审核】页签 = 全量减【待澄清】，
            # 两目录按 resolution_pending 标记互斥分区）。与 resolution_pending=1
            # 语义互逆、互斥使用；同时传时以 exclude_pending 为准——两页签筛选
            # 状态残留同传时仍返回确定结果，不做 400。
            exclude_pending = (handler._query_arg(parsed, "exclude_pending") or "").strip() == "1"
            if grouped or pending_only or exclude_pending:
                # 分组 / 待决策 / 待审核：先取筛选全量、按目录口径过滤行，再分组 /
                # 分页（逐候选形态沿用 assets 字段契约）。唯一例外是待澄清的
                # grouped 形态：分组池保持评审阶段全量——判定链锚点候选自身非
                # 待决策（如外键列候选）也随组返回供含义选择定裁，组内任一成员
                # 待决策则整组进目录；滤组在 _grouped_payload 内分页前进行
                result = store.list_assets_page(status=status_arg, asset_type=type_arg, page=0, page_size=0)
                assets = result["assets"]
                # 计数口径基准：exclude_pending 只影响列表行，total 保持排除前全量
                # （status_counts / pending_count 本就不经此过滤，页签角标与计数
                # 语义不变）；grouped 形态的 total 随组内成员走，与既有
                # grouped+resolution_pending 的后过滤口径一致
                pre_exclude_total = len(assets)
                if exclude_pending:
                    assets = [row for row in assets if not _is_resolution_pending(row, index)]
                elif pending_only:
                    if grouped:
                        assets = [row for row in assets if str(row.get("status") or "") in _REVIEW_STATUSES]
                    else:
                        assets = [row for row in assets if _is_resolution_pending(row, index)]
                page, page_size = _int_arg("page"), _int_arg("page_size")
                if grouped:
                    payload = _grouped_payload(
                        assets, result, page, page_size,
                        pending_only=pending_only and not exclude_pending, index=index,
                    )
                    rows = [member for group in payload["groups"] for member in group["members"]]
                else:
                    window = assets
                    if page > 0 and page_size > 0:
                        window = assets[(page - 1) * page_size : page * page_size]
                    payload = {
                        "assets": window,
                        "total": pre_exclude_total if exclude_pending else len(assets),
                        "page": page,
                        "page_size": page_size,
                        "status_counts": result["status_counts"],
                        "type_counts": result["type_counts"],
                    }
                    if exclude_pending:
                        # 过滤后行数（与分页窗口同口径）：total 是排除前全量（页签
                        # 计数语义，不动），前端算页数须用本字段，否则尾部空页
                        payload["filtered_total"] = len(assets)
                    rows = window
            else:
                result = store.list_assets_page(
                    status=status_arg,
                    asset_type=type_arg,
                    page=_int_arg("page"),
                    page_size=_int_arg("page_size"),
                )
                payload = result
                rows = result["assets"]
            # 【待澄清】页签角标数据源：无论当前筛选为何，对工作空间候选全集
            # 实时计算待决策数量——复用本次请求已装载的全集与比对素材（逐行判定
            # 不再重扫全库），语义仍是实时精确值，不做跨请求缓存
            try:
                payload["pending_count"] = _pending_count(index)
            except Exception:  # noqa: BLE001 —— 角标是辅助信息，计算异常不拖垮列表主体
                payload["pending_count"] = 0
            try:
                # 显式按请求工作空间解析业务库（不依赖请求线程的 ContextVar——
                # 多工作空间大声失败会被 except 吞成空连接，实时采样静默失效）
                ws_id = (handler._query_arg(parsed, "workspace_id") or "").strip() or None
                business_ref = str(workspace_context.business_db_ref(ws_id) or "")
            except Exception:  # noqa: BLE001 —— 业务库不可解析时跳过实时采样
                business_ref = ""
            samples_by_table: dict[str, dict[str, list[str]]] = {}
            scope_catalog = _scope_catalog(rows)
            for row in rows:
                row["conflicts"] = store.conflicts(row, index)
                # 每行待决策标记（复用 _is_resolution_pending，逐行计算）：前端
                # 【待澄清】= true 行、【待审核】= false 行，两目录互斥分区
                row["resolution_pending"] = _is_resolution_pending(row, index)
                row["alignment"] = _alignment_view(row, samples_by_table, business_ref)
                # 候选侧列结构组级下发一次（限定名/类型/采样值），评审页在建议组
                # 头部渲染；逐条建议只带对方侧结构（comparison.other）
                row["candidate_structure"] = _column_structure(row, samples_by_table, business_ref)
                # 绑定的表/列/指标失效在评审卡即可见（不可解析引用按 {kind, ref} 列出）
                row["scope_issues"] = _scope_issues(row, scope_catalog)
                # LLM 判定跳过的技术列：内容仍是 L1 模板文案（「疑似…需人工确认」），
                # 评审任务是命名/补定义或退役——下发标志供评审页给出明确引导
                row["template_draft"] = (
                    str((row.get("source") or {}).get("origin") or "") == "schema_auto"
                    and is_l1_template(str(row.get("content") or ""))
                )
            handler._write_json(200, payload)
            return
        if len(parts) == 2 and parts[0] == "assets":
            # Same /assets/{id} shape as the POST operations; the legacy
            # /knowledge/{id} form below stays for existing callers.
            asset = store.get_asset(unquote(parts[1]), active_only=True)
            if asset:
                asset["conflicts"] = store.conflicts(asset)
                asset["events"] = store.events(asset["asset_id"])
                asset["incoming_references"] = store.incoming_references(asset["asset_id"])
            handler._write_json(200 if asset else 404, asset or {"error": "not_found"})
            return
        if parts == ["documents"]:
            from .documents import list_documents_page

            try:
                page = int(handler._query_arg(parsed, "page") or "")
                page_size = int(handler._query_arg(parsed, "page_size") or "")
            except (TypeError, ValueError):
                page, page_size = 0, 0
            handler._write_json(200, list_documents_page(page=page, page_size=page_size))
            return
        if parts == ["extraction-config"]:
            from .extraction_llm import read_extraction_config

            handler._write_json(200, read_extraction_config())
            return
        if len(parts) == 3 and parts[0] == "documents" and parts[2] == "candidates":
            from .documents import get_document

            document = get_document(unquote(parts[1]))
            handler._write_json(200 if document else 404, document or {"error": "not_found"})
            return
        if len(parts) == 1:
            asset = store.get_asset(unquote(parts[0]), active_only=True)
            if asset:
                asset["conflicts"] = store.conflicts(asset)
                asset["events"] = store.events(asset["asset_id"])
                asset["incoming_references"] = store.incoming_references(asset["asset_id"])
            handler._write_json(200 if asset else 404, asset or {"error": "not_found"})
            return
    except Exception as exc:  # noqa: BLE001
        handler._write_json(500, {"error": "internal_error", "detail": str(exc)})
        return
    handler._write_json(404, {"error": "not_found"})


def handle_delete(handler, parsed) -> None:
    path = parsed.path.rstrip("/").removeprefix(_PREFIX).strip("/")
    parts = path.split("/")
    try:
        if len(parts) == 2 and parts[0] == "documents" and parts[1]:
            from .documents import delete_document

            handler._write_json(200, delete_document(unquote(parts[1])))
            return
        if parts == ["extraction-config"]:
            # 清除知识提取专用通道，回落对话主模型（models.defaults）
            from .extraction_llm import clear_extraction_config

            handler._write_json(200, clear_extraction_config())
            return
    except ValueError as exc:
        if "not found" in str(exc):
            handler._write_json(404, {"error": "not_found"})
        else:
            handler._write_json(400, {"error": "bad_request", "detail": str(exc)})
        return
    except Exception as exc:  # noqa: BLE001
        handler._write_json(500, {"error": "internal_error", "detail": str(exc)})
        return
    handler._write_json(404, {"error": "not_found"})


def handle_post(handler, parsed) -> None:
    path = parsed.path.rstrip("/").removeprefix(_PREFIX)
    try:
        request_size = int(handler.headers.get("Content-Length", "0") or "0")
    except ValueError:
        request_size = -1
    if request_size > 42 * 1024 * 1024:
        handler._write_json(413, {"error": "document_size_limit", "detail": (
            f"请求体大小 {request_size} 超过上限 {42 * 1024 * 1024} 字节，请拆分文件"
        )})
        return
    if request_size < 0:
        handler._write_json(400, {"error": "invalid_content_length"})
        return
    body = _body(handler)
    if body is None:
        handler._write_json(400, {"error": "invalid_json"})
        return
    try:
        if path == "/assets":
            handler._write_json(201, {"asset": store.create_candidate(body)})
            return
        if path == "/documents/parse":
            from .documents import parse

            handler._write_json(
                201,
                parse(
                    str(body.get("path") or ""),
                    source_id=str(body.get("source_id") or ""),
                ),
            )
            return
        if path == "/documents/upload":
            from .documents import upload_and_parse

            handler._write_json(
                201,
                upload_and_parse(
                    str(body.get("file_name") or ""),
                    str(body.get("content_base64") or ""),
                    source_id=str(body.get("source_id") or ""),
                ),
            )
            return
        if path == "/documents/extract":
            from .extraction_jobs import submit_extraction

            version_ids = body.get("version_ids")
            if not isinstance(version_ids, list):
                handler._write_json(400, {"error": "version_ids_required"})
                return
            handler._write_json(202, submit_extraction(
                [str(v) for v in version_ids], estimate_fingerprint=str(body.get("estimate_fingerprint") or "")
            ))
            return
        if path.endswith("/candidates/extract"):
            version_id = path.split("/")[-3]
            from .documents import extract_candidates

            handler._write_json(200, extract_candidates(
                version_id, estimate_fingerprint=str(body.get("estimate_fingerprint") or "")
            ))
            return
        if path.endswith("/clone-candidate"):
            asset_id = unquote(path.split("/")[-2])
            handler._write_json(201, {"asset": store.clone_candidate(asset_id, actor=str(body.get("actor") or "")),
                                      "incoming_references": store.incoming_references(asset_id)})
            return
        if path.endswith("/transition"):
            asset_id = unquote(path.split("/")[-2])
            asset = store.transition(
                asset_id,
                str(body.get("action") or ""),
                actor=str(body.get("actor") or ""),
                resolution=str(body.get("resolution") or ""),
            )
            handler._write_json(
                200 if asset else 404,
                {"asset": asset} if asset else {"error": "not_found"},
            )
            return
        if path.endswith("/update"):
            asset_id = unquote(path.split("/")[-2])
            asset = store.update_candidate(asset_id, body)
            handler._write_json(
                200 if asset else 404,
                {"asset": asset} if asset else {"error": "not_found"},
            )
            return
        if path == "/retired/purge":
            raw_days = body.get("older_than_days")
            handler._write_json(
                200,
                store.purge_retired(
                    older_than_days=int(raw_days) if raw_days is not None else None,
                    document_version_id=str(body.get("document_version_id") or ""),
                    purge_all=body.get("all") is True,
                ),
            )
            return
        if path == "/extraction-config":
            # 知识提取专用通道（数据源 L2 深化 + 文档抽取）；未配置回落对话主模型
            from .extraction_llm import save_extraction_config

            handler._write_json(200, save_extraction_config(body))
            return
        if path == "/schema-enrichment/run":
            # 重试/手动触发知识派生任务（L1 正则 + L2 LLM 深化）；工作空间取请求上下文
            from .schema_enrichment import derivation_status, submit
            from dataswarm.knowledge.engine.common.workspace_context import current_workspace

            workspace_id = current_workspace().workspace_id or "default"
            try:
                submitted = submit(workspace_id, source_id=str(body.get("source_id") or ""))
            except (QueryValidationError, SourceNotFoundError, SourceDisabledError, CapabilityUnsupportedError) as exc:
                handler._write_json(400, {"error": exc.code,
                                          "detail": str(exc)})
                return
            handler._write_json(
                202 if submitted["status"] in {"queued", "already_running"} else 200,
                {**submitted, "knowledge_derivation": derivation_status(workspace_id, str(body.get("source_id") or ""))},
            )
            return
        if path == "/schema-enrichment/cancel":
            # 取消运行中的知识派生任务（cooperative：当前表完成后停止）；工作空间取请求上下文
            from .schema_enrichment import cancel, derivation_status
            from dataswarm.knowledge.engine.common.workspace_context import current_workspace

            workspace_id = current_workspace().workspace_id or "default"
            source_id = str(body.get("source_id") or "")
            cancelled = cancel(workspace_id, source_id)
            handler._write_json(
                202,
                {**cancelled, "knowledge_derivation": derivation_status(workspace_id, source_id)},
            )
            return
        if path == "/schema-candidates/derive":
            from .schema_candidates import derive_candidates
            from ..datasource.access import resolve_source

            source_id = str(body.get("source_id") or "")
            try:
                db_ref = resolve_source(source_id, str(body.get("db_ref") or ""),
                                        body.get("workspace_id")).row["db_ref"]
            except Exception as exc:
                handler._write_json(400, {"error": "source_unavailable", "detail": str(exc)})
                return
            tables = body.get("tables")
            handler._write_json(
                200,
                derive_candidates(
                    db_ref,
                    tables=[str(t) for t in tables] if isinstance(tables, list) else None,
                    source_id=source_id,
                ),
            )
            return
        if path == "/resolve":
            plan = body.get("plan")
            if not isinstance(plan, dict):
                handler._write_json(400, {"error": "plan_required"})
                return
            handler._write_json(200, store.resolve_for_plan(plan))
            return
    except AdmissionRequired as exc:
        handler._write_json(409, {"error": exc.result["decision"], **exc.result})
        return
    except DocumentQualityError as exc:
        handler._write_json(
            422,
            {"error": exc.code, "detail": exc.detail, "quality": exc.quality},
        )
        return
    except ValueError as exc:
        handler._write_json(400, {"error": "bad_request", "detail": str(exc)})
        return
    except Exception as exc:  # noqa: BLE001
        handler._write_json(500, {"error": "internal_error", "detail": str(exc)})
        return
    handler._write_json(404, {"error": "not_found"})
