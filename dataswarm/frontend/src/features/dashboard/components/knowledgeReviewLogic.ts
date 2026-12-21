// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
/** 评审定裁纯逻辑（node --test 覆盖：tests/knowledgeReviewLogic.test.mjs）。
 *
 * 从 KnowledgeReviewPage.tsx 抽出的决策推导/选项过滤/决策写入、组卡 pairwise
 * 判定（双通道归一去重 + 单行决策归纳）、「全部」页签的评审条目组合
 * （待澄清分组组卡置前 + 平面列表成员去重）与待审核页签的分页 total 选取
 * ——这些决定「前端写入什么形态的对齐决策、
 * 哪些建议渲染合并选项、组卡判定框归纳行怎么写」，出过错（裸 id 未带 term: 前缀、
 * 排除规则误伤低置信真歧义、失效 pick 未回落、判定双通道逐字双写渲染两行），
 * 必须有单测钉住。自包含最小类型，不 import 业务模块，避免 bundle 依赖链。 */

/** 权威对齐 ref 的协议前缀（term:<id> / metric:<key>）。 */
const REF_PREFIX_RE = /^[a-z]+:/;

export interface ReviewAlignmentItem {
  relation: string;
  action?: string;
  reason?: string;
  other_name?: string;
  other_id?: string;
  alignable?: boolean;
  degraded?: boolean;
  tier?: string;
  confidence?: number;
}

export interface ReviewSourceLike {
  alignment_ref?: unknown;
  alignment_decision?: unknown;
  [key: string]: unknown;
}

/** 权威对齐 ref 归一化：裸 id 补 term: 前缀（publish_authority_asset 只认该形态）。 */
export function normalizeAuthorityRef(review: string): string {
  return REF_PREFIX_RE.test(review) ? review : `term:${review}`;
}

/** 可渲染「合并到该条目」选项的建议。
 * - 必须有权威对齐目标（alignable + other_id）且判定可用（非 degraded）；
 * - 名字撞档判不同且**机器已有明确结论**（exact/fuzzy 档 + 置信 >= 0.8——
 *   实例证据钉实的拆分建议，confidence 恒 1.0）不给合并选项（与拆分建议矛盾）；
 * - 名字撞档但**低置信**（LLM 拿不准）正是留审让用户拍板「要不要合并」的
 *   场景，合并选项必须提供。阈值与判定器 _HIGH_CONFIDENCE 对齐。 */
export function isAlignCandidate(item: ReviewAlignmentItem): boolean {
  return !!item.alignable && !!item.other_id && !item.degraded
    && !(item.relation === 'independent' && (item.tier === 'exact' || item.tier === 'fuzzy')
         && (item.confidence ?? 0) >= 0.8);
}

export function alignCandidatesOf(alignment?: ReviewAlignmentItem[] | null): ReviewAlignmentItem[] {
  return (alignment ?? []).filter(isAlignCandidate);
}

/** 决策段显隐门：clarify_done 落库后 verdict 数据仍在（刷新回拉），决策段不再
 * 渲染——决策只做一次，重渲染会诱导重复点击。说明性 note 行不走此门。 */
export function isClarifyDecided(source?: Record<string, unknown> | null): boolean {
  return Boolean(source?.clarify_done);
}

/** 同名冲突条目的最小结构（``KnowledgeAsset['conflicts']``，后端 store.conflicts 契约）。 */
export interface NameConflictEntryLike {
  asset_id?: unknown;
  kind?: unknown;
  title?: unknown;
  content?: unknown;
  status?: unknown;
}

/** 统一确认段的「旧条目已定稿」触发源：document_definition_conflict 且 peer **均**
 * 非评审阶段（conflicts 契约里 retired peer 不会出现，即全为已发布）。组卡池只含
 * 评审阶段成员——全定稿的同名冲突组卡承载不了，由单卡确认段定裁；存在评审阶段
 * peer 的同名冲突仍由组卡判定框承载（整组口径，部分定稿也不拆），返回空集。
 * status 缺失按未知保守处理（后端契约恒带 status）：本段会写 clarify_done 放行
 * 待澄清门禁，不得在 peer 状态无法确认时渲染。 */
