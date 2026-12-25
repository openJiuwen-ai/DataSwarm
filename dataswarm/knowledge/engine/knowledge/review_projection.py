# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""知识评审列表的展示投影：冲突、待决策标记、语义对齐建议、适用范围失效、分组。

知识候选在评审页上看到的冲突、待澄清标记、语义对齐建议、适用范围失效和分组，都是根据候选的内容、
同一个工作空间里的其他候选以及术语、指标目录**算出来**的，不落库。这里只做计算：不读请求、不写响应。
``/v1`` 的知识接口和测试都调用这里。
"""

from __future__ import annotations

import re

from . import store
from .schema_candidates import is_l1_template

# 分组连边口径：同义判定链只在 exact/close/conflict + alert/block 上连组——
# narrow/broad 上下位在候选自己卡上裁决，independent/allow 无需含义选择
GROUP_RELATIONS = {"exact_match", "close_match", "conflict"}
GROUP_ACTIONS = {"alert", "block"}
# 评审阶段状态：分组连边与待决策筛选只看未完成决策的条目
REVIEW_STATUSES = {"candidate", "approved"}
# 待决策口径 c 的适用范围键（全空且未声明 workspace_wide = 无可生效目标）
PENDING_SCOPE_KEYS = (
    "metric_keys",
    "term_ids",
    "entity_ids",
    "column_ids",
    "table_ids",
    "dimensions",
    "scenarios",
)


def resolve_other(other_id: str) -> tuple[str, str, bool, str, dict | None, str]:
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
            from ...engine.glossary import db as glossary_db

            term = glossary_db.get_term(projection)
            if term and str(term.get("status") or "active") == "active":
                alignable = True
                align_target = projection
        except Exception:  # noqa: BLE001, S110 — 术语库不可用时不可对齐，不阻断列表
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
        from ...engine.glossary import db as glossary_db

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


def table_samples(table: str, samples_by_table: dict[str, dict[str, list[str]]], business_ref: str) -> dict:
    """按表实时采样业务库列值（评审展示面兜底），结果进共享缓存按页去重。

    画像/落库样例缺失时，评审页仍需展示取值才能支撑业务判断——按表 LIMIT
    采样一次（毫秒级）；失败静默降级为空，不阻断评审列表。
    """
    if table in samples_by_table:
        return samples_by_table[table]
    sampled: dict[str, list[str]] = {}
    if business_ref and table:
        try:
            from ...engine.knowledge.schema_enrichment import _sample_rows

            sampled = _sample_rows(business_ref, table) or {}
        except Exception:  # noqa: BLE001 —— 采样不可用不影响列表其余部分
            sampled = {}
    samples_by_table[table] = sampled
    return sampled


def column_structure(
    item: dict | None,
    samples_by_table: dict[str, dict[str, list[str]]] | None = None,
    business_ref: str = "",
) -> dict | None:
    """提取条目的列结构面（限定名/类型/采样值），供评审对比视图。

    schema 派生资产带 ``source.schema`` + ``source.samples``；glossary 术语只有
    ``scope.column_ids``（解析为「表.列」），样例反查其来源资产
    （``term_knowledge_<asset_id>``，发布投影不搬运采样值）。落库样例缺失时
    回退实时采样（``table_samples``，按表缓存）。无任何结构信息返回 None。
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
            from ...engine.glossary import recall

            qualified = recall.human_qualified_name(str(columns[0]))
    # 表名优先取 schema；反查失败（如对方是跨工作空间的术语投影）时从
    # qualified 前段恢复——实时采样只依赖「表名 + 业务库连接」，不该因
    # 资产反查失败而整个丢失样例
    if not table and qualified and "." in qualified:
        table = qualified.split(".", 1)[0]
    raw = source.get("samples") or item.get("samples")
    if not isinstance(raw, dict) and table:
        raw = table_samples(table, samples_by_table or {}, business_ref)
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


