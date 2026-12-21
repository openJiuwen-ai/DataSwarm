// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
/** 知识库管理页：文档接入 → 文档管理（状态/重抽取/删除）→ 候选审核（判定情形 → 前置流程 → 普通审核卡）。
 * 评审页最终形态：候选按判定情形分流——同词多义/口径冲突成组走「含义选择」，
 * 上下位（narrow/broad）、疑似同一概念（close_match 可对齐）、拿不准的判不同
 * （independent alert：确认为独立条目 / 视为同一概念）与同名冲突统一进判定框
 * （多决策段竖排；上下位「是」开编辑抽屉改写定义、「否」按独立条目继续——决策完成写
 * clarify_done + clarify_resolution，后端待澄清目录据此放行已完成决策的候选；
 * 决策段渲染门含 !clarify_done，刷新回拉的 verdict 数据不再重渲染诱导重复点击）；
 * 候选卡按钮行三按钮恒在场（发布/编辑/退役，普通卡与组卡同构）：不可发布时发布置灰
 * 并以 title 说明原因、不做隐藏（待澄清未完成 / 规则映射空 scope / 组定裁前，后端
 * transition 守卫兜底）；【待审核】页签以 exclude_pending=1 与待澄清目录互斥分区，
 * 规则空 scope 的缺失/后果/两种修改路径直接展开为可见文本（编辑走卡片底部按钮行），
 * 无歧义/已决策即普通审核卡（勾选框 + 按钮行）；
 * 「待澄清」目录以 grouped=1&resolution_pending=1 拉取组卡+单卡混合列表（角标 = pending_count）；
 * 「全部」页签并行拉取同一分组，把待澄清候选组合为组卡置前（组内成员从平面列表
 * 去重，composeReviewEntries 纯逻辑单测钉住），散卡待澄清行按行内标记渲染徽章。
 * 文档管理体验：状态徽章/失败批次提示/删除确认/断点重跑；
 * 列表服务端分页与筛选下推（候选量随文档蒸馏持续增长，不做前端全量渲染），
 * 视觉沿用 DataSwarm shared ui（KpiCard/Panel/Badge/Table/Pagination）+ lucide 图标。 */
import { useCallback, useEffect, useId, useMemo, useRef, useState } from 'react';
import { Badge, Button, Empty, KpiCard, Panel, RefreshButton, Table, inputClass } from '../../_shared/ui';
import { Pagination } from '../../../components/ui/Pagination/Pagination';
import {
  ExtractionAdmissionError, knowledgeApi, type KnowledgeAsset, type KnowledgeAssetGroup, type KnowledgeDocument, type RetiredSource,
} from '../api/knowledgeApi';
import { glossaryApi } from '../api/glossaryApi';
import { metricsV2Api, type V2MetricListItem } from '../../metricsV2/api';
import type { TermDef } from '../types/dashboard';
import { KnowledgeAssetFormDrawer } from './KnowledgeAssetFormDrawer';
import {
  assetListTotal, collectPairwiseVerdicts, composeReviewEntries, findIndependentAlertItem, formatConfidenceRange,
  groupCustomPlan, isAlignCandidate, isClarifyDecided, resolveAuthorityTransition,
  settledNameConflicts, summarizePairwiseVerdicts, type PairwiseVerdictSummary, type ReviewSourceLike,
} from './knowledgeReviewLogic';
import { AlertTriangle, Archive, BookOpen, Check, Copy, FileText, History, Pencil, ShieldCheck, TrendingUp, Upload, X } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { writeClipboard } from '../../trajectory/primitives/clipboard';
import { getCurrentDatasourceWorkspaceId, useDatasourceWorkspaceStore } from '../../../stores/datasourceWorkspaceStore';

/** 一键复制小图标：常显灰色 Copy，点击变 ✓/×（1.5s 恢复），hover 提示可复制 */
function CopyButton({ value, label }: { value: string; label: string }) {
  const { t } = useTranslation();
  const [state, setState] = useState<'idle' | 'ok' | 'fail'>('idle');
  useEffect(() => {
    if (state === 'idle') return;
    const timer = window.setTimeout(() => setState('idle'), 1500);
    return () => window.clearTimeout(timer);
  }, [state]);
  return (
    <button type="button"
      className="shrink-0 rounded p-0.5 text-text-muted opacity-50 transition-colors hover:bg-secondary hover:text-text hover:opacity-100"
      title={state === 'ok'
        ? t('knowledge.list.copyOk')
        : state === 'fail' ? t('knowledge.list.copyFail') : t('knowledge.list.copyHint', { label })}
      aria-label={t('knowledge.list.copyAria', { label })}
      onClick={async () => {
        setState(await writeClipboard(value) ? 'ok' : 'fail');
      }}>
      {state === 'ok' ? <Check size={12} className="text-ok" />
        : state === 'fail' ? <X size={12} className="text-danger" />
        : <Copy size={12} />}
    </button>
  );
}

const ASSET_STATUS: Record<string, { tone: 'info' | 'warn' | 'success' | 'neutral'; bar: string }> = {
  candidate: { tone: 'info', bar: 'border-l-text-link' },
  published: { tone: 'success', bar: 'border-l-[var(--color-feedback-success)]' },
  outdated: { tone: 'warn', bar: 'border-l-warn' },
  retired: { tone: 'neutral', bar: 'border-l-border' },
};

/** 展示态归一：approved 是兼容中间态（新流程不再产生，存量/外部调用才有），
 *  前端呈现（徽章/文案/筛选计数）一律归入「待审核」；发布等动作仍按原状态判定。 */
const displayStatus = (status: string) => (status === 'approved' ? 'candidate' : status);

const EXTRACTION_STATUS: Record<string, { tone: 'success' | 'warn' | 'danger' | 'neutral' | 'info' }> = {
  queued: { tone: 'info' },
  running: { tone: 'info' },
  complete: { tone: 'success' },
  partial: { tone: 'warn' },
  failed: { tone: 'danger' },
};

// Entity 已降级为 term（业务概念走术语治理线），知识资产类型不再包含 entity
const ASSET_TYPES = ['term', 'metric', 'rule', 'mapping', 'example'] as const;
const ASSET_TYPE_ICON: Record<string, typeof BookOpen> = {
  term: BookOpen, metric: TrendingUp, rule: ShieldCheck, mapping: TrendingUp, example: BookOpen,
};

/** 冲突 kind → 客户可读的标题与处理指引；kind 取值对齐后端 store.conflicts 的输出，
 *  未知 kind 走兜底文案（不向界面暴露枚举名）。
 *  document_definition_conflict（同名候选撞口径）：评审阶段 peer 由组卡判定框渲染；
 *  peer 全为已发布时组卡承载不了，由单卡统一确认段定裁（settledNameConflicts）；
 *  existing_term_conflict（同名异义 vs 既有术语）由「与既有术语同名」选项定裁段渲染。 */
const CONFLICT_VIEWS: Record<string, string> = {
  existing_metric_requires_alignment: 'existingMetric',
};
const ASSET_PAGE_SIZE_DEFAULT = 10;
const DOC_PAGE_SIZE_DEFAULT = 10;

/** 上传历史条目：每份文件一条，失败时带原因；localStorage 持久化，超出截断旧记录。 */
type UploadHistoryEntry = { name: string; ok: boolean; message: string; at: string };
const UPLOAD_HISTORY_KEY = 'knowledge.uploadHistory';
const UPLOAD_HISTORY_MAX = 500;

function loadUploadHistory(workspaceId: string): UploadHistoryEntry[] {
  try {
    const raw = window.localStorage.getItem(`${UPLOAD_HISTORY_KEY}.${workspaceId}`);
    const parsed = raw ? JSON.parse(raw) as unknown : null;
    return Array.isArray(parsed)
      ? parsed.filter((item): item is UploadHistoryEntry =>
        !!item && typeof item === 'object' && typeof (item as UploadHistoryEntry).name === 'string')
      : [];
  } catch { return []; }
}

function saveUploadHistory(entries: UploadHistoryEntry[], workspaceId: string): void {
  try { window.localStorage.setItem(`${UPLOAD_HISTORY_KEY}.${workspaceId}`, JSON.stringify(entries)); } catch { /* 存满/禁用时静默丢弃 */ }
}

type AlignmentItem = NonNullable<KnowledgeAsset['alignment']>[number];

/** 评审列表条目：组卡（同词多义/口径冲突）或单卡。 */
type ReviewEntry = { key: string; kind: 'group'; group: KnowledgeAssetGroup }
  | { key: string; kind: 'asset'; asset: KnowledgeAsset };

/** 组卡判定框的 pairwise 判定单行归纳：双通道（conflict_verdicts ∪ alignment 投影）
 *  归一去重后收敛为一条决策结论（置信区间 + title 悬浮逐对完整分析）；
 *  count 用组内成员数、结论短语与 mixed 的 relations 插值由模板承担。
 *  纯逻辑在 knowledgeReviewLogic.ts（node --test 钉回归），组件只做委托渲染。 */
function groupPairwiseVerdicts(group: KnowledgeAssetGroup): PairwiseVerdictSummary | null {
  return summarizePairwiseVerdicts(collectPairwiseVerdicts(group));
}

/** 判定结论 → 单行文案 i18n key（mixed 走 groupVerdictMixed 的 relations 插值）。 */
const VERDICT_CONCLUSION_TKEY: Record<string, string> = {
  conflict: 'groupVerdictConflict',
  same: 'groupVerdictSame',
  likely: 'groupVerdictLikely',
  hierarchy: 'groupVerdictHierarchy',
};

/** existing_term_conflict 对方的判定原因：conflict_verdicts / alignment 投影中
 *  指向冲突对方（asset_id 可能带 term_knowledge_ 前缀）的条目，取首个非空
 *  reason；无判定文本返回空串（标题行单独呈现）。 */
function conflictPeerReason(asset: KnowledgeAsset, peerId: string): string {
  const bareId = peerId.replace(/^term_knowledge_/, '');
  const verdicts = Array.isArray(asset.source?.conflict_verdicts)
    ? asset.source.conflict_verdicts as Array<{ other_id?: unknown; reason?: unknown }>
    : [];
  for (const verdict of verdicts) {
    const otherBare = String(verdict.other_id ?? '').replace(/^term_knowledge_/, '');
    if ((otherBare === bareId || otherBare === peerId) && verdict.reason) return String(verdict.reason);
  }
  for (const item of asset.alignment ?? []) {
    const otherBare = String(item.other_id ?? '').replace(/^term_knowledge_/, '');
    if ((otherBare === bareId || otherBare === peerId) && item.reason) return item.reason;
  }
  return '';
}

/** 组卡（同词多义/口径冲突，成员>1）：蓝色左竖线 + 组头「{标题}」，
 *  内嵌「判定结果与建议处置」框——浅色冲突说明行 + 组内 pairwise 判定单行归纳
 *  （结论短语 · 置信区间，title 悬浮逐对完整分析，渲染在所有选项之前）+ 单选保留
 *  一个成员（含来源行）或自行撰写定义，「下一步」执行定裁（见
 *  applyGroupResolution），完成后保留者回归普通审核卡。
 *  卡片底部标准按钮行与普通审核卡同构（发布/编辑/退役恒在场）：定裁前发布
 *  置灰（title 说明原因，不隐藏）；编辑作用于单选选中的成员——未选成员
 *  前无可编辑对象；退役不依赖单选，直接退役本组全部成员（与『下一步』定裁
 *  互为替代出口：定裁保留一条，退役整组下线）。 */