export function settledNameConflicts(
  conflicts?: readonly NameConflictEntryLike[] | null,
): NameConflictEntryLike[] {
  const sameName = (conflicts ?? []).filter((entry) => entry.kind === 'document_definition_conflict');
  if (sameName.length === 0) return [];
  const settled = sameName.every((entry) => {
    const status = typeof entry.status === 'string' ? entry.status : '';
    return !!status && status !== 'candidate' && status !== 'approved';
  });
  return settled ? sameName : [];
}

/** 「拿不准」判不同决策段的选择器：independent + alert 且对方有名。不做
 * alignable 排除——合并段（mergeItem）只消费 close_match，可对齐的 independent
 * alert 两头不沾且对方（术语侧）无反向 verdict 不可调和，曾是恒 pending 的
 * 两不管死角。首个命中返回，其余仍作说明行；无命中返回 null。这类判定 prose
 * 结论可能成立但置信低于阈值（双向判定互不知晓的孤立 alert），需要评审在
 * 「确认为独立条目 / 视为同一概念」间定裁。 */
export function findIndependentAlertItem(
  alignment?: ReviewAlignmentItem[] | null,
): ReviewAlignmentItem | null {
  for (const item of alignment ?? []) {
    if (item.relation === 'independent' && item.action === 'alert' && !!item.other_name) {
      return item;
    }
  }
  return null;
}

export interface AuthorityTransition {
  /** 流转决议：'create_new_term' / 'term:<id>' / ''（needsSuggest 或非权威类型） */
  review: string;
  /** 无机器建议时调用方走 suggestAuthority 自动对齐 */
  needsSuggest: boolean;
  /** 需写入的 source 全量增量（null = 无需写）；写入方以 update 合并语义提交 */
  sourcePatch: Record<string, unknown> | null;
}

/** 写决策增量（互斥清理另一种决策形态——source 为合并语义，残留旧对齐目标
 * 会静默覆盖本次定裁）。 */
function writeDecisionPatch(
  assetType: string,
  source: ReviewSourceLike | undefined,
  review: string,
): Record<string, unknown> {
  const patch: Record<string, unknown> = { ...(source ?? {}) };
  if (assetType === 'term' && review === 'create_new_term') {
    patch.alignment_decision = 'create_new_term';
    delete patch.alignment_ref;
  } else {
    patch.alignment_ref = normalizeAuthorityRef(review);
    delete patch.alignment_decision;
  }
  return patch;
}

/** 术语/指标候选发布前的权威决策推导（transitionOne 的核心）。优先级：
 * 1. 输入框显式结论 > 2. 定裁选择（与残留决策不一致即重写） >
 * 3. 残留决策按原样流转（term 裸 id 归一化自愈） > 4. 无决策时 term 以机器
 * 建议为默认（create_new_term），其余走 suggestAuthority。 */