def alignment_view(
    asset: dict,
    samples_by_table: dict[str, dict[str, list[str]]] | None = None,
    business_ref: str = "",
) -> list[dict]:
    """把 ``source.alignment_suggestion`` 投影为评审视图：解析对方条目，标记可对齐目标。

    ``other_id`` 只在对方存在权威对齐面时下发术语 id（见 ``resolve_other``），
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
        other_name, other_definition, alignable, align_target, other_item, other_status = resolve_other(other_id)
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
                def show(_match: re.Match[str], display: str = display) -> str:
                    return f"「{display}」"

                reason = re.sub(r"\s*" + re.escape(raw_id) + r"\s*", show, reason)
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
                "comparison": {"other": column_structure(other_item, samples_by_table, business_ref)},
            }
        )
    return view


def verdict_entries(asset: dict) -> list[dict]:
    """候选判定链原始条目（``conflict_verdicts`` ∪ ``alignment_suggestion``）。"""
    source = asset.get("source")
    source = source if isinstance(source, dict) else {}
    entries: list[dict] = []
    for key in ("conflict_verdicts", "alignment_suggestion"):
        raw = source.get(key)
        if isinstance(raw, list):
            entries.extend(item for item in raw if isinstance(item, dict))
    return entries


def clarify_done(asset: dict) -> bool:
    """候选是否已完成前置决策（前端各流程完成时写入 ``source.clarify_done``）。"""
    source = asset.get("source")
    return isinstance(source, dict) and bool(source.get("clarify_done"))


def review_stage_name_peer(entry: dict) -> bool:
    """同名冲突条目的对方是否处于评审阶段（candidate / approved）。

    只服务 ``document_definition_conflict``（知识资产同名 peer，条目带
    asset_id）：peer 经 ``store.get_asset`` 查实时 status——新评审阶段 peer
    落库后冲突重新成立的原语义保留。
    """
    peer = store.get_asset(str(entry.get("asset_id") or ""))
    return peer is not None and str(peer.get("status") or "") in REVIEW_STATUSES


def is_resolution_pending(asset: dict, index: store.ConflictIndex | None = None) -> bool:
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
    if str(asset.get("status") or "") not in REVIEW_STATUSES:
        return False
    name_conflicts = [
        entry for entry in store.conflicts(asset, index)
        if str(entry.get("kind") or "") == "document_definition_conflict"
    ]
    # a. 同名冲突存在评审阶段 peer：始终待澄清（新 peer 落库冲突重新成立，覆盖 clarify_done）
    if any(review_stage_name_peer(entry) for entry in name_conflicts):
        return True
    if clarify_done(asset):
        return False
    # a'. 同名冲突对方全为非评审阶段（已发布）：决策未完成即待澄清——前端单卡
    # 统一确认段（确认两个并存/放弃新词条）定裁写 clarify_done 后出列，与 b/c
    # 同门，不存在恒 pending 死锁
    if name_conflicts:
        return True
    for entry in verdict_entries(asset):
        if store._verdict_blocks(entry, str(asset.get("asset_id") or "")):
            return True
    if asset.get("asset_type") in {"rule", "mapping"}:
        scope = asset.get("scope")
        scope = scope if isinstance(scope, dict) else {}
        if scope.get("workspace_wide") is not True and not any(scope.get(key) for key in PENDING_SCOPE_KEYS):
            return True
    return False


def pending_count(index: store.ConflictIndex | None = None) -> int:
    """工作空间候选全集的待决策数量（【待澄清】页签角标，与当前筛选无关）。

    Args:
        index: 调用方已装载的比对素材；传入则复用同一份全集，不再重扫一次库。
    """
    rows = store.list_assets() if index is None else index.assets
    return sum(1 for row in rows if is_resolution_pending(row, index))


def scope_catalog(rows: list[dict]) -> dict | None:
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
            from ...engine.metrics import semantic_link

            _refs, snapshots = semantic_link.current_snapshots([])
        except Exception:  # noqa: BLE001 —— 快照不可用：列/表引用不判缺失，不阻断列表
            snapshots = {}
    metric_keys: set[str] = set()
    if needs_metrics:
        try:
            from ...engine.metrics import store as metric_store

            metric_keys = {item.metric_key for item in metric_store.list_defs(store._workspace())}
        except Exception:  # noqa: BLE001 —— 指标目录不可用时指标引用不判缺失
            metric_keys = set()
    return {"snapshots": snapshots, "metric_keys": metric_keys}


def scope_issues(asset: dict, catalog: dict | None) -> list[dict]:
    """评审卡的 scope 引用失效投影：不可解析的绑定引用按 ``{kind, ref}`` 列出。

    列/表引用与 ``publication.normalize_scope_refs`` 同口径解析（复用该函数本身，
    快照整页共享）：逻辑引用未被改写为 node_id 即目录中不可唯一解析（不存在、
    歧义或超出 source_ids 限定），按原文列入 issues；node_id 方言（col:/tbl:/view:
    前缀，发布已钉定）不判缺失——schema 通道候选因此恒为空数组。metric_keys
    经指标目录比对。无 scope 引用、目录缺失（快照未采集/加载失败、指标目录
    异常）或解析链异常时降级为空数组。

    Args:
        asset: 候选资产（含 ``scope``）。
        catalog: ``scope_catalog`` 的整页共享目录；None 表示本页无引用需求。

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
            from ...engine.knowledge.publication import normalize_scope_refs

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