function GroupClarifyCard({ group, busy, onNext, onEditMember, onRetireAll }: {
  group: KnowledgeAssetGroup;
  busy: boolean;
  onNext: (group: KnowledgeAssetGroup, pick: string, customText: string) => void;
  onEditMember: (member: KnowledgeAsset) => void;
  onRetireAll: (group: KnowledgeAssetGroup) => void;
}) {
  const { t } = useTranslation();
  const radioGroup = useId();
  const [pick, setPick] = useState('');
  const [customText, setCustomText] = useState('');
  const customPicked = pick === 'custom';
  // 单选选中的成员（「自行撰写」不是成员）：编辑按钮的作用对象，未选成员前编辑置灰
  const pickedMember = group.members.find((member) => member.asset_id === pick) ?? null;
  const canSubmit = !!pick && (!customPicked || customText.trim().length > 0);
  // 徽章行只渲染待澄清分区徽章 + 类型（成员类型去重）；状态徽章不渲染——待澄清与
  // 待审核互斥分区，组卡成员恒为候选（approved 归一也是待审核），渲染即矛盾；
  // 组卡徽章无条件渲染（组卡也出现在「全部」页签的组合列表）
  const memberTypes = [...new Set(group.members.map((member) => member.asset_type))];
  const verdictSummary = groupPairwiseVerdicts(group);
  return (
    <article
      className="rounded-lg border border-border border-l-4 border-l-text-link bg-panel/30 p-4 transition-colors hover:bg-panel/60">
      <div className="flex flex-wrap items-center gap-2">
        <BookOpen size={15} className="shrink-0 text-text-muted" />
        <span className="text-sm font-medium text-text-strong">{group.title}</span>
        <Badge tone="warn">{t('knowledge.filter.pendingClarify')}</Badge>
        {memberTypes.map((type) => (
          <Badge key={type} tone="neutral">
            {(ASSET_TYPES as readonly string[]).includes(type) ? t(`knowledge.type.${type}`) : type}
          </Badge>
        ))}
      </div>
      <div className="mt-3 space-y-2 rounded-lg border border-warn bg-warn-subtle px-3 py-2.5">
        <p className="flex items-center gap-1.5 text-xs font-medium text-warn">
          <AlertTriangle size={13} className="shrink-0" />
          {t('knowledge.list.groupVerdictHeader')}
        </p>
        {verdictSummary && (
          <p className="text-xs leading-relaxed text-text-muted" title={verdictSummary.detail}>
            {t('knowledge.list.groupVerdictSummary', {
              count: group.members.length,
              conclusion: verdictSummary.conclusionKey === 'mixed'
                ? t('knowledge.list.groupVerdictMixed', {
                  relations: verdictSummary.relations
                    .map((relation) => t(`knowledge.list.alignmentRelation.${relation}`))
                    .join(t('knowledge.list.nameJoin')),
                })
                : t(`knowledge.list.${VERDICT_CONCLUSION_TKEY[verdictSummary.conclusionKey]}`),
              confidence: verdictSummary.minConfidence === undefined
                ? ''
                : t('knowledge.list.groupVerdictConfidence', {
                  value: formatConfidenceRange(verdictSummary.minConfidence, verdictSummary.maxConfidence ?? verdictSummary.minConfidence),
                }),
            })}
          </p>
        )}
        {group.members.map((member) => {
          const sourceName = docDisplayName(member.source?.name);
          return (
            <label key={member.asset_id} className="flex cursor-pointer items-start gap-2 text-xs">
              <input type="radio" className="mt-0.5" name={`group-pick-${radioGroup}`}
                checked={pick === member.asset_id} onChange={() => setPick(member.asset_id)} />
              <span className="min-w-0">
                <span className="block line-clamp-1 font-medium text-text" title={member.content}>
                  {t('knowledge.list.groupKeepOption')}{member.content}
                </span>
                {sourceName && (
                  <span className="mt-0.5 block text-text-tertiary">
                    {t('knowledge.list.groupSource', { document: sourceName })}
                  </span>
                )}
              </span>
            </label>
          );
        })}
        <label className="flex cursor-pointer items-start gap-2 text-xs">
          <input type="radio" className="mt-0.5" name={`group-pick-${radioGroup}`}
            checked={customPicked} onChange={() => setPick('custom')} />
          <span className="min-w-0 font-medium text-text">{t('knowledge.list.groupCustomOption')}</span>
        </label>
        {customPicked && (
          <textarea className={`${inputClass} h-28`} value={customText}
            placeholder={t('knowledge.list.groupCustomPlaceholder')}
            onChange={(e) => setCustomText(e.target.value)} />
        )}
        <div>
          <Button size="xs" disabled={busy || !canSubmit} title={t('knowledge.list.groupNextBtnHint')}
            onClick={() => onNext(group, pick, customText.trim())}>
            {t('knowledge.list.groupNextBtn')}
          </Button>
        </div>
      </div>
      {/* 标准按钮行（与普通审核卡同构，三按钮恒在场）：定裁前发布置灰（title 说明原因，
          不隐藏），完成定裁刷新后保留者落回普通单卡、发布恢复可用；编辑作用于
          单选选中的成员——未选成员前无可编辑对象；退役不依赖单选，整组下线 */}
      <div className="mt-3 flex flex-wrap items-center gap-2">
        <Button size="xs" variant="primary" disabled
          title={t('knowledge.list.publishBlockedGroup')}>
          {t('knowledge.action.publish')}
        </Button>
        <Button size="xs" disabled={busy || !pickedMember}
          title={pickedMember ? t('knowledge.list.groupEditBtnHint') : t('knowledge.list.groupPickFirstHint')}
          onClick={() => { if (pickedMember) onEditMember(pickedMember); }}>
          <Pencil size={12} className="mr-1 inline" />{t('knowledge.list.editBtn')}
        </Button>
        <Button size="xs" className="ml-auto" disabled={busy}
          title={t('knowledge.list.groupRetireBtnHint')}
          onClick={() => onRetireAll(group)}>
          <Archive size={12} className="mr-1 inline" />{t('knowledge.list.retireBtn')}
        </Button>
      </div>
    </article>
  );
}

// isAlignCandidate / alignCandidatesOf / resolveAuthorityTransition：
// 评审定裁纯逻辑在 knowledgeReviewLogic.ts（node --test 钉住回归）

function formatTime(value: string): string {
  return (value || '').slice(0, 16).replace('T', ' ');
}

/** 上传历史时间：ISO 存储按浏览器本地时区展示（北京时间），不用 UTC 截断。 */
function formatLocalTime(value: string): string {
  const date = new Date(value);
  return Number.isNaN(date.getTime())
    ? formatTime(value)
    : date.toLocaleString(undefined, { year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hour12: false });
}

/** 展示文档名：剥去上传侧防重名的 sha 前缀（710e1a8bf1ad9a953d18-制度.md → 制度.md）。 */
function docDisplayName(name: unknown): string {
  const value = typeof name === 'string' ? name : '';
  return value.replace(/^[0-9a-f]{20}-/, '');
}

const APPLICABILITY_KEYS = ['metric_keys', 'term_ids', 'entity_ids', 'column_ids', 'table_ids', 'dimensions', 'scenarios'];

/** 发布门禁预检查：规则需适用范围或全空间声明；映射需物理目标。 */
function publishGateHint(asset: KnowledgeAsset, catalogEmpty = false): string {
  const scope = (asset.scope ?? {}) as Record<string, unknown>;
  if (asset.asset_type === 'rule') {
    if (scope.workspace_wide === true) return '';
    if (APPLICABILITY_KEYS.some((key) => Array.isArray(scope[key]) && (scope[key] as unknown[]).length)) return '';
    return catalogEmpty ? 'ruleNoCatalog' : 'ruleNoScope';
  }
  if (asset.asset_type === 'mapping') {
    if (['column_ids', 'table_ids', 'physical_associations'].some((key) => Array.isArray(scope[key]) && (scope[key] as unknown[]).length)) return '';
    return 'mappingNoTarget';
  }
  return '';
}