export function resolveAuthorityTransition(
  assetType: string,
  alignment: ReviewAlignmentItem[] | undefined | null,
  picked: string | undefined,
  source: ReviewSourceLike | undefined,
  reviewInput: string,
): AuthorityTransition {
  const hasAlignment = !!(source?.alignment_ref || source?.alignment_decision);
  if (assetType !== 'term' && assetType !== 'metric') {
    return { review: reviewInput, needsSuggest: false, sourcePatch: null };
  }

  // 1) 输入框显式结论优先
  if (reviewInput.trim()) {
    const sourcePatch = hasAlignment ? null : writeDecisionPatch(assetType, source, reviewInput.trim());
    return { review: reviewInput, needsSuggest: false, sourcePatch };
  }

  // 2) 定裁选择显式：与残留决策不一致即重写（用户改选不得被旧目标静默覆盖）
  if (picked !== undefined && picked !== '') {
    const validPick = picked !== 'new'
      && alignCandidatesOf(alignment).some((item) => item.other_id === picked);
    const reviewPick = validPick ? normalizeAuthorityRef(picked) : 'create_new_term';
    const staleRef = typeof source?.alignment_ref === 'string' ? source.alignment_ref : '';
    const sameAsStale = hasAlignment && (
      (reviewPick === 'create_new_term' && source?.alignment_decision === 'create_new_term')
      || reviewPick === staleRef);
    if (sameAsStale) {
      return { review: reviewPick, needsSuggest: false, sourcePatch: null };
    }
    return { review: reviewPick, needsSuggest: false, sourcePatch: writeDecisionPatch(assetType, source, reviewPick) };
  }

  // 3) 无显式选择：残留决策按原样流转
  if (hasAlignment) {
    if (assetType === 'term' && typeof source?.alignment_ref === 'string' && source.alignment_ref
        && !REF_PREFIX_RE.test(source.alignment_ref)) {
      const patch: Record<string, unknown> = { ...(source ?? {}) };
      patch.alignment_ref = normalizeAuthorityRef(source.alignment_ref);
      delete patch.alignment_decision;
      return { review: '', needsSuggest: false, sourcePatch: patch };
    }
    return { review: '', needsSuggest: false, sourcePatch: null };
  }

  // 4) 无决策：term 有机器语义建议 → 定裁默认（create_new_term，显式确认由
  // 点击发布承担）；名称/别名匹配不得静默推翻判定结论。无建议 → suggest
  if (assetType === 'term' && (alignment ?? []).length > 0) {
    return { review: 'create_new_term', needsSuggest: false, sourcePatch: writeDecisionPatch(assetType, source, 'create_new_term') };
  }
  return { review: '', needsSuggest: true, sourcePatch: null };
}

// ---- 组卡 pairwise 判定：双通道归一去重 + 单行决策归纳 ----

/** 组内成员的最小结构（组卡 members 即 KnowledgeAsset，结构兼容）。 */
export interface PairwiseVerdictMember {
  asset_id: string;
  title: string;
  source?: Record<string, unknown>;
  alignment?: Array<Record<string, unknown>>;
}

export interface PairwiseVerdictGroup {
  members: PairwiseVerdictMember[];
}

/** 组卡判定框的 pairwise 判定行（归一去重后）。 */
export interface PairwiseVerdict {
  relation: string;
  reason: string;
  /** 发起判定的成员标题（title 悬浮逐对分析用） */
  sourceTitle: string;
  /** 对方成员标题 */
  otherTitle: string;
  /** 判定置信（数据源携带时才有，0~1） */
  confidence?: number;
}

const TERM_KNOWLEDGE_PREFIX_RE = /^term_knowledge_/;

/** 解析判定条目的对方成员：other_id 优先（原值与剥 term_knowledge_ 前缀双查），
 *  未命中按 other_name 对到组内首个同题成员（API 响应里 alignment 投影项
 *  other_id 常为空串、只有 other_name；孪生候选同标题时按名解析落到首个成员）。 */
function resolveOtherMember(
  item: Record<string, unknown>,
  memberById: Map<string, PairwiseVerdictMember>,
  memberByTitle: Map<string, PairwiseVerdictMember>,
): PairwiseVerdictMember | null {
  const otherId = String(item.other_id ?? '');
  if (otherId) {
    const byId = memberById.get(otherId) ?? memberById.get(otherId.replace(TERM_KNOWLEDGE_PREFIX_RE, ''));
    if (byId) return byId;
  }
  const otherName = String(item.other_name ?? '');
  if (otherName) return memberByTitle.get(otherName) ?? null;
  return null;
}