def group_candidates(assets: list[dict]) -> list[list[dict]]:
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
        if str(asset.get("status") or "") not in REVIEW_STATUSES:
            continue
        for entry in verdict_entries(asset):
            if str(entry.get("relation") or "") not in GROUP_RELATIONS:
                continue
            if str(entry.get("action") or "") not in GROUP_ACTIONS:
                continue
            other_id = str(entry.get("other_id") or "")
            other = by_id.get(other_id) or by_projection.get(other_id)
            if other is None:
                continue  # glossary 术语 id（非池成员两形态）不连组
            other_asset_id = str(other.get("asset_id") or "")
            if other_asset_id == asset_id or str(other.get("status") or "") not in REVIEW_STATUSES:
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


def review_rows(rows: list[dict], index: store.ConflictIndex, business_ref: str) -> None:
    """给评审列表当前页的每一行补上展示投影。

    Args:
        rows: 当前页的候选。
        index: 本次请求装载一次的同名比对素材（活跃资产全集 + 术语 / 指标目录）。
        business_ref: 业务库的连接引用，用来采样表里的值；为空时跳过采样。
    """
    samples_by_table: dict[str, dict[str, list[str]]] = {}
    catalog = scope_catalog(rows)
    for row in rows:
        row["conflicts"] = store.conflicts(row, index)
        # 每行待决策标记（复用 is_resolution_pending，逐行计算）：前端
        # 【待澄清】= true 行、【待审核】= false 行，两目录互斥分区
        row["resolution_pending"] = is_resolution_pending(row, index)
        row["alignment"] = alignment_view(row, samples_by_table, business_ref)
        # 候选侧列结构组级下发一次（限定名/类型/采样值），评审页在建议组
        # 头部渲染；逐条建议只带对方侧结构（comparison.other）
        row["candidate_structure"] = column_structure(row, samples_by_table, business_ref)
        # 绑定的表/列/指标失效在评审卡即可见（不可解析引用按 {kind, ref} 列出）
        row["scope_issues"] = scope_issues(row, catalog)
        # LLM 判定跳过的技术列：内容仍是 L1 模板文案（「疑似…需人工确认」），
        # 评审任务是命名/补定义或退役——下发标志供评审页给出明确引导
        row["template_draft"] = (
            str((row.get("source") or {}).get("origin") or "") == "schema_auto"
            and is_l1_template(str(row.get("content") or ""))
        )