export function KnowledgeReviewPage({ section }: { section: 'documents' | 'review' }) {
  const { t } = useTranslation();
  const [assets, setAssets] = useState<KnowledgeAsset[]>([]);
  const [assetTotal, setAssetTotal] = useState(0);
  const [statusCounts, setStatusCounts] = useState<Record<string, number>>({});
  const [typeCounts, setTypeCounts] = useState<Record<string, number>>({});
  // 待澄清候选总数（工作空间候选全集，任意筛选下拉取的响应都携带）：【待澄清】页签角标；
  // 响应未携带（服务未重启/后端未上线）时为 null → 角标不渲染
  const [pendingCount, setPendingCount] = useState<number | null>(null);
  const [documents, setDocuments] = useState<KnowledgeDocument[]>([]);
  const [docTotal, setDocTotal] = useState(0);
  const [assetPage, setAssetPage] = useState(1);
  const [docPage, setDocPage] = useState(1);
  const [assetPageSize, setAssetPageSize] = useState(ASSET_PAGE_SIZE_DEFAULT);
  const [docPageSize, setDocPageSize] = useState(DOC_PAGE_SIZE_DEFAULT);
  const [selectedDocs, setSelectedDocs] = useState<Set<string>>(new Set());
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState('');
  const [resolution, setResolution] = useState<Record<string, string>>({});
  // 「待澄清」目录的分组响应（grouped=1&resolution_pending=1）；逐候选响应下为空数组
  const [groups, setGroups] = useState<KnowledgeAssetGroup[]>([]);
  // 「全部」页签组卡组合用的待澄清分组（与平面列表并行拉取）：端点未上线/请求失败
  // 静默降级空数组，不阻断平面列表渲染；非「全部」页签恒为空数组
  const [pendingGroups, setPendingGroups] = useState<KnowledgeAssetGroup[]>([]);
  // 单卡判定框「否」（独立保留/不改写）后的本地已决策标记：刷新前的即时隐藏；
  // 持久化由 dismissClarify 落库（clarify_done + clarify_resolution）
  const [clarifyDismissed, setClarifyDismissed] = useState<Record<string, true>>({});
  // 上下位判定框「是」（需要细化）进入的编辑抽屉：条目标题暂存，
  // 保存成功后给出「判定将自动重跑」反馈（取消关闭则清空、不提示）
  const [clarifyEditing, setClarifyEditing] = useState('');
  // 同名异义 vs 既有术语定裁段的选择（candidate/existing/custom）与自定义草稿（逐卡记录，定裁成功后清除）
  const [existingTermPicks, setExistingTermPicks] = useState<Record<string, string>>({});
  const [existingTermDrafts, setExistingTermDrafts] = useState<Record<string, string>>({});
  const [statusFilter, setStatusFilter] = useState<string>('all');
  const [typeFilter, setTypeFilter] = useState<string>('all');
  const [creating, setCreating] = useState(false);
  const [editing, setEditing] = useState<KnowledgeAsset | null>(null);
  const [selected, setSelected] = useState<Set<string>>(new Set());
  // 新工作空间没有指标/术语可绑定时，全空间生效是唯一合理选项——默认勾选并说人话
  const [catalogEmpty, setCatalogEmpty] = useState(false);
  const [dragOver, setDragOver] = useState(false);
  const [retiredSources, setRetiredSources] = useState<RetiredSource[]>([]);
  const [retiredDoc, setRetiredDoc] = useState('');
  const [glossaryTerms, setGlossaryTerms] = useState<TermDef[]>([]);
  const [modeledMetrics, setModeledMetrics] = useState<V2MetricListItem[]>([]);
  const fileInputRef = useRef<HTMLInputElement>(null);
  const workspaceId = useDatasourceWorkspaceStore((state) => state.currentWorkspaceId);
  const alive = useRef(true);
  const refreshSequence = useRef(0);
  useEffect(() => {
    alive.current = true;
    return () => { alive.current = false; refreshSequence.current += 1; };
  }, []);
  const isCurrent = () => alive.current && workspaceId === getCurrentDatasourceWorkspaceId();
  const [uploadHistory, setUploadHistory] = useState<UploadHistoryEntry[]>(() => loadUploadHistory(workspaceId));
  const [historyOpen, setHistoryOpen] = useState(false);

  const refresh = useCallback(async () => {
    if (!alive.current || workspaceId !== getCurrentDatasourceWorkspaceId()) return;
    const sequence = ++refreshSequence.current;
    const current = () => alive.current && sequence === refreshSequence.current
      && workspaceId === getCurrentDatasourceWorkspaceId();
    const clarify = statusFilter === 'pendingClarify';
    const results = await Promise.all([
      clarify
        // 待澄清目录：组卡+单卡混合列表（同标题 ∪ 同义判定链成组 + 各自单卡的待决策候选）。
        // grouped/resolution_pending 端点未上线时响应无 groups 字段——回退逐候选渲染。
        ? knowledgeApi.listAssets({
          type: typeFilter === 'all' ? undefined : typeFilter,
          page: assetPage, pageSize: assetPageSize,
          grouped: true, resolutionPending: true,
        })
        : knowledgeApi.listAssets({
          status: statusFilter === 'all' ? 'active' : statusFilter,
          type: typeFilter === 'all' ? undefined : typeFilter,
          page: assetPage, pageSize: assetPageSize,
          // 待审核页签排除待澄清条目（与待澄清目录互斥分区）；参数被忽略
          // （后端未上线）时按行内 resolution_pending 标记回退过滤
          excludePending: statusFilter === 'candidate' ? true : undefined,
        }),
      knowledgeApi.listDocuments({ page: docPage, pageSize: docPageSize }),
      // 「全部」页签并行拉取待澄清分组（组卡组合用，单次拉取上限 100 组）：请求失败
      // 静默降级 null → 空数组，组合函数按无分组回退散卡渲染（不阻断平面列表）
      !clarify && statusFilter === 'all'
        ? knowledgeApi.listAssets({ grouped: true, resolutionPending: true, pageSize: 100 }).catch(() => null)
        : Promise.resolve(null),
    ]).catch((error: unknown) => {
      if (current()) throw error;
      return null;
    });
    if (!results || !current()) return;
    const [assetResult, documentResult, pendingGroupResult] = results;
    const groupList = assetResult.groups ?? [];
    setGroups(groupList);
    setPendingGroups(pendingGroupResult?.groups ?? []);
    setAssets(statusFilter === 'candidate'
      ? (assetResult.assets ?? []).filter((asset) => !asset.resolution_pending)
      : assetResult.assets ?? []);
    setAssetTotal(clarify && groupList.length
      ? (assetResult.total_groups ?? groupList.length)
      : assetListTotal(assetResult, statusFilter === 'candidate'));
    setStatusCounts(assetResult.status_counts ?? {});
    setTypeCounts(assetResult.type_counts ?? {});
    setPendingCount(assetResult.pending_count ?? null);
    setDocuments(documentResult.documents);
    setDocTotal(documentResult.total);
    // 探测工作空间是否还没有任何可绑定目标（指标/术语）；查询失败时视为非空，避免误默认
    const [metricProbe, termProbe] = await Promise.allSettled([
      metricsV2Api.listMetrics(), glossaryApi.list(),
    ]);
    if (!current()) return;
    const metricCount = metricProbe.status === 'fulfilled' ? metricProbe.value.metrics.length : -1;
    const termCount = termProbe.status === 'fulfilled' ? termProbe.value.terms.length : -1;
    setCatalogEmpty(metricCount === 0 && termCount === 0);
    // 保留目录供权威对齐建议消费（术语→同名术语；指标→已建模同名指标）
    setModeledMetrics(metricProbe.status === 'fulfilled' ? metricProbe.value.metrics : []);
    setGlossaryTerms(termProbe.status === 'fulfilled' ? termProbe.value.terms : []);
  }, [statusFilter, typeFilter, assetPage, assetPageSize, docPage, docPageSize, workspaceId]);
  useEffect(() => {
    void refresh().catch((error: Error) => {
      if (alive.current && workspaceId === getCurrentDatasourceWorkspaceId()) setNotice(error.message);
    });
  }, [refresh, workspaceId]);
  useEffect(() => {
    const handler = (event: Event) => {
      if ((event as CustomEvent<string>).detail !== workspaceId) return;
      setUploadHistory(loadUploadHistory(workspaceId));
      void refresh().catch(() => {});
    };
    window.addEventListener('knowledge:uploaded', handler);
    return () => window.removeEventListener('knowledge:uploaded', handler);
  }, [workspaceId, refresh]);

  // 有排队/执行中的后台抽取时轮询列表（状态由服务端 worker 写回文档记录）
  const extractionActive = documents.some((doc) =>
    doc.extraction_status === 'queued' || doc.extraction_status === 'running');
  useEffect(() => {
    if (!extractionActive) return;
    const timer = window.setInterval(() => { void refresh().catch(() => {}); }, 3000);
    return () => window.clearInterval(timer);
  }, [extractionActive, refresh]);

  const loadRetiredSources = useCallback(async () => {
    try {
      const result = await knowledgeApi.retiredSources();
      if (alive.current && workspaceId === getCurrentDatasourceWorkspaceId()) setRetiredSources(result.sources);
    } catch {
      if (alive.current && workspaceId === getCurrentDatasourceWorkspaceId()) setRetiredSources([]);
    }
  }, [workspaceId]);

  useEffect(() => {
    if (statusFilter === 'retired') void loadRetiredSources();
    else { setRetiredSources([]); setRetiredDoc(''); }
  }, [statusFilter, loadRetiredSources]);

  const pickFilter = (setter: (value: string) => void) => (value: string) => {
    setAssetPage(1);  // 筛选变化回到第一页
    setSelected(new Set());
    setter(value);
  };

  /** 选择/拖入文件后立即解析入库（状态「未抽取」），多份按顺序上传；
   * 逐份结果（含失败原因）只进上传历史，notice 只留一句汇总。 */
  const uploadFiles = async (picked: File[]) => {
    if (!picked.length) return;
    setBusy(true);
    setNotice(t('knowledge.list.uploading', { count: picked.length }));
    const entries: UploadHistoryEntry[] = [];
    let imported = 0;
    try {
      for (const item of picked) {
        const at = new Date().toISOString();
        try {
          await knowledgeApi.upload(item, '', workspaceId);
          imported += 1;
          entries.push({ name: item.name, ok: true, message: '', at });
        } catch (error) {
          entries.push({
            name: item.name, ok: false, at,
            message: error instanceof Error ? error.message : t('knowledge.list.uploadFailed'),
          });
        }
        const latest = entries[entries.length - 1];
        saveUploadHistory([latest, ...loadUploadHistory(workspaceId)].slice(0, UPLOAD_HISTORY_MAX), workspaceId);
        window.dispatchEvent(new CustomEvent('knowledge:uploaded', { detail: workspaceId }));
      }
      if (!isCurrent()) return;
      setUploadHistory(loadUploadHistory(workspaceId));
      const failed = entries.length - imported;
      setNotice((imported ? t('knowledge.list.importDone', { count: imported }) : '')
        + (failed ? t('knowledge.list.uploadFailuresBrief', { count: failed }) : ''));
      await refresh().catch(() => {});
    } finally {
      if (isCurrent()) {
        if (fileInputRef.current) fileInputRef.current.value = '';
        setBusy(false);
      }
    }
  };

  /** 提交后台抽取：请求只负责入队，进度由文档状态轮询反映。 */
  const extractDocs = async (versionIds: string[], label = '') => {
    if (!versionIds.length) return;
    setBusy(true); setNotice('');
    try {
      let result;
      try {
        result = await knowledgeApi.extractBatch(versionIds, workspaceId);
      } catch (error) {
        if (!isCurrent()) return;
        if (!(error instanceof ExtractionAdmissionError)) throw error;
        if (error.decision === 'extraction_scope_too_large') {
          setNotice(t('knowledge.list.extractTooLarge', { count: error.estimatedBatches }));
          return;
        }
        if (!window.confirm(t('knowledge.list.extractCostConfirm', { count: error.estimatedBatches }))) return;
        result = await knowledgeApi.extractBatch(versionIds, workspaceId, error.fingerprint);
      }
      if (!isCurrent()) return;
      const running = result.skipped.filter((item) => item.reason === 'already_running').length;
      const missing = result.skipped.filter((item) => item.reason === 'not_found').length;
      setNotice(t(label ? 'knowledge.list.extractSubmittedNamed' : 'knowledge.list.extractSubmittedDocs',
        label ? { name: label } : { count: result.queued.length })
        + (running ? t('knowledge.list.extractRunningSkipped', { count: running }) : '')
        + (missing ? t('knowledge.list.extractMissing', { count: missing }) : '')
        + t('knowledge.list.extractTail'));
      setSelectedDocs(new Set());
      await refresh();
    } catch (error) {
      if (isCurrent()) setNotice(error instanceof ExtractionAdmissionError
        ? t(error.decision === 'extraction_scope_too_large'
          ? 'knowledge.list.extractTooLarge' : 'knowledge.list.extractEstimateChanged', { count: error.estimatedBatches })
        : error instanceof Error ? error.message : t('knowledge.list.extractSubmitFailed'));
    }
    finally { if (isCurrent()) setBusy(false); }
  };

  const removeDocument = async (doc: KnowledgeDocument) => {
    if (!window.confirm(t('knowledge.list.deleteDocConfirm', { name: doc.name }))) return;
    setBusy(true); setNotice('');
    try {
      const result = await knowledgeApi.deleteDocument(doc.version_id);
      setSelectedDocs((old) => {
        const next = new Set(old);
        next.delete(doc.version_id);
        return next;
      });
      setNotice(result.retire_failed.length
        ? t('knowledge.list.docDeletedWithFailures', {
          count: result.retired_candidates.length,
          failed: result.retire_failed.length,
        })
        : t('knowledge.list.docDeleted', { count: result.retired_candidates.length }));
      await refresh();
    } catch (error) { setNotice(error instanceof Error ? error.message : t('knowledge.list.deleteFailed')); }
    finally { setBusy(false); }
  };

  /** 权威对齐建议：术语→优先对齐同名（含别名）术语，否则默认新建；指标→对齐已建模同名指标；'' = 无建议。
   * 决定「新建术语」前实时刷新一次术语库——批量发布中前一条刚建的同名术语
   * （如两张表派生的同名 city 列）应改为对齐，否则撞别名。 */
  const suggestAuthority = useCallback(async (asset: KnowledgeAsset): Promise<string> => {
    const normalize = (value: string) => value.trim().toLowerCase();
    const candidateNames = [asset.title,
      ...((asset.source?.synonyms as string[]) ?? [])].map(normalize).filter(Boolean);
    const matchTerm = (terms: TermDef[]) => terms.find((term) => {
      const names = [term.name, ...(term.synonyms_list ?? [])].map(normalize);
      return candidateNames.some((name) => names.includes(name));
    });
    if (asset.asset_type === 'term') {
      const cached = matchTerm(glossaryTerms);
      if (cached) return `term:${cached.term_id}`;
      try {
        const fresh = await glossaryApi.list();
        setGlossaryTerms(fresh.terms ?? []);
        const live = matchTerm(fresh.terms ?? []);
        if (live) return `term:${live.term_id}`;
      } catch { /* 刷新失败按缓存判断，默认新建 */ }
      return 'create_new_term';
    }
    if (asset.asset_type === 'metric') {
      const match = modeledMetrics.find((metric) =>
        candidateNames.includes(normalize(metric.metric_key))
        || candidateNames.includes(normalize(metric.name)));
      return match ? `metric:${match.metric_key}` : '';
    }
    return '';
  }, [glossaryTerms, modeledMetrics]);

  /** 执行单条流转（含 term/metric 的对齐补充：留空自动采纳建议值）；失败抛错。
   * publish 允许从 candidate 直接发布（一次人工审核即发布的后端语义）；
   * update 写对齐后状态回到 candidate，无需补 approve。
   * 决策推导/写入形态在 knowledgeReviewLogic.resolveAuthorityTransition（单测钉住）：
   * 合并/新建的对齐定裁已由判定框流程（applyMergeYes / 普通卡默认）落库，这里
   * 只处理「处理结论」输入与残留决策的自愈。
   * resolution 取值顺序：decision.review → 用户输入 resolution[asset_id] →
   * source.clarify_resolution → resolutionFallback。后两级是延迟发布兜底：
   * 选项定裁流只落库不发布（applyExistingTermChoice / applyMergeYes），结论摘要
   * 存在 clarify_resolution，人工点发布时经此传入 transition——满足
   * conflict-resolution 发布门禁并留审计结论。 */
  const transitionOne = async (asset: KnowledgeAsset, action: 'publish' | 'retire', resolutionFallback = '') => {
    const userInput = resolution[asset.asset_id] ?? '';
    let decision = resolveAuthorityTransition(
      asset.asset_type,
      asset.alignment,
      undefined,
      asset.source as ReviewSourceLike | undefined,
      userInput,
    );
    if (decision.needsSuggest) {
      // 无机器建议 → 自动采纳对齐建议（同名术语优先，其次新建术语；指标需已建模），
      // 建议值仍走一次决策推导生成写入增量
      const suggested = await suggestAuthority(asset);
      decision = resolveAuthorityTransition(
        asset.asset_type,
        asset.alignment,
        undefined,
        asset.source as ReviewSourceLike | undefined,
        suggested,
      );
    }
    if (decision.sourcePatch) {
      await knowledgeApi.update(asset.asset_id, { source: decision.sourcePatch });
    }
    const clarifyResolution = typeof asset.source?.clarify_resolution === 'string'
      ? asset.source.clarify_resolution
      : '';
    await knowledgeApi.transition(
      asset.asset_id,
      action,
      decision.review || userInput || clarifyResolution || resolutionFallback,
    );
  };

  const act = async (asset: KnowledgeAsset, action: 'publish' | 'retire') => {
    setBusy(true); setNotice('');
    try {
      await transitionOne(asset, action);
      const verb = action === 'retire' ? t('knowledge.status.retired') : t('knowledge.status.published');
      setNotice(t('knowledge.list.actResult', { verb, title: asset.title }));
      await refresh();
    } catch (error) {
      setNotice(t('knowledge.list.actFailed', {
        title: asset.title,
        message: error instanceof Error ? error.message : t('knowledge.list.unknownError'),
      }));
    }
    finally { setBusy(false); }
  };

  /** 组卡定裁执行（下一步）：保留成员 X → 其余成员逐个退役，异标题成员退役前把
   *  {alias: 其标题, evidence_quote: 其证据原文} 追加进 X 的 source.alias_proposals
   *  （先读现值再拼接；提案失败计入提示不阻塞退役）；自己写 → 按 groupCustomPlan
   *  执行（次序契约单测钉住）：先退役非壳成员、最后以第一个成员为壳 update content
   *  + clarify_done + 审计结论（壳保持 candidate 才能写入口，证据链不动，后端按
   *  新内容自动重判）。完成后 refresh：保留者/壳成员回归普通审核卡。 */
  const applyGroupResolution = async (group: KnowledgeAssetGroup, pick: string, customText: string) => {
    setBusy(true); setNotice('');
    const failures: string[] = [];
    const fail = (error: unknown) => failures.push(
      error instanceof Error ? error.message : t('knowledge.list.unknownError'));
    let summary = '';
    if (pick === 'custom') {
      for (const step of groupCustomPlan(group.members, customText, t('knowledge.list.groupCustomResolution'))) {
        try {
          if (step.kind === 'retire') {
            await knowledgeApi.transition(step.assetId, 'retire', '');
          } else {
            // 改写 content 与 clarify_done/审计结论同一请求：后端按新内容自动重判，待澄清目录据标记放行
            await knowledgeApi.update(step.assetId, {
              content: step.content,
              source: { clarify_done: true, clarify_resolution: step.clarifyResolution ?? '' },
            });
          }
        }
        catch (error) { fail(error); }
      }
      const shell = group.members[0];
      if (shell) {
        summary = t('knowledge.list.groupCustomDone', { title: shell.title });
      }
    } else {
      const keep = group.members.find((member) => member.asset_id === pick) ?? group.members[0];
      // 先读现值再拼接：alias_proposals 每条 {alias, evidence_quote}（发布时并入术语别名）
      const proposals = Array.isArray(keep.source?.alias_proposals)
        ? [...(keep.source.alias_proposals as Array<{ alias: string; evidence_quote?: string }>)]
        : [];
      let retired = 0;
      // clarify_done 随别名提案同一读改写落库：后端 resolution_pending 据此放行已完成决策的候选
      let keepMarked = false;
      for (const member of group.members) {
        if (member.asset_id === keep.asset_id) continue;
        if (member.title !== keep.title) {
          proposals.push({
            alias: member.title,
            evidence_quote: typeof member.source?.evidence_quote === 'string' ? member.source.evidence_quote : '',
          });
          try {
            await knowledgeApi.update(keep.asset_id, { source: { alias_proposals: proposals, clarify_done: true } });
            keepMarked = true;
          }
          catch (error) { fail(error); }
        }
        try { await knowledgeApi.transition(member.asset_id, 'retire', ''); retired += 1; }
        catch (error) { fail(error); }
      }
      if (!keepMarked) {
        // 同标题组没有别名提案写入（如 CPD 两条同名候选），补一次仅标记的 update
        try { await knowledgeApi.update(keep.asset_id, { source: { clarify_done: true } }); }
        catch (error) { fail(error); }
      }
      summary = t('knowledge.list.groupKeptDone', { keep: keep.title, count: retired });
    }
    setNotice(summary + (failures.length
      ? t('knowledge.list.groupFailuresSuffix', { count: failures.length, failure: failures[0] })
      : ''));
    await refresh().catch(() => {});
    setBusy(false);
  };

  /** 组卡「退役」按钮：整组下线——退役本组全部成员，不依赖单选（与「下一步」
   *  定裁的保留-退役路径互为替代出口：定裁保留一条，退役全下线）。全退役后
   *  组整体消失，待澄清目录与平面列表刷新后不再出现；同名冲突与判定链随成员
   *  退役自动解除（后端按活跃状态实时重算）。 */
  const retireGroupAll = async (group: KnowledgeAssetGroup) => {
    setBusy(true); setNotice('');
    const failures: string[] = [];
    const fail = (error: unknown) => failures.push(
      error instanceof Error ? error.message : t('knowledge.list.unknownError'));
    let retired = 0;
    for (const member of group.members) {
      try { await knowledgeApi.transition(member.asset_id, 'retire', ''); retired += 1; }
      catch (error) { fail(error); }
    }
    setNotice(t('knowledge.list.groupRetiredAllDone', { count: retired })
      + (failures.length
        ? t('knowledge.list.groupFailuresSuffix', { count: failures.length, failure: failures[0] })
        : ''));
    await refresh().catch(() => {});
    setBusy(false);
  };

  /** 上下位（broad）「是」：退役本条改用既有条目。 */
  const applyHierarchyRetire = async (asset: KnowledgeAsset) => {
    setBusy(true); setNotice('');
    try {
      await knowledgeApi.transition(asset.asset_id, 'retire', '');
      setNotice(t('knowledge.list.actResult', { verb: t('knowledge.status.retired'), title: asset.title }));
      await refresh();
    } catch (error) {
      setNotice(t('knowledge.list.actFailed', {
        title: asset.title,
        message: error instanceof Error ? error.message : t('knowledge.list.unknownError'),
      }));
    } finally { setBusy(false); }
  };

  /** 同名异义 vs 既有术语（existing_term_conflict）选项定裁执行：
   *  保留既有条目 → 本候选退役（同名术语继续服务，结论摘要随 retire 落审计）；
   *  保留候选条目 → clarify_done + 定裁结论摘要（source.clarify_resolution）落库，
   *  条目回到待审核卡，发布保持显式人工动作——延迟发布时 clarify_resolution
   *  经 transitionOne 兜底传入 transition，满足 conflict-resolution 发布门禁；
   *  自己写 → 改写 content（证据链不动，后端自动重判）后走保留候选条目路径。 */
  const applyExistingTermChoice = async (asset: KnowledgeAsset, pick: string, customText: string) => {
    setBusy(true); setNotice('');
    try {
      if (pick === 'existing') {
        await knowledgeApi.transition(asset.asset_id, 'retire', t('knowledge.list.existingTermKeepExisting'));
        setNotice(t('knowledge.list.actResult', { verb: t('knowledge.status.retired'), title: asset.title }));
      } else {
        const source = {
          ...(asset.source ?? {}),
          clarify_done: true,
          clarify_resolution: t('knowledge.list.existingTermKeepCandidate'),
        };
        if (pick === 'custom') {
          await knowledgeApi.update(asset.asset_id, { content: customText, source });
        } else {
          await knowledgeApi.update(asset.asset_id, { source });
        }
        setNotice(t('knowledge.list.existingTermClarified', { title: asset.title }));
      }
      setExistingTermPicks((old) => { const next = { ...old }; delete next[asset.asset_id]; return next; });
      setExistingTermDrafts((old) => { const next = { ...old }; delete next[asset.asset_id]; return next; });
      await refresh();
    } catch (error) {
      setNotice(t('knowledge.list.actFailed', {
        title: asset.title,
        message: error instanceof Error ? error.message : t('knowledge.list.unknownError'),
      }));
    } finally { setBusy(false); }
  };

  /** 疑似同一概念「是」：定裁落库（alignment_ref = term:<id> + clarify_done +
   *  clarify_resolution = 对齐目标）后条目回到待审核卡，发布保持显式人工动作——
   *  延迟发布时对齐目标经 transitionOne 兜底传入 transition 满足同名门禁，
   *  后端对齐发布会把候选 scope/别名并入既有术语。
   *  决策互斥落库：写 alignment_ref 时清掉 alignment_decision（source 为合并语义）。 */
  const applyMergeYes = async (asset: KnowledgeAsset, item: AlignmentItem) => {
    const ref = `term:${item.other_id}`;
    setBusy(true); setNotice('');
    try {
      const source = { ...(asset.source ?? {}) };
      source.alignment_ref = ref;
      source.clarify_done = true;
      source.clarify_resolution = ref;
      delete source.alignment_decision;
      await knowledgeApi.update(asset.asset_id, { source });
      setNotice(t('knowledge.list.mergeDone', { title: asset.title, other: item.other_name ?? '' }));
      await refresh();
    } catch (error) {
      setNotice(t('knowledge.list.actFailed', {
        title: asset.title,
        message: error instanceof Error ? error.message : t('knowledge.list.unknownError'),
      }));
    } finally { setBusy(false); }
  };

  /** 判定框「否」：按独立条目继续——本地已决策标记让卡片立即回归普通审核卡，
   *  同一请求落库 clarify_done + clarify_resolution（审计结论；后端待澄清目录据
   *  标记放行），随后 refresh 让条目离开待澄清目录、回归普通审核卡。
   *  busy 门禁与紧随的发布/退役互斥，避免并发写撞候选并发守卫。 */
  const dismissClarify = async (assetId: string) => {
    setClarifyDismissed((old) => ({ ...old, [assetId]: true }));
    setBusy(true);
    try {
      await knowledgeApi.update(assetId, {
        source: { clarify_done: true, clarify_resolution: t('knowledge.list.clarifyIndependentResolution') },
      });
      await refresh();
    } catch (error) {
      setNotice(error instanceof Error ? error.message : t('knowledge.list.unknownError'));
    } finally { setBusy(false); }
  };

  /** 独立确认段「确认为独立条目」：clarify_done + 审计结论同一请求落库后条目
   *  回归待审核普通卡。对方判定不改动——双向调和由后端读时补偿
   *  （store._verdict_blocks），对方侧同 relation 的孤立 alert 自然解除。 */
  const applyIndependentConfirm = async (asset: KnowledgeAsset, item: AlignmentItem) => {
    setBusy(true); setNotice('');
    try {
      await knowledgeApi.update(asset.asset_id, {
        source: {
          ...(asset.source ?? {}),
          clarify_done: true,
          clarify_resolution: t('knowledge.list.independentConfirmResolution'),
        },
      });
      setNotice(t('knowledge.list.independentConfirmed', { title: asset.title, other: item.other_name ?? '' }));
      await refresh();
    } catch (error) {
      setNotice(t('knowledge.list.actFailed', {
        title: asset.title,
        message: error instanceof Error ? error.message : t('knowledge.list.unknownError'),
      }));
    } finally { setBusy(false); }
  };

  /** 独立确认段「视为同一概念」：本条退役、保留对方（审计结论随 retire 落库），
   *  对方待澄清由活跃重算自动解除。 */
  const applyIndependentRetire = async (asset: KnowledgeAsset) => {
    setBusy(true); setNotice('');
    try {
      await transitionOne(asset, 'retire', t('knowledge.list.independentRetireResolution'));
      setNotice(t('knowledge.list.actResult', { verb: t('knowledge.status.retired'), title: asset.title }));
      await refresh();
    } catch (error) {
      setNotice(t('knowledge.list.actFailed', {
        title: asset.title,
        message: error instanceof Error ? error.message : t('knowledge.list.unknownError'),
      }));
    } finally { setBusy(false); }
  };

  /** 统一确认段（已发布同名 peer 触发）「确认两个并存」：clarify_done + 审计结论
   *  同一请求落库后条目回归待审核普通卡；已发布 peer 不受影响，同名发布门禁
   *  （conflicts + resolution）照常拦截未带结论的发布——本结论在延迟发布时经
   *  transitionOne 兜底传入 transition。 */
  const applyPeerCoexist = async (asset: KnowledgeAsset) => {
    setBusy(true); setNotice('');
    try {
      await knowledgeApi.update(asset.asset_id, {
        source: {
          ...(asset.source ?? {}),
          clarify_done: true,
          clarify_resolution: t('knowledge.list.coexistResolution'),
        },
      });
      setNotice(t('knowledge.list.coexistConfirmed', { title: asset.title }));
      await refresh();
    } catch (error) {
      setNotice(t('knowledge.list.actFailed', {
        title: asset.title,
        message: error instanceof Error ? error.message : t('knowledge.list.unknownError'),
      }));
    } finally { setBusy(false); }
  };

  /** 统一确认段（已发布同名 peer 触发）「放弃新词条」：本条退役、保留既有已发布
   *  条目（审计结论随 retire 落库），与 act() 同款 busy/notice/错误模式。 */
  const applyPeerAbandon = async (asset: KnowledgeAsset) => {
    setBusy(true); setNotice('');
    try {
      await transitionOne(asset, 'retire', t('knowledge.list.abandonResolution'));
      setNotice(t('knowledge.list.actResult', { verb: t('knowledge.status.retired'), title: asset.title }));
      await refresh();
    } catch (error) {
      setNotice(t('knowledge.list.actFailed', {
        title: asset.title,
        message: error instanceof Error ? error.message : t('knowledge.list.unknownError'),
      }));
    } finally { setBusy(false); }
  };


  /** 采纳蒸馏阶段生成的绑定建议：把建议的指标 key / 术语 id 追加进 scope，并移除已采纳的提示。 */
  const adoptSuggestion = async (asset: KnowledgeAsset,
                                 suggestion: { kind: string; key: string; name: string }) => {
    setBusy(true); setNotice('');
    try {
      const scope = { ...((asset.scope as Record<string, unknown>) ?? {}) };
      const field = suggestion.kind === 'metric' ? 'metric_keys' : 'term_ids';
      const current = Array.isArray(scope[field]) ? [...(scope[field] as string[])] : [];
      if (!current.includes(suggestion.key)) current.push(suggestion.key);
      scope[field] = current;
      // 采纳后清掉对应建议，避免 chips 一直挂着"已采纳"的噪音
      const remaining = (Array.isArray(asset.source?.suggested_scope)
        ? (asset.source.suggested_scope as Array<{ kind: string; key: string }>)
        : []).filter((hint) => !(hint.kind === suggestion.kind && hint.key === suggestion.key));
      const source = { ...(asset.source ?? {}) };
      if (remaining.length) source.suggested_scope = remaining;
      else delete source.suggested_scope;
      await knowledgeApi.update(asset.asset_id, { scope, source });
      setNotice(t('knowledge.list.suggestionAdopted', { name: suggestion.name, title: asset.title }));
      await refresh();
    } catch (error) {
      setNotice(t('knowledge.list.adoptFailed', {
        message: error instanceof Error ? error.message : t('knowledge.list.unknownError'),
      }));
    }
    finally { setBusy(false); }
  };

  /** 发布所选（作用于所选「待审核」条目，approved 存量一并补发布）：一次人工审核即发布
   * （含对齐补充），逐条执行汇总结果。发布指标候选时预检对齐建议：未建模的
   * 指标跳过（不算失败），避免整批报错。 */
  const batchReviewPublish = async () => {
    const targets = assets.filter((asset) => selected.has(asset.asset_id)
      && (asset.status === 'candidate' || asset.status === 'approved')
      && !asset.resolution_pending);
    if (!targets.length) {
      setNotice(t('knowledge.list.noPublishTargetsSelected'));
      return;
    }
    const skipped: string[] = [];
    const actionable: KnowledgeAsset[] = [];
    for (const asset of targets) {
      const unmodeled = asset.asset_type === 'metric'
        && !resolution[asset.asset_id]?.trim()
        && !asset.source?.alignment_ref
        && !(await suggestAuthority(asset));
      if (unmodeled) skipped.push(asset.title);
      else actionable.push(asset);
    }
    setBusy(true); setNotice('');
    let ok = 0;
    const failures: string[] = [];
    for (const asset of actionable) {
      try { await transitionOne(asset, 'publish'); ok += 1; }
      catch (error) {
        failures.push(t('knowledge.list.batchItemFailure', {
          title: asset.title,
          message: error instanceof Error ? error.message : t('knowledge.list.unknownError'),
        }));
      }
    }
    setNotice(t('knowledge.list.batchDone', { action: t('knowledge.list.actionPublish'), count: ok })
      + (skipped.length ? t('knowledge.list.batchSkipped', {
        count: skipped.length,
        names: skipped.slice(0, 3).join(t('knowledge.list.nameJoin')),
        more: skipped.length > 3 ? t('knowledge.list.moreSuffix') : '',
      }) : '')
      + (failures.length ? t('knowledge.list.batchFailures', {
        count: failures.length,
        messages: failures.slice(0, 3).join(t('knowledge.list.failureJoin')),
        more: failures.length > 3 ? t('knowledge.list.moreSuffix') : '',
      }) : t('knowledge.list.sentenceEnd')));
    setSelected(new Set());
    await refresh();
    setBusy(false);
  };

  /** 提交知识派生后台任务（L1 正则秒出候选 + L2 深化补定义/同义词）；进度在数据源列表查看。 */
  const deriveFromSchema = async () => {
    setBusy(true); setNotice('');
    try {
      const result = await knowledgeApi.runDerivation();
      if (result.status !== 'queued' && result.status !== 'already_running') {
        setNotice(result.message || t('knowledge.list.deriveFailed', { message: result.reason || result.status }));
        return;
      }
      setNotice(result.status === 'already_running'
        ? t('knowledge.list.deriveAlreadyRunning')
        : t('knowledge.list.deriveSubmitted'));
      await refresh();
    } catch (error) {
      setNotice(t('knowledge.list.deriveFailed', {
        message: error instanceof Error ? error.message : t('knowledge.list.unknownError'),
      }));
    }
    finally { setBusy(false); }
  };

  /** 物理清理已退役条目（审计事件保留）；默认 90 天保留期由服务端自动执行。 */
  const purgeRetired = async (payload: { older_than_days?: number; document_version_id?: string; all?: boolean },
                              label: string) => {
    if (!window.confirm(t('knowledge.list.purgeConfirm', { target: label }))) return;
    setBusy(true); setNotice('');
    try {
      const result = await knowledgeApi.purgeRetired(payload);
      setNotice(t('knowledge.list.purgeDone', { count: result.deleted }));
      setSelected(new Set());
      setRetiredDoc('');
      await refresh();
      await loadRetiredSources();
    } catch (error) {
      setNotice(t('knowledge.list.purgeFailed', {
        message: error instanceof Error ? error.message : t('knowledge.list.unknownError'),
      }));
    } finally { setBusy(false); }
  };

  const documentRows = useMemo(() => documents.map((doc) => {
    const extraction = EXTRACTION_STATUS[doc.extraction_status ?? ''];
    const extracting = doc.extraction_status === 'queued' || doc.extraction_status === 'running';
    const toggle = () => setSelectedDocs((old) => {
      const next = new Set(old);
      if (next.has(doc.version_id)) next.delete(doc.version_id);
      else next.add(doc.version_id);
      return next;
    });
    return [
      <input key="pick" type="checkbox" aria-label={t('knowledge.list.selectAria', { name: doc.name })}
        checked={selectedDocs.has(doc.version_id)} onChange={toggle} />,
      <span key="name" className="flex min-w-0 items-center gap-2">
        <FileText size={14} className="shrink-0 text-text-muted" />
        <span className="truncate font-medium text-text-strong" title={doc.name}>{doc.name}</span>
        <CopyButton value={doc.name} label={t('knowledge.list.docNameLabel')} />
      </span>,
      <span key="path" className="flex min-w-0 items-center gap-1.5">
        <span className="truncate font-mono text-[11px] text-text-muted" title={doc.path || t('knowledge.list.noPathTitle')}>
          {doc.path || '—'}
        </span>
        {doc.path && <CopyButton value={doc.path} label={t('knowledge.list.pathLabel')} />}
      </span>,
      <span key="chunks" className="text-text-muted">{doc.chunk_count ?? '—'}</span>,
      <span key="extraction" className="inline-flex items-center gap-1.5">
        {extraction
          ? <Badge tone={extraction.tone}>{t(`knowledge.status.extraction.${doc.extraction_status}`)}</Badge>
          : <Badge tone="neutral">{t('knowledge.status.notExtracted')}</Badge>}
        {doc.extraction_error
          && <span className="text-xs text-danger" title={doc.extraction_error}>{t('knowledge.status.interrupted')}</span>}
        {(doc.extraction_failed_batches ?? 0) > 0
          && <span className="text-xs text-warn" title={t('knowledge.list.failedBatchesHint')}>
            {t('knowledge.list.failedBatches', { count: doc.extraction_failed_batches })}
          </span>}
      </span>,
      <span key="time" className="whitespace-nowrap text-xs text-text-muted">{formatTime(doc.created_at)}</span>,
      <span key="actions" className="flex flex-wrap gap-1.5">
        <Button size="xs" variant="ghost" disabled={busy || extracting}
          onClick={() => void extractDocs([doc.version_id], doc.name)} title={t('knowledge.list.extractBtnHint')}>
          {doc.extraction_status ? t('knowledge.list.rerun') : t('knowledge.list.extract')}
        </Button>
        <Button size="xs" variant="ghost" className="!text-danger" disabled={busy} onClick={() => void removeDocument(doc)}>{t('common.delete')}</Button>
      </span>,
    ];
  }), [documents, busy, selectedDocs, t]);

  /** 筛选 chip；count 为 null（如响应未携带 pending_count，服务未重启/后端未上线）时不渲染计数角标。 */
  const chip = (current: string, value: string, label: string, count: number | null,
                onPick: (next: string) => void) => (
    <button key={value}
      className={`inline-flex items-center gap-1.5 rounded-full border px-3 py-1 text-xs transition-colors ${current === value ? 'border-accent bg-accent-subtle text-text-link' : 'border-border bg-secondary text-text-muted hover:border-border-strong hover:text-text'}`}
      onClick={() => onPick(value)}>
      {label}
      {count !== null && (
        <span className={`rounded-full px-1.5 text-[10px] ${current === value
          ? 'bg-accent-subtle text-text-link' : 'bg-panel text-text-tertiary'}`}>{count}</span>
      )}
    </button>
  );

  const statusLabel = (status: string) => {
    const shown = displayStatus(status);
    return ASSET_STATUS[shown] ? t(`knowledge.status.${shown}`) : status;
  };
  const assetTypeLabel = (type: string) => (
    (ASSET_TYPES as readonly string[]).includes(type) ? t(`knowledge.type.${type}`) : type);

  // 活跃口径：退役条目只在「已退役」chip 里计数，不再计入「全部/术语/指标」
  const activeTotal = Object.entries(statusCounts)
    .filter(([key]) => key !== 'retired')
    .reduce((sum, [, count]) => sum + count, 0);

  const paginationLabels = (kind: string) => {
    const kindLabel = t(kind === 'doc' ? 'knowledge.list.docKind' : 'knowledge.list.candidateKind');
    return {
      total: t('common.pagination.total', { count: kind === 'doc' ? docTotal : assetTotal }),
      pageSize: t('knowledge.list.pageSize', { kind: kindLabel }),
      previous: t('common.pagination.previous'), next: t('common.pagination.next'),
      page: (page: number) => t('common.pagination.page', { page }),
      navLabel: t('knowledge.list.navLabel', { kind: kindLabel }),
    };
  };

  // 评审列表条目：待澄清页签维持组卡+单卡混合（成员>1 成组卡，单成员组降级单卡；
  // 组端点未上线时 groups 为空、自然回退逐候选渲染）；「全部」页签把并行拉取的
  // 待澄清分组组合进条目（组卡置前 + 组内成员从平面列表去重，纯逻辑
  // composeReviewEntries 单测钉住）——去重后某些页可能变稀疏（组内成员被摘除），
  // 平面列表服务端分页与 assetTotal 口径不变，接受该折衷；其余状态页签无待澄清
  // 行，不组合（compose=false 原样散卡）
  const reviewEntries = useMemo<ReviewEntry[]>(() => {
    if (statusFilter === 'pendingClarify') {
      return groups.length > 0
        ? groups.flatMap((group): ReviewEntry[] => group.member_count > 1
          ? [{ key: `group-${group.title}`, kind: 'group', group }]
          : group.members.map((member) => ({ key: member.asset_id, kind: 'asset', asset: member })))
        : assets.map((asset) => ({ key: asset.asset_id, kind: 'asset', asset }));
    }
    return composeReviewEntries(assets, pendingGroups, {
      compose: statusFilter === 'all',
      typeFilter: typeFilter === 'all' ? undefined : typeFilter,
    });
  }, [statusFilter, typeFilter, groups, assets, pendingGroups]);

  return (
    <div className="space-y-5">
      <div className="grid grid-cols-2 gap-4 lg:grid-cols-4">
        <KpiCard label={t('knowledge.list.kpiDocs')} value={docTotal} unit={t('knowledge.list.unitDocs')} />
        <KpiCard label={t('knowledge.list.kpiPending')} value={(statusCounts.candidate ?? 0) + (statusCounts.approved ?? 0)} unit={t('knowledge.list.unitItems')} />
        <KpiCard label={t('knowledge.list.kpiPublished')} value={statusCounts.published ?? 0} unit={t('knowledge.list.unitItems')} />
        <KpiCard label={t('knowledge.list.kpiTotal')} value={Object.values(typeCounts).reduce((sum, n) => sum + n, 0)} unit={t('knowledge.list.unitItems')} />
      </div>
      {notice && (
        <div className="rounded border border-border/60 bg-panel/40 px-3 py-2 text-xs text-text-link" role="status">
          {notice}
        </div>
      )}

      {section === 'documents' && (<>
      <Panel title={t('knowledge.list.ingestPanel')} actions={<div className="flex items-center gap-2">
        <Button size="sm" variant="ghost" onClick={() => setHistoryOpen(true)}
          title={t('knowledge.list.uploadHistoryHint')}>
          <History size={14} className="mr-1 inline" />{t('knowledge.list.uploadHistoryBtn')}
        </Button>
        <RefreshButton onRefresh={() => void refresh()} />
      </div>}>
        <div className="flex flex-col gap-3">
          <div
            className={`flex cursor-pointer flex-col items-center justify-center gap-2 rounded-lg border-2 border-dashed px-6 py-8 transition-colors ${dragOver ? 'border-accent bg-accent-subtle' : 'border-border-strong/60 bg-panel/40 hover:border-accent/60 hover:bg-panel/70'}`}
            onClick={() => fileInputRef.current?.click()}
            onDragOver={(e) => { e.preventDefault(); setDragOver(true); }}
            onDragLeave={() => setDragOver(false)}
            onDrop={(e) => {
              e.preventDefault(); setDragOver(false);
              const dropped = Array.from(e.dataTransfer.files ?? []);
              if (dropped.length) void uploadFiles(dropped);
            }}>
            <Upload size={22} className={dragOver ? 'text-text-link' : 'text-text-muted'} />
            <p className="text-sm text-text">{t('knowledge.list.dropHint')}</p>
            <p className="text-xs text-text-muted">{t('knowledge.list.acceptHint')}</p>
            <input ref={fileInputRef} className="hidden" type="file" multiple
              accept=".pdf,.docx,.html,.htm,.txt,.text,.md,.markdown"
              onChange={(e) => {
                const picked = Array.from(e.target.files ?? []);
                if (picked.length) void uploadFiles(picked);
              }} />
          </div>
        </div>
      </Panel>

      <Panel title={t('knowledge.list.docPanel', { count: docTotal })}>
        {documents.length === 0
          ? <Empty text={t('knowledge.list.emptyDocs')} />
          : <>
            <div className="mb-3 flex flex-wrap items-center gap-2 rounded border border-border/60 bg-panel/30 px-3 py-2">
              <label className="flex items-center gap-1.5 text-xs text-text-muted">
                <input type="checkbox"
                  checked={documents.length > 0 && documents.every((doc) => selectedDocs.has(doc.version_id))}
                  onChange={(e) => setSelectedDocs(e.target.checked
                    ? new Set(documents.map((doc) => doc.version_id)) : new Set())} />
                {t('knowledge.list.selectAllPage')}
              </label>
              {selectedDocs.size > 0 && <span className="text-xs text-text">{t('knowledge.list.docsSelected', { count: selectedDocs.size })}</span>}
              <Button size="xs" variant="primary" disabled={busy || selectedDocs.size === 0}
                title={t('knowledge.list.extractSelectedHint')}
                onClick={() => void extractDocs([...selectedDocs])}>
                {t('knowledge.list.extractSelected', { count: selectedDocs.size })}
              </Button>
              {selectedDocs.size > 0
                && <Button size="xs" variant="ghost" onClick={() => setSelectedDocs(new Set())}>{t('knowledge.list.clearSelection')}</Button>}
              <span className="ml-auto hidden text-[11px] text-text-tertiary lg:inline">{t('knowledge.list.extractSideHint')}</span>
            </div>
            {/* 列宽按英文文案预留（Evidence chunks/Extraction/Rerun+Delete），
                table-fixed 下列宽不足时表头会溢出叠到相邻列 */}
            <Table
              headers={['select', 'document', 'path', 'chunks', 'extraction', 'importedAt', 'actions'].map((key) => t(`knowledge.list.headers.${key}`))}
              rows={documentRows}
              mutedHead
              colWidths={[44, 'auto', 'auto', 128, 168, 132, 140]}
            />
            {docTotal > docPageSize && (
              <div className="mt-3">
                <Pagination total={docTotal} page={docPage} pageSize={docPageSize}
                  onPageChange={(next) => { setDocPage(next); setSelectedDocs(new Set()); }}
                  onPageSizeChange={(size) => { setDocPageSize(size); setDocPage(1); setSelectedDocs(new Set()); }}
                  labels={paginationLabels('doc')} loading={busy} pageSizeOptions={[10, 20, 50]} />
              </div>
            )}
          </>}
      </Panel>

      {historyOpen && (
        <div className="fixed inset-0 z-50 flex justify-end bg-black/40" onClick={() => setHistoryOpen(false)}>
          <div className="flex h-full w-full max-w-xl flex-col border-l border-border bg-bg shadow-2xl" onClick={(e) => e.stopPropagation()}>
            <div className="flex items-center justify-between border-b border-border px-5 py-3">
              <h3 className="text-base font-semibold text-text-strong">{t('knowledge.list.uploadHistoryTitle')}</h3>
              <button className="rounded p-1 text-text-muted hover:bg-secondary" onClick={() => setHistoryOpen(false)}>
                <X size={18} />
              </button>
            </div>
            <div className="flex-1 overflow-y-auto p-5">
              {uploadHistory.length === 0
                ? <Empty text={t('knowledge.list.uploadHistoryEmpty')} />
                : <Table
                    headers={['name', 'result', 'reason', 'time'].map((key) => t(`knowledge.list.historyHeaders.${key}`))}
                    rows={uploadHistory.map((entry) => [
                      <span key="name" className="flex min-w-0 items-center gap-2">
                        <FileText size={14} className="shrink-0 text-text-muted" />
                        <span className="truncate font-medium text-text-strong" title={entry.name}>{entry.name}</span>
                      </span>,
                      <span key="result">
                        {entry.ok
                          ? <Badge tone="success">{t('knowledge.list.uploadHistorySuccess')}</Badge>
                          : <Badge tone="danger">{t('knowledge.list.uploadHistoryFailed')}</Badge>}
                      </span>,
                      <span key="reason" className="block max-w-[16rem] truncate text-xs text-danger" title={entry.message}>
                        {entry.ok ? '—' : entry.message}
                      </span>,
                      <span key="time" className="whitespace-nowrap text-xs text-text-muted">{formatLocalTime(entry.at)}</span>,
                    ])}
                    mutedHead
                    colWidths={['auto', 88, 200, 132]}
                  />}
            </div>
            {uploadHistory.length > 0 && (
              <div className="flex justify-end border-t border-border px-5 py-3">
                <Button size="sm" variant="ghost" className="!text-danger" disabled={busy}
                  onClick={() => {
                    setUploadHistory([]);
                    saveUploadHistory([], workspaceId);
                  }}>{t('knowledge.list.uploadHistoryClear')}</Button>
              </div>
            )}
          </div>
        </div>
      )}
      </>)}

      {section === 'review' && (<>
      <Panel title={t('knowledge.list.assetPanel', { count: assetTotal })}
        actions={<div className="flex items-center gap-2">
          <Button size="sm" variant="ghost" disabled={busy} onClick={() => void deriveFromSchema()}
            title={t('knowledge.list.deriveBtnHint')}>{t('knowledge.list.deriveBtn')}</Button>
          <Button size="sm" variant="primary" onClick={() => setCreating(true)}>{t('knowledge.list.createBtn')}</Button>
        </div>}>
        <div className="mb-4 flex flex-wrap items-center gap-2">
          {['all', 'pendingClarify', ...Object.keys(ASSET_STATUS)].map((value) =>
            chip(statusFilter, value,
              value === 'all' ? t('knowledge.filter.all')
                : value === 'pendingClarify' ? t('knowledge.filter.pendingClarify')
                : t(`knowledge.status.${value}`),
              value === 'all' ? activeTotal
                : value === 'pendingClarify' ? pendingCount
                : value === 'candidate' ? Math.max(0, (statusCounts.candidate ?? 0) + (statusCounts.approved ?? 0) - (pendingCount ?? 0))
                : statusCounts[value] ?? 0,
              pickFilter(setStatusFilter)))}
          <span className="mx-1 h-4 w-px bg-border" />
          {['all', ...ASSET_TYPES].map((value) =>
            chip(typeFilter, value, value === 'all' ? t('knowledge.filter.allTypes') : assetTypeLabel(value),
              value === 'all' ? Object.values(typeCounts).reduce((sum, n) => sum + n, 0) : typeCounts[value] ?? 0,
              pickFilter(setTypeFilter)))}
        </div>
        {statusFilter === 'retired' && (
          <div className="mb-3 flex flex-wrap items-center gap-2 rounded border border-border/60 bg-panel/30 px-3 py-2">
            <span className="text-xs text-text-muted">
              {t('knowledge.list.retiredNotice')}
            </span>
            <Button size="xs" disabled={busy}
              onClick={() => void purgeRetired({ older_than_days: 90 }, t('knowledge.list.purgeOld90'))}>
              {t('knowledge.list.purge90Btn')}
            </Button>
            <Button size="xs" variant="ghost" className="!text-danger" disabled={busy}
              onClick={() => void purgeRetired({ all: true }, t('knowledge.list.purgeAll'))}>
              {t('knowledge.list.purgeAllBtn')}
            </Button>
            <select className={`w-56 ${inputClass}`} value={retiredDoc} onChange={(e) => setRetiredDoc(e.target.value)}>
              <option value="">{t('knowledge.list.purgeByDocOption')}</option>
              {retiredSources.map((source) => (
                <option key={source.document_version_id} value={source.document_version_id}>
                  {t('knowledge.list.retiredDocOption', { name: source.name, count: source.count })}
                </option>
              ))}
            </select>
            <Button size="xs" disabled={busy || !retiredDoc}
              onClick={() => {
                const picked = retiredSources.find((source) => source.document_version_id === retiredDoc);
                void purgeRetired({ document_version_id: retiredDoc },
                  t('knowledge.list.purgeByDoc', { name: picked?.name ?? retiredDoc }));
              }}>{t('knowledge.list.purgeDocBtn')}</Button>
          </div>
        )}
        <div className="mb-3 flex flex-wrap items-center gap-2 rounded border border-border/60 bg-panel/30 px-3 py-2">
          <label className="flex items-center gap-1.5 text-xs text-text-muted">
            <input type="checkbox"
              checked={assets.length > 0 && assets.every((asset) => selected.has(asset.asset_id))}
              onChange={(e) => setSelected(e.target.checked ? new Set(assets.map((asset) => asset.asset_id)) : new Set())} />
            {t('knowledge.list.selectAllPage')}
          </label>
          {selected.size > 0 && <span className="text-xs text-text">{t('knowledge.list.assetsSelected', { count: selected.size })}</span>}
          <Button size="xs" variant="primary" disabled={busy || !assets.some((asset) => selected.has(asset.asset_id)
            && (asset.status === 'candidate' || asset.status === 'approved'))}
            onClick={() => void batchReviewPublish()}>{t('knowledge.list.batchPublishBtn')}</Button>
          {selected.size > 0 && <Button size="xs" variant="ghost" onClick={() => setSelected(new Set())}>{t('knowledge.list.clearSelection')}</Button>}
          <span className="ml-auto hidden text-[11px] text-text-tertiary lg:inline">{t('knowledge.list.batchHint')}</span>
        </div>
        {/* 判空以组合后条目为准：「全部」页签平面页被去重摘空时仍可能剩组卡 */}
        {reviewEntries.length === 0
          ? <Empty text={statusFilter === 'pendingClarify'
            ? t('knowledge.list.emptyClarify')
            : assetTotal ? t('knowledge.list.emptyFiltered') : t('knowledge.list.emptyAssets')} />
          : <>
            <div className="space-y-3">{reviewEntries.map((entry) => {
              if (entry.kind === 'group') {
                return <GroupClarifyCard key={entry.key} group={entry.group} busy={busy}
                  onNext={(group, pick, text) => void applyGroupResolution(group, pick, text)}
                  onEditMember={(member) => setEditing(member)}
                  onRetireAll={(group) => void retireGroupAll(group)} />;
              }
              const asset = entry.asset;
              const statusView = ASSET_STATUS[displayStatus(asset.status)];
              const TypeIcon = ASSET_TYPE_ICON[asset.asset_type] ?? BookOpen;
              const schemaSource = asset.source?.origin === 'schema_auto' ? asset.source?.schema as Record<string, unknown> | undefined : undefined;
              const conflictItems = asset.conflicts ?? [];
              // 同名异义 vs 既有术语（existing_term_conflict）：选项定裁段（下一步承载
              // 结论，见 applyExistingTermChoice）；其余遗留冲突（指标对齐等）仍走
              // 解释文案 + 处理结论输入；同名口径定裁已由组卡判定框取代
              const otherConflicts = conflictItems.filter((conflict) => conflict.kind !== 'document_definition_conflict'
                && conflict.kind !== 'existing_term_conflict');
              const pendingStatus = asset.status === 'candidate' || asset.status === 'approved';
              // 自动判定的语义对齐建议（alert/block）：待审核原因的主要来源，含对方条目名与判定理由。
              // 不做前端过滤：新判定链路下建议面里只剩判定器故意留审的判定
              // （真同名拆分 / 低置信真歧义 / 冲突），"判不同"的结论在判定层
              // 已 allow 自动发布，不会出现在建议面
              const alignmentItems = (asset.alignment ?? []).filter((item) => item.relation || item.reason);
              // 判定情形 → 前置流程：上下位（narrow/broad）优先于疑似同一（close_match 可对齐）
              // 优先于拿不准的判不同（independent alert，选择器 findIndependentAlertItem 单测钉住）；
              // 决策完成（clarify_done 落库）后判定段隐藏（刷新回拉的 verdict 数据仍在，不重复渲染
              // 诱导点击；说明性行不受此门约束），本地 clarifyDismissed 保留刷新前的即时隐藏；
              // 「否」/「确认为独立条目」落库后卡片回归普通审核卡
              const decided = isClarifyDecided(asset.source);
              const hierarchyItem = pendingStatus && !clarifyDismissed[asset.asset_id] && !decided
                ? alignmentItems.find((item) => (item.relation === 'narrow' || item.relation === 'broad')
                  && (item.action === 'alert' || item.action === 'block') && item.other_name)
                : undefined;
              const mergeItem = !hierarchyItem && pendingStatus && !clarifyDismissed[asset.asset_id] && !decided
                ? alignmentItems.find((item) => item.relation === 'close_match' && isAlignCandidate(item))
                : undefined;
              const independentAlertItem = !hierarchyItem && !mergeItem && pendingStatus
                && !clarifyDismissed[asset.asset_id] && !decided
                ? (findIndependentAlertItem(alignmentItems) ?? undefined)
                : undefined;
              // 统一确认段第二触发源：document_definition_conflict 且 peer 均非评审阶段
              // （组卡池只含评审阶段成员，承载不了）——其余判定段未消费、决策未落库时
              // 进入统一确认段定裁；status 缺失按未知保守不渲染（selector 内约定）
              const publishedPeerConflicts = !hierarchyItem && !mergeItem && !independentAlertItem
                && pendingStatus && !clarifyDismissed[asset.asset_id] && !decided
                ? settledNameConflicts(asset.conflicts)
                : [];
              // 同名撞车定裁段只在其为唯一前置决策段时渲染：上下位/疑似同一概念/独立定裁/
              // 统一确认段在场时，existing_term_conflict 是同一撞车的另一通道（术语库同名
              // 术语，含发布投影），定裁选项语义被主决策覆盖——不重复渲染第二段；主决策
              // 完成（clarify_done 落库）后本段一并隐藏（发布门禁经 clarify_resolution 兜底
              // 通过，改写定义走卡片底部编辑，改写后自动重判冲突自然解除）
              const hasPrimaryDecision = !!(hierarchyItem || mergeItem || independentAlertItem)
                || publishedPeerConflicts.length > 0;
              const existingTermConflicts = !decided && !hasPrimaryDecision
                ? conflictItems.filter((conflict) => conflict.kind === 'existing_term_conflict')
                : [];
              const publishedPeerNames = [...new Set(publishedPeerConflicts
                .map((conflict) => String(conflict.title ?? conflict.asset_id ?? '')))].filter(Boolean)
                .join(t('knowledge.list.nameJoin'));
              // 未被判定框消费、需留审的对齐判定（conflict / 非 alignable close_match / exact 留审）→ 说明行
              const noteItems = pendingStatus
                ? alignmentItems.filter((item) => item !== hierarchyItem && item !== mergeItem
                  && item !== independentAlertItem
                  && (item.action === 'alert' || item.action === 'block')
                  && item.relation !== 'narrow' && item.relation !== 'broad')
                : [];
              const degradedItems = pendingStatus ? alignmentItems.filter((item) => item.degraded) : [];
              // scope 引用失效（后端目录核对不可解析项）：只提示不提供按钮，用户自行编辑重新绑定；
              // 规则/映射候选的失效引用属发布阻塞语义，术语候选不阻塞但也提示
              const scopeIssues = pendingStatus && Array.isArray(asset.scope_issues) ? asset.scope_issues : [];
              // 同名异义定裁段本地态：选择（candidate/existing/custom）与自定义草稿
              const existingTermPick = existingTermPicks[asset.asset_id] ?? '';
              const existingTermDraft = existingTermDrafts[asset.asset_id] ?? '';
              const existingTermReady = !!existingTermPick
                && (existingTermPick !== 'custom' || existingTermDraft.trim().length > 0);
              // 判定框内决策段计数：>1 段时各段以小标题区分（单段由框标题+段内容自明，不重复小标题）
              const decisionSegmentCount = [
                hierarchyItem, mergeItem, independentAlertItem || publishedPeerConflicts.length > 0,
                otherConflicts.length > 0, existingTermConflicts.length > 0,
                noteItems.length > 0, degradedItems.length > 0, scopeIssues.length > 0,
              ].filter(Boolean).length;
              const gateKey = publishGateHint(asset, catalogEmpty);
              const sourceDocName = docDisplayName(asset.source?.name) || t('knowledge.list.unknownDocument');
              const schemaTarget = schemaSource ? `${String(schemaSource.table)}.${String(schemaSource.column)}` : '';
              return (
                <article key={asset.asset_id} className={`rounded-lg border border-border border-l-4 bg-panel/30 p-4 transition-colors hover:bg-panel/60 ${statusView?.bar ?? 'border-l-border'}`}>
                  <div className="flex flex-wrap items-center gap-2">
                    <input type="checkbox" aria-label={t('knowledge.list.selectAria', { name: asset.title })} className="shrink-0"
                      checked={selected.has(asset.asset_id)}
                      onChange={() => setSelected((old) => {
                        const next = new Set(old);
                        if (next.has(asset.asset_id)) next.delete(asset.asset_id); else next.add(asset.asset_id);
                        return next;
                      })} />
                    <TypeIcon size={15} className="shrink-0 text-text-muted" />
                    <span className="text-sm font-medium text-text-strong">{asset.title}</span>
                    {/* 待澄清徽章按行内标记渲染：任何页签下待澄清行都带徽章（与发布
                        置灰同源）；组卡徽章无条件渲染；状态徽章在待澄清行不渲染
                        （待澄清与待审核互斥分区） */}
                    {!!asset.resolution_pending
                      && <Badge tone="warn">{t('knowledge.filter.pendingClarify')}</Badge>}
                    {statusView && !asset.resolution_pending
                      && <Badge tone={statusView.tone}>{statusLabel(asset.status)}</Badge>}
                    <Badge tone="neutral">{assetTypeLabel(asset.asset_type)}</Badge>
                    <span className="ml-auto text-[11px] text-text-tertiary" title={t('knowledge.list.revisionTitle', { revision: asset.revision })}>
                      {t('knowledge.list.revision', { revision: asset.revision })}
                    </span>
                  </div>
                  <p className="mt-2.5 whitespace-pre-wrap text-xs leading-relaxed text-text">{asset.content}</p>
                  {asset.template_draft && asset.status !== 'published' && asset.status !== 'retired' && (
                    <p className="mt-1.5 text-xs leading-relaxed text-text-muted">
                      {t('knowledge.list.templateDraftHint')}
                    </p>
                  )}
                  <p className="mt-2.5 break-all border-t border-border/60 pt-2 text-[11px] text-text-muted">
                    {asset.source?.evidence_quote
                      ? <>{t('knowledge.list.evidenceSource', { document: sourceDocName })}
                        <span className="italic">{String(asset.source.evidence_quote)}</span></>
                      : schemaSource
                        ? <>{t('knowledge.list.schemaSource', { target: schemaTarget })}</>
                        : asset.source?.origin === 'manual'
                          ? t('knowledge.list.manualSource')
                          : t('knowledge.list.noEvidence')}
                  </p>
                  {/* 统一判定框：上下位/疑似同一概念/统一确认段/同名冲突/判定说明/引用失效等决策段竖排，
                      标题统一为「判定结果与建议处置」且不带计数；多段并存时各段以小标题区分 */}
                  {pendingStatus && (hierarchyItem || mergeItem || independentAlertItem
                    || publishedPeerConflicts.length > 0
                    || otherConflicts.length > 0 || existingTermConflicts.length > 0
                    || degradedItems.length > 0 || noteItems.length > 0 || scopeIssues.length > 0) && (
                    <div className="mt-3 space-y-2 rounded-lg border border-warn bg-warn-subtle px-3 py-2.5">
                      <p className="flex items-center gap-1.5 text-xs font-medium text-warn">
                        <AlertTriangle size={13} className="shrink-0" />
                        {t('knowledge.list.groupVerdictHeader')}
                      </p>
                      {/* 上下位（narrow/broad alert/block）决策段：是否细化定义 / 是否退役改用既有条目 */}
                      {hierarchyItem && (
                        <div className="space-y-2">
                          {decisionSegmentCount > 1 && (
                            <p className="text-xs font-medium text-text">{t('knowledge.list.segmentHierarchy')}</p>
                          )}
                          <p className="text-xs font-medium text-text">
                            {hierarchyItem.relation === 'narrow'
                              ? t('knowledge.list.hierarchyNarrowQuestion',
                                { title: asset.title, other: hierarchyItem.other_name ?? '' })
                              : t('knowledge.list.hierarchyBroadQuestion', { other: hierarchyItem.other_name ?? '' })}
                          </p>
                          {hierarchyItem.reason && (
                            <p className="line-clamp-2 text-xs leading-relaxed text-text-muted" title={hierarchyItem.reason}>
                              {hierarchyItem.reason}
                            </p>
                          )}
                          <div className="flex flex-wrap gap-2">
                            <Button size="xs" disabled={busy}
                              onClick={() => {
                                if (hierarchyItem.relation === 'narrow') {
                                  // 改写走编辑抽屉：预填当前定义，保存即确认（待澄清条目随保存写 clarify_done）
                                  setClarifyEditing(asset.title);
                                  setEditing(asset);
                                } else { void applyHierarchyRetire(asset); }
                              }}>
                              {t('knowledge.list.decideYes')}
                            </Button>
                            <Button size="xs" disabled={busy} onClick={() => void dismissClarify(asset.asset_id)}>
                              {t('knowledge.list.decideNo')}
                            </Button>
                          </div>
                        </div>
                      )}
                      {/* 疑似同一概念（close_match 指向活跃条目且可对齐）决策段：是 → 并入既有条目并发布 */}
                      {!hierarchyItem && mergeItem && (
                        <div className="space-y-2">
                          {decisionSegmentCount > 1 && (
                            <p className="text-xs font-medium text-text">{t('knowledge.list.segmentSameConcept')}</p>
                          )}
                          <p className="text-xs font-medium text-text">
                            {t('knowledge.list.mergeQuestion', {
                              other: mergeItem.other_name ?? '',
                              relation: t(`knowledge.list.alignmentRelation.${mergeItem.relation || 'uncertain'}`),
                            })}
                          </p>
                          {mergeItem.reason && (
                            <p className="line-clamp-2 text-xs leading-relaxed text-text-muted" title={mergeItem.reason}>
                              {mergeItem.reason}
                            </p>
                          )}
                          <div className="flex flex-wrap gap-2">
                            <Button size="xs" disabled={busy} onClick={() => void applyMergeYes(asset, mergeItem)}>
                              {t('knowledge.list.decideYes')}
                            </Button>
                            <Button size="xs" disabled={busy} onClick={() => void dismissClarify(asset.asset_id)}>
                              {t('knowledge.list.decideNo')}
                            </Button>
                          </div>
                        </div>
                      )}
                      {/* 统一确认段（新条目 vs 旧条目的关系定裁）：两类触发源共用一个分段
                          两个按钮，文案按触发源选择——a) independent alert（含可对齐项，
                          其余判定段不消费且对方无反向 verdict 不可调和）；b) 已发布同名
                          peer（组卡承载不了）。〔确认为独立条目/确认两个并存〕写
                          clarify_done + 审计结论；〔视为同一概念/放弃新词条〕退役本条 */}
                      {(independentAlertItem || publishedPeerConflicts.length > 0) && (
                        <div className="space-y-2">
                          {decisionSegmentCount > 1 && (
                            <p className="text-xs font-medium text-text">
                              {independentAlertItem
                                ? t('knowledge.list.segmentIndependent')
                                : t('knowledge.list.segmentPublishedPeer')}
                            </p>
                          )}
                          {independentAlertItem ? (
                            <>
                              <p className="text-xs font-medium text-text">
                                {typeof independentAlertItem.confidence === 'number'
                                  && Number.isFinite(independentAlertItem.confidence)
                                  ? t('knowledge.list.independentQuestionConfidence', {
                                    other: independentAlertItem.other_name ?? '',
                                    value: formatConfidenceRange(
                                      independentAlertItem.confidence, independentAlertItem.confidence),
                                  })
                                  : t('knowledge.list.independentQuestion',
                                    { other: independentAlertItem.other_name ?? '' })}
                              </p>
                              {independentAlertItem.reason && (
                                <p className="line-clamp-2 text-xs leading-relaxed text-text-muted" title={independentAlertItem.reason}>
                                  {independentAlertItem.reason}
                                </p>
                              )}
                            </>
                          ) : (
                            <>
                              <p className="text-xs font-medium text-text">
                                {t('knowledge.list.publishedPeerQuestion', { names: publishedPeerNames })}
                              </p>
                              {publishedPeerConflicts.map((conflict) => (
                                conflict.content && (
                                  <p key={String(conflict.asset_id)} className="line-clamp-2 leading-relaxed text-text-muted"
                                    title={String(conflict.content)}>
                                    {t('knowledge.list.peerDefinition', { content: String(conflict.content) })}
                                  </p>
                                )
                              ))}
                            </>
                          )}
                          <div className="flex flex-wrap gap-2">
                            {independentAlertItem ? (
                              <>
                                <Button size="xs" disabled={busy}
                                  onClick={() => void applyIndependentConfirm(asset, independentAlertItem)}>
                                  {t('knowledge.list.independentConfirmBtn')}
                                </Button>
                                <Button size="xs" disabled={busy} onClick={() => void applyIndependentRetire(asset)}>
                                  {t('knowledge.list.independentRetireBtn')}
                                </Button>
                              </>
                            ) : (
                              <>
                                <Button size="xs" disabled={busy} onClick={() => void applyPeerCoexist(asset)}>
                                  {t('knowledge.list.coexistConfirmBtn')}
                                </Button>
                                <Button size="xs" disabled={busy} onClick={() => void applyPeerAbandon(asset)}>
                                  {t('knowledge.list.abandonNewBtn')}
                                </Button>
                              </>
                            )}
                          </div>
                        </div>
                      )}
                      {/* 同名冲突决策段（术语库/指标系统/泛化同名冲突） */}
                      {otherConflicts.length > 0 && (
                        <div className="space-y-2">
                          {decisionSegmentCount > 1 && (
                            <p className="text-xs font-medium text-text">{t('knowledge.list.segmentSameName')}</p>
                          )}
                          {otherConflicts.map((conflict) => {
                            const view = CONFLICT_VIEWS[conflict.kind];
                            const conflictName = conflict.title ?? conflict.asset_id;
                            return (
                              <div key={conflict.asset_id} className="text-xs">
                                <p className="font-medium text-text">
                                  {view
                                    ? t(`knowledge.conflict.${view}.title`, { name: conflictName })
                                    : t('knowledge.conflict.generic.title', { name: conflictName })}
                                </p>
                                <p className="mt-1 leading-relaxed text-text">
                                  {view ? t(`knowledge.conflict.${view}.guide`) : t('knowledge.conflict.generic.guide')}
                                </p>
                                {conflict.content && (
                                  <p className="mt-1 line-clamp-2 leading-relaxed text-text-muted" title={String(conflict.content)}>
                                    {t('knowledge.list.peerDefinition', { content: String(conflict.content) })}
                                  </p>
                                )}
                              </div>
                            );
                          })}
                        </div>
                      )}
                      {/* 同名异义 vs 既有术语定裁段（existing_term_conflict）：浅色说明行 +
                          判定标题 · 原因 + 三选项单选（候选条目 / 既有条目 / 自定义）+ 下一步，
                          结论随所选选项在发布时落审计（见 applyExistingTermChoice）；
                          既有条目数据取首个同名词冲突对方的 definition */}
                      {existingTermConflicts.length > 0 && (
                        <div className="space-y-2">
                          {decisionSegmentCount > 1 && (
                            <p className="text-xs font-medium text-text">{t('knowledge.list.segmentExistingTerm')}</p>
                          )}
                          {existingTermConflicts.map((conflict) => {
                            const reason = conflictPeerReason(asset, conflict.asset_id);
                            return (
                              <p key={conflict.asset_id} className="text-xs leading-relaxed text-text-muted">
                                {t('knowledge.list.existingTermConflictTitle')}
                                {reason ? ` · ${reason}` : ''}
                              </p>
                            );
                          })}
                          <label className="flex cursor-pointer items-start gap-2 text-xs">
                            <input type="radio" className="mt-0.5" name={`existing-term-pick-${asset.asset_id}`}
                              checked={existingTermPick === 'candidate'}
                              onChange={() => setExistingTermPicks((old) => ({ ...old, [asset.asset_id]: 'candidate' }))} />
                            <span className="min-w-0 font-medium text-text">
                              {t('knowledge.list.existingTermCandidateOption', { content: asset.content })}
                            </span>
                          </label>
                          <label className="flex cursor-pointer items-start gap-2 text-xs">
                            <input type="radio" className="mt-0.5" name={`existing-term-pick-${asset.asset_id}`}
                              checked={existingTermPick === 'existing'}
                              onChange={() => setExistingTermPicks((old) => ({ ...old, [asset.asset_id]: 'existing' }))} />
                            <span className="min-w-0 font-medium text-text">
                              {t('knowledge.list.existingTermEntryOption',
                                { content: String(existingTermConflicts[0].content ?? '') })}
                            </span>
                          </label>
                          <label className="flex cursor-pointer items-start gap-2 text-xs">
                            <input type="radio" className="mt-0.5" name={`existing-term-pick-${asset.asset_id}`}
                              checked={existingTermPick === 'custom'}
                              onChange={() => setExistingTermPicks((old) => ({ ...old, [asset.asset_id]: 'custom' }))} />
                            <span className="min-w-0 font-medium text-text">{t('knowledge.list.groupCustomOption')}</span>
                          </label>
                          {existingTermPick === 'custom' && (
                            <textarea className={`${inputClass} h-28`} value={existingTermDraft}
                              placeholder={t('knowledge.list.groupCustomPlaceholder')}
                              onChange={(e) => setExistingTermDrafts((old) => (
                                { ...old, [asset.asset_id]: e.target.value }))} />
                          )}
                          <div>
                            <Button size="xs" disabled={busy || !existingTermReady}
                              title={t('knowledge.list.existingTermNextBtnHint')}
                              onClick={() => void applyExistingTermChoice(asset, existingTermPick, existingTermDraft.trim())}>
                              {t('knowledge.list.groupNextBtn')}
                            </Button>
                          </div>
                        </div>
                      )}
                      {/* 未被判定段消费、需留审的对齐判定（conflict / 非 alignable close_match /
                          exact 留审）：只留判定说明（对方名/定义/理由），机器判定行已被判定段取代 */}
                      {noteItems.length > 0 && (
                        <div className="space-y-1.5">
                          <p className="text-xs text-text-tertiary">{t('knowledge.list.alignmentNotesHeader')}</p>
                          {noteItems.map((item, index) => (
                            <div key={`note-${index}`} className="text-xs">
                              {item.other_name && (
                                <p className="font-medium text-text">
                                  {item.other_name}
                                  {item.other_status === 'retired' && (
                                    <span className="ml-1 text-text-tertiary">（{t('knowledge.status.retired')}）</span>
                                  )}
                                </p>
                              )}
                              {item.other_definition && (
                                <p className="mt-0.5 line-clamp-2 leading-relaxed text-text-muted" title={item.other_definition}>
                                  {t('knowledge.list.peerDefinition', { content: item.other_definition })}
                                </p>
                              )}
                              {item.reason && (
                                <p className="mt-0.5 line-clamp-2 leading-relaxed text-text-muted" title={item.reason}>
                                  {item.reason}
                                </p>
                              )}
                            </div>
                          ))}
                        </div>
                      )}
                      {degradedItems.map((item, index) => (
                        <div key={`alignment-degraded-${index}`} className="text-xs">
                          <p className="font-medium text-text">{t('knowledge.list.alignmentDegraded')}</p>
                          {item.reason && <p className="mt-1 leading-relaxed text-text-muted">{item.reason}</p>}
                        </div>
                      ))}
                      {/* 对已退役对方的判定后端不再阻塞发布，不需要处理结论输入 */}
                      {(otherConflicts.length > 0
                        || noteItems.some((item) => item.relation === 'conflict' && item.other_status !== 'retired')) && (
                        <>
                          <label htmlFor={`resolution-${asset.asset_id}`} className="block text-xs font-medium text-text">
                            {t('knowledge.list.resolutionLabel')}
                          </label>
                          <input id={`resolution-${asset.asset_id}`} className={inputClass}
                            placeholder={asset.asset_type === 'term'
                              ? t('knowledge.list.resolutionTermPlaceholder')
                              : asset.asset_type === 'metric'
                                ? t('knowledge.list.resolutionMetricPlaceholder')
                                : t('knowledge.list.resolutionOtherPlaceholder')}
                            value={resolution[asset.asset_id] ?? ''}
                            onChange={(e) => setResolution((old) => ({ ...old, [asset.asset_id]: e.target.value }))} />
                          <p className="text-xs leading-relaxed text-text">
                            {t('knowledge.list.resolutionHint', {
                              action: t('knowledge.action.publish'),
                            })}
                            {asset.asset_type === 'term' || asset.asset_type === 'metric'
                              ? t('knowledge.list.resolutionAutoHint')
                              : t('knowledge.list.resolutionRequiredHint')}
                          </p>
                        </>
                      )}
                      {/* scope 引用失效段：只提示不提供按钮，用户自行点编辑重新绑定 */}
                      {scopeIssues.length > 0 && (
                        <div className="space-y-1.5">
                          {decisionSegmentCount > 1 && (
                            <p className="text-xs font-medium text-text">{t('knowledge.list.segmentScopeIssues')}</p>
                          )}
                          {scopeIssues.map((issue, index) => {
                            const kindLabel = ['column', 'table', 'metric'].includes(issue.kind)
                              ? t(`knowledge.list.scopeIssueKind.${issue.kind}`) : issue.kind;
                            return (
                              <p key={`scope-issue-${index}`} className="text-xs leading-relaxed text-text">
                                {t('knowledge.list.scopeIssueLine', { kind: kindLabel, ref: issue.ref })}
                              </p>
                            );
                          })}
                        </div>
                      )}
                    </div>
                  )}
                  {asset.status !== 'retired' && Array.isArray(asset.source?.suggested_scope)
                    && (asset.source.suggested_scope as Array<{ kind: string; key: string; name: string }>).length > 0 && (
                    <div className="mt-1.5 flex flex-wrap items-center gap-1.5 text-xs">
                      <span className="text-text-muted">{t('knowledge.list.suggestBindLabel')}</span>
                      {(asset.source.suggested_scope as Array<{ kind: string; key: string; name: string }>).map((suggestion) => (
                        <button key={`${suggestion.kind}:${suggestion.key}`}
                          className="rounded-full border border-accent/50 bg-accent-subtle px-2 py-0.5 text-text-link hover:opacity-80 disabled:opacity-50"
                          disabled={busy}
                          title={suggestion.key}
                          onClick={() => void adoptSuggestion(asset, suggestion)}>
                          {t('knowledge.list.suggestionChip', {
                            name: suggestion.name,
                            kind: t(suggestion.kind === 'metric' ? 'knowledge.type.metric' : 'knowledge.type.term'),
                          })}
                        </button>
                      ))}
                    </div>
                  )}
                  {asset.status === 'outdated' && (
                    <div className="mt-3 text-xs text-warn">
                      <p>{t('knowledge.list.outdatedHint')}</p>
                      <p>{asset.validation?.outdated?.reason} · {asset.validation?.outdated?.event_id}</p>
                      <Button size="xs" disabled={busy} onClick={() => {
                        setBusy(true);
                        void knowledgeApi.cloneCandidate(asset.asset_id).then((result) => {
                          setEditing(result.asset);
                          setNotice(t('knowledge.list.recoveryReferences', {
                            names: result.incoming_references.map((item) => item.title).join('、') || '—',
                          }));
                        }).catch((error: unknown) => setNotice(error instanceof Error ? error.message : String(error)))
                          .finally(() => setBusy(false));
                      }}>{t('knowledge.action.cloneCandidate')}</Button>
                    </div>
                  )}
                  {asset.status !== 'retired' && (
                    <>
                      {/* 规则/映射空 scope：缺什么/为何发布失败/两种修改路径直接展开为可见文本（不做 hover 悬停），
                          编辑统一走卡片底部按钮行 */}
                      {pendingStatus && gateKey && (
                        <div className="mt-3 space-y-1.5 rounded-lg border border-warn bg-warn-subtle px-3 py-2.5 text-xs leading-relaxed">
                          <p className="font-medium text-warn">{t('knowledge.list.scopeBindRequired')}</p>
                          <p className="text-text-weak">{t(`knowledge.gate.${gateKey}`)}</p>
                        </div>
                      )}
                      <div className="mt-3 flex flex-wrap items-center gap-2">
                        {/* 发布按钮恒在场（不隐藏）：待澄清流程未完成或规则/映射空 scope 时置灰，
                            title 说明原因——scope 绑定保存或流程完成刷新后自然恢复可用 */}
                        {pendingStatus
                          && <Button size="xs" variant="primary" disabled={busy || !!asset.resolution_pending || !!gateKey}
                            title={asset.resolution_pending
                              ? t('knowledge.list.publishBlockedPending')
                              : gateKey
                                ? t('knowledge.list.scopeBindRequired')
                                : t('knowledge.list.publishHint')}
                            onClick={() => void act(asset, 'publish')}>{t('knowledge.action.publish')}</Button>}
                        {asset.status !== 'published' && (
                          <Button size="xs" disabled={busy} title={t('knowledge.list.editBtnHint')} onClick={() => setEditing(asset)}>
                            <Pencil size={12} className="mr-1 inline" />{t('knowledge.list.editBtn')}
                          </Button>
                        )}
                        <Button size="xs" className="ml-auto" disabled={busy} title={t('knowledge.list.retireBtnHint')}
                          onClick={() => void act(asset, 'retire')}>
                          <Archive size={12} className="mr-1 inline" />{t('knowledge.list.retireBtn')}
                        </Button>
                      </div>
                    </>
                  )}
                </article>
              );
            })}</div>
            <div className="mt-3">
              <Pagination total={assetTotal} page={assetPage} pageSize={assetPageSize}
                onPageChange={(next) => { setAssetPage(next); setSelected(new Set()); }}
                onPageSizeChange={(size) => { setAssetPageSize(size); setAssetPage(1); setSelected(new Set()); }}
                labels={paginationLabels('asset')} loading={busy} />
            </div>
          </>}
      </Panel>

      {(creating || editing) && (
        <KnowledgeAssetFormDrawer
          asset={editing}
          catalogEmpty={catalogEmpty}
          onClose={() => { setCreating(false); setEditing(null); setClarifyEditing(''); }}
          onSaved={() => {
            setCreating(false); setEditing(null);
            // 上下位判定框「是」进入的改写：抽屉保存即确认改写（clarify_done 已随更新落库，后端自动重判）
            if (clarifyEditing) {
              setNotice(t('knowledge.list.hierarchyRewriteDone', { title: clarifyEditing }));
              setClarifyEditing('');
            }
            void refresh().catch((error: Error) => setNotice(error.message));
          }}
        />
      )}
      </>)}
    </div>
  );
}