/** 组内 pairwise 判定（组卡判定框数据源）：各成员 conflict_verdicts 中指向组内
 *  其他成员的条目 ∪ alignment 投影中指向组内成员的建议。判定器把同一条
 *  alert/block 判定逐字双写进两个通道（conflict_verdicts 与 alignment_suggestion），
 *  去重键统一为「发起成员 + 对方成员 asset_id（均剥 term_knowledge_ 前缀）+ relation」
 *  三元组——alignment 项先解析出对方成员（other_id 或 other_name 对到组内成员）再进
 *  同一去重，双通道同对同文只渲染一条；A→C 与 B→C 是不同判定对，不得互并。保持
 *  首次出现次序，解析落到发起成员自身（孪生同标题）跳过。 */
export function collectPairwiseVerdicts(group: PairwiseVerdictGroup): PairwiseVerdict[] {
  const memberById = new Map<string, PairwiseVerdictMember>();
  const memberByTitle = new Map<string, PairwiseVerdictMember>();
  for (const member of group.members) {
    memberById.set(member.asset_id, member);
    memberById.set(member.asset_id.replace(TERM_KNOWLEDGE_PREFIX_RE, ''), member);
    if (!memberByTitle.has(member.title)) memberByTitle.set(member.title, member);
  }
  const seen = new Set<string>();
  const rows: PairwiseVerdict[] = [];
  const collect = (source: PairwiseVerdictMember, item: Record<string, unknown>, other: PairwiseVerdictMember | null) => {
    if (!other || other.asset_id === source.asset_id) return;
    const relation = String(item.relation ?? '');
    if (!relation) return;
    const pairKey = `${source.asset_id.replace(TERM_KNOWLEDGE_PREFIX_RE, '')}|${other.asset_id.replace(TERM_KNOWLEDGE_PREFIX_RE, '')}|${relation}`;
    if (seen.has(pairKey)) return;
    seen.add(pairKey);
    const { confidence } = item;
    rows.push({
      relation,
      reason: String(item.reason ?? ''),
      sourceTitle: source.title,
      otherTitle: other.title,
      ...(typeof confidence === 'number' && Number.isFinite(confidence) ? { confidence } : {}),
    });
  };
  for (const member of group.members) {
    const verdicts = Array.isArray(member.source?.conflict_verdicts)
      ? member.source.conflict_verdicts as Array<Record<string, unknown>>
      : [];
    for (const verdict of verdicts) {
      collect(member, verdict, resolveOtherMember(verdict, memberById, memberByTitle));
    }
    for (const item of member.alignment ?? []) {
      collect(member, item, resolveOtherMember(item, memberById, memberByTitle));
    }
  }
  return rows;
}

/** 组卡判定框单行归纳的结论 key（i18n：groupVerdictConflict/Same/Likely/Hierarchy/Mixed）。 */
export type PairwiseVerdictConclusion = 'conflict' | 'same' | 'likely' | 'hierarchy' | 'mixed';

/** 组卡判定框的单行判定摘要（归纳去重后的 pairwise 判定）。 */
export interface PairwiseVerdictSummary {
  conclusionKey: PairwiseVerdictConclusion;
  /** 出现过的判定关系（去重、保持首次出现次序；mixed 文案以 alignmentRelation.* 插值展示） */
  relations: string[];
  /** 判定置信区间（数据源未携带置信时缺省） */
  minConfidence?: number;
  maxConfidence?: number;
  /** title 悬浮的逐对完整分析：每对 = 双方标题 + 完整 reason，换行连接 */
  detail: string;
}

/** 归纳去重后的 pairwise 判定为单行摘要：结论按关系集合的优先级收敛
 *  （含 conflict → conflict；含 narrow/broad → hierarchy；仅 exact_match 或
 *  close_match 与 exact_match 混合 → same；仅 close_match → likely；其余 → mixed），
 *  置信取全部判定对的最小~最大区间，detail 保留逐对完整分析。
 *  空集合返回 null（组卡不渲染归纳行）。 */
export function summarizePairwiseVerdicts(verdicts: readonly PairwiseVerdict[]): PairwiseVerdictSummary | null {
  if (verdicts.length === 0) return null;
  const relations: string[] = [];
  for (const verdict of verdicts) {
    if (!relations.includes(verdict.relation)) relations.push(verdict.relation);
  }
  const has = (relation: string) => relations.includes(relation);
  const isMatchRelation = (relation: string) => relation === 'exact_match' || relation === 'close_match';
  let conclusionKey: PairwiseVerdictConclusion;
  if (has('conflict')) conclusionKey = 'conflict';
  else if (has('narrow') || has('broad')) conclusionKey = 'hierarchy';
  else if (relations.every(isMatchRelation)) conclusionKey = relations.includes('exact_match') ? 'same' : 'likely';
  else conclusionKey = 'mixed';
  const confidences = verdicts
    .map((row) => row.confidence)
    .filter((value): value is number => typeof value === 'number');
  const detail = verdicts
    .map((row) => `「${row.sourceTitle}」 × 「${row.otherTitle}」${row.reason ? `：${row.reason}` : ''}`)
    .join('\n');
  return {
    conclusionKey,
    relations,
    ...(confidences.length > 0
      ? { minConfidence: Math.min(...confidences), maxConfidence: Math.max(...confidences) }
      : {}),
    detail,
  };
}

/** 置信区间展示值：两端相同只显单值（0.9~0.9 → "0.9"），两位小数去尾零。 */
export function formatConfidenceRange(min: number, max: number): string {
  const format = (value: number) => String(parseFloat(value.toFixed(2)));
  const low = format(min);
  const high = format(max);
  return low === high ? low : `${low}~${high}`;
}

// ---- 组卡「自行撰写」定裁执行计划（次序契约） ----

/** 执行计划单步：retire 退役成员；update 以壳成员为载体改写 content 并写待澄清
 *  决策标记。 */
export interface GroupCustomStep {
  kind: 'retire' | 'update';
  assetId: string;
  /** update 步骤：改写后的统一定义（壳成员 content） */
  content?: string;
  /** update 步骤：待澄清决策标记（clarify_done） */
  clarifyDone?: boolean;
  /** update 步骤：审计结论（clarify_resolution） */
  clarifyResolution?: string;
}

/** 组卡「自行撰写」定裁执行计划：非壳成员（members[1:]）逐个退役，最后一步
 *  update 壳成员 members[0]。次序契约——update 必须在退役**之后**：退役先把
 *  同伴清走（重判无噪音），且壳成员此时仍是 candidate（后端 update_candidate
 *  对非 candidate/approved 拒写；壳成员是改写定义的载体，先退役再 update 会
 *  被拒、用户定义丢失）。
 *
 * Args:
 *   members: 组内成员（组卡仅 member_count > 1 渲染，单成员防御性退化为只 update）。
 *   customText: 用户撰写的统一定义。
 *   clarifyResolution: 审计结论文案（locale 渲染后传入）。
 * Returns:
 *   按执行次序排列的计划步骤；空成员返回空计划。 */
export function groupCustomPlan(
  members: readonly PairwiseVerdictMember[],
  customText: string,
  clarifyResolution: string,
): GroupCustomStep[] {
  const shell = members[0];
  if (!shell) return [];
  return [
    ...members.slice(1).map((member): GroupCustomStep => ({ kind: 'retire', assetId: member.asset_id })),
    { kind: 'update', assetId: shell.asset_id, content: customText, clarifyDone: true, clarifyResolution },
  ];
}

// ---- 待审核页签的列表 total 选取（分页页数基准） ----

/** 列表响应的最小结构（``AssetListResult`` 的 total 字段，结构兼容）。 */
export interface AssetListTotalLike {
  total: number;
  filtered_total?: number;
}

/** 页签列表的 total 选取：待审核页签（exclude_pending=1 请求）的 total 是排除前
 * 全量（页签计数语义），而分页窗口切在过滤后行集上——算页数必须用过滤后行数
 * filtered_total，否则尾部出现空页。字段缺失（后端未上线/旧响应）回退 total；
 * 其余页签（total 与行集同口径）原样用 total。 */
export function assetListTotal(result: AssetListTotalLike, excludePending: boolean): number {
  if (!excludePending) return result.total;
  return typeof result.filtered_total === 'number' ? result.filtered_total : result.total;
}

// ---- 「全部」页签评审条目组合：待澄清分组组卡置前 + 平面列表成员去重 ----

/** 组合条目中平面行/组内成员的最小结构（即 KnowledgeAsset，结构兼容）。 */
export interface ReviewEntryAssetLike {
  asset_id: string;
  asset_type?: string;
}

export interface ComposeReviewEntriesOptions {
  /** true：待澄清分组组合进条目列表（组卡置前 + 组内成员去重）；false：平面散卡原样 */
  compose: boolean;
  /** 非空时组内任一成员 asset_type 命中才整组保留（组是决策单元，不拆）；散卡的
   *  类型过滤由服务端参数完成，本函数不对散卡过滤 */
  typeFilter?: string;
}

/** 「全部」页签的评审条目组合（返回与组件内 ReviewEntry 同形，泛型透传调用方的
 *  资产/分组类型）：待澄清分组（grouped=1&resolution_pending=1 响应，组内含非
 *  pending 的锚点成员）以组卡置于最前并保持接口组序，平面列表去除所有已渲染组内
 *  成员（按 asset_id，含锚点成员）后按原序接后——同一候选不得既进组卡又以散卡
 *  重复渲染。member_count===1 的组降级散卡（与待澄清页签降级一致），成员同样去重。
 *  compose=false 或 pendingGroups 为空 → 平面散卡原样（现状行为）。
 *  typeFilter 非空时组内任一成员 asset_type 命中才整组保留，无命中整组不渲染；
 *  散卡不做本函数过滤（服务端已按行过滤）。
 *
 * Args:
 *   flatAssets: 平面列表当前页（服务端分页与类型过滤后的行序）。
 *   pendingGroups: 待澄清分组（保持接口返回序）。
 *   options.compose: 是否组合待澄清分组；options.typeFilter: 类型筛选（空 = 不过滤）。
 * Returns:
 *   组卡（key = group-<title>）/ 散卡（key = asset_id）条目列表。 */
export function composeReviewEntries<
  A extends ReviewEntryAssetLike,
  G extends { members: A[]; member_count: number; title?: string },
>(
  flatAssets: readonly A[],
  pendingGroups: readonly G[],
  options: ComposeReviewEntriesOptions,
): Array<{ key: string; kind: 'group'; group: G } | { key: string; kind: 'asset'; asset: A }> {
  if (!options.compose || pendingGroups.length === 0) {
    return flatAssets.map((asset): { key: string; kind: 'asset'; asset: A } =>
      ({ key: asset.asset_id, kind: 'asset', asset }));
  }
  const typeFilter = options.typeFilter ?? '';
  const entries: Array<{ key: string; kind: 'group'; group: G } | { key: string; kind: 'asset'; asset: A }> = [];
  const composedIds = new Set<string>();
  for (const group of pendingGroups) {
    // 组是决策单元：任一成员类型命中即整组保留（不拆），无命中整组不渲染
    if (typeFilter && !group.members.some((member) => member.asset_type === typeFilter)) continue;
    if (group.member_count > 1) {
      for (const member of group.members) composedIds.add(member.asset_id);
      entries.push({ key: `group-${group.title}`, kind: 'group', group });
      continue;
    }
    // 单成员组降级散卡，成员同样从平面列表去重
    for (const member of group.members) {
      composedIds.add(member.asset_id);
      entries.push({ key: member.asset_id, kind: 'asset', asset: member });
    }
  }
  // 平面列表去除所有已渲染组内成员后按原序接后；composedIds 同时兜底平面页自身的
  // 重复 id（服务端分页正常不产生，防御性去重）
  for (const asset of flatAssets) {
    if (composedIds.has(asset.asset_id)) continue;
    composedIds.add(asset.asset_id);
    entries.push({ key: asset.asset_id, kind: 'asset', asset });
  }
  return entries;
}
