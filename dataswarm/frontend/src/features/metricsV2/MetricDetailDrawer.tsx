// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
/** 指标详情抽屉：概要 → 当前口径 → 术语绑定 → 修订历史（折叠）→ 语义上下文。
 *
 * 口径不可变：改口径的入口是「新建修订」（candidate），发布后才生效；
 * 本抽屉只读展示历史，不就地编辑修订。阅读主线：先答「现在是什么口径」，
 * 历史与待办（候选映射确认、术语绑定）靠后，内部标识（definition_ref、
 * release_id）不进人读界面。颜色一律走主题 token（见 ui.ts 头注释）。
 *
 * 排版语言：区块统一 SectionCard（圆角卡片 + 节标题），accent 区块用
 * 边框与标题圆点表达强调（不做大色块底）；字段名/粒度等代码型值用 Chip
 * 呈现，区别于普通文案。
 */

import { Fragment, useCallback, useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import {
  metricsV2Api,
  type GlossaryTermOption,
  type V2MetricDetail,
  type V2MetricTerms,
  type V2RevisionSummary,
  type V2SemanticContext,
} from './api';
import { MetricSchemaGraph } from './MetricSchemaGraph';
import { SchemaSubgraphView } from './SchemaSubgraphView';
import {
  badge,
  btn,
  btnPrimary,
  enumLabel,
  formatTime,
} from './ui';
import { ChevronDown, ChevronRight, X } from 'lucide-react';

/** 代码型值的统一胶囊（字段名 / 粒度 / 表名）：mono 字体 + muted 底，与普通文案拉开层次。 */
function Chip({ children, title }: { children: React.ReactNode; title?: string }) {
  return (
    <span title={title}
          className="inline-flex items-center rounded bg-bg-muted px-1.5 py-0.5 font-mono text-xs text-text">
      {children}
    </span>
  );
}

/** 字段名数组 → Chip 列表；空数组返回「—」占位。 */
function ChipList({ values }: { values: string[] }) {
  if (!values.length) return <span className="text-text-weak">—</span>;
  return (
    <span className="flex flex-wrap gap-1">
      {values.map((v) => <Chip key={v}>{v}</Chip>)}
    </span>
  );
}

/** 区块容器：详情页所有面板的统一卡片。accent 区块（当前口径 / 语义上下文）
 * 用 accent 边框 + 标题圆点表达强调，避免大色块底在深色主题下突兀。 */
function SectionCard({
  title, accent = false, children,
}: {
  title: React.ReactNode;
  accent?: boolean;
  children: React.ReactNode;
}) {
  return (
    <section className={`rounded-xl border p-4 ${accent ? 'border-accent/40' : 'border-border'} bg-card`}>
      <div className="mb-3 flex items-center gap-2">
        {accent && <span className="h-1.5 w-1.5 shrink-0 rounded-full bg-accent" aria-hidden="true" />}
        <h4 className="text-sm font-medium text-text-strong">{title}</h4>
      </div>
      {children}
    </section>
  );
}

/** 键值网格：口径字段的统一排版（替代分号拼行）。 */
function FactGrid({ items }: { items: Array<[string, React.ReactNode]> }) {
  return (
    <div className="grid grid-cols-[7rem_1fr] gap-x-4 gap-y-1.5 text-xs">
      {items.map(([name, value]) => (
        <Fragment key={name}>
          <span className="whitespace-nowrap pt-px text-text-muted">{name}</span>
          <span className="min-w-0 break-words text-text">{value ?? '—'}</span>
        </Fragment>
      ))}
    </div>
  );
}

/** 单个修订的口径细节：字段网格 + 表达式 + 数据绑定 + 候选映射确认。 */
function RevisionBody({
  rev, busy, onConfirmMap,
}: {
  rev: V2RevisionSummary;
  busy: boolean;
  onConfirmMap: (mappingId: string, reject: boolean) => void;
}) {
  const { t } = useTranslation();
  const hasCandidateMaps = !!rev.candidate_maps?.length;
  const miniBtnConfirm = 'rounded bg-accent px-2 py-0.5 text-xs text-accent-foreground hover:bg-accent-hover disabled:opacity-40';
  const miniBtnReject = 'rounded border border-border px-2 py-0.5 text-xs text-text-muted hover:text-text disabled:opacity-40';
  return (
    <div className="space-y-3">
      <FactGrid items={[
        [t('biMetrics.detail.metricType'), enumLabel(t, 'type', rev.metric_type)],
        [t('biMetrics.detail.unit'), rev.unit || <span className="text-text-weak">—</span>],
        [t('biMetrics.detail.timeDimension'),
          rev.time_dimension ? <Chip>{rev.time_dimension}</Chip> : <span className="text-text-weak">—</span>],
        [t('biMetrics.detail.timeGrain'),
          rev.time_grains.length
            ? <span className="flex flex-wrap gap-1">
                {rev.time_grains.map((g) => (
                  <Chip key={g}>{enumLabel(t, 'grain', g)}</Chip>
                ))}
              </span>
            : <span className="text-text-weak">—</span>],
        [t('biMetrics.detail.allowedDimensions'), <ChipList values={rev.allowed_dimensions} />],
        [t('biMetrics.detail.dependencies'), <ChipList values={rev.dependencies} />],
      ]} />
      {rev.unparsed_reason && (
        <p className="text-xs text-danger">
          {t('biMetrics.detail.unparsedReason', { reason: rev.unparsed_reason })}
        </p>
      )}
      {rev.expression_sql && (
        <div>
          <div className="mb-1.5 text-xs text-text-muted">{t('biMetrics.detail.expressionSql')}</div>
          <pre className="overflow-x-auto whitespace-pre-wrap rounded-lg border border-border bg-bg-muted p-2.5 font-mono text-xs text-text">
            {rev.expression_sql}
          </pre>
        </div>
      )}
      {!!rev.bindings?.length && (
        <div>
          <div className="mb-1.5 text-xs text-text-muted">{t('biMetrics.detail.dataBindings')}</div>
          <div className="space-y-1.5">
            {rev.bindings.map((binding) => (
              <div key={binding.binding_id} className="flex flex-wrap items-center gap-2 text-xs text-text">
                <span className={badge(binding.verify_status === 'verified' ? 'green' : 'amber')}>
                  {enumLabel(t, 'bindingStatus', binding.verify_status)}
                </span>
                <span className="font-mono">{binding.source_table || t('biMetrics.detail.noTableBound')}</span>
                <span className="text-text-muted">
                  {t('biMetrics.detail.columnMappingCount', { count: Object.keys(binding.column_map).length })}
                </span>
              </div>
            ))}
          </div>
        </div>
      )}
      {hasCandidateMaps && (
        <div>
          <div className="mb-1.5 text-xs font-medium text-warn">
            {t('biMetrics.detail.candidateMapsTitle')}
          </div>
          <div className="space-y-1.5">
            {rev.candidate_maps!.map((cm) => (
              <div key={cm.mapping_id}
                   className="flex flex-wrap items-center gap-2 rounded-lg border border-warn/40 bg-warn-subtle px-2.5 py-1.5 text-xs">
                <span className="font-mono">{cm.relation_type}</span>
                <span className="min-w-0 flex-1 truncate" title={cm.evidence}>→ {cm.target_ref}</span>
                <button className={miniBtnConfirm} disabled={busy}
                        onClick={() => onConfirmMap(cm.mapping_id, false)}>
                  {t('biMetrics.detail.confirm')}
                </button>
                <button className={miniBtnReject} disabled={busy}
                        onClick={() => onConfirmMap(cm.mapping_id, true)}>
                  {t('biMetrics.detail.reject')}
                </button>
              </div>
            ))}
          </div>
        </div>
      )}
    </div>
  );
}

/** 术语绑定面板：指标 ↔ 业务术语（界面链路——点选即确认，无需二次 confirm）。
 *
 * 绑定是分析侧「术语直达指标」漏斗的燃料：术语精确命中且唯一链到一个已发布
 * 指标时，提问可跳过指标候选甄别直接取数。
 */
function TermBindingPanel({ metricKey, published }: { metricKey: string; published: boolean }) {
  const { t } = useTranslation();
  const [bound, setBound] = useState<V2MetricTerms | null>(null);
  const [options, setOptions] = useState<GlossaryTermOption[]>([]);
  const [picked, setPicked] = useState('');
  const [note, setNote] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');

  const reload = useCallback(() => {
    setError('');
    void (async () => {
      try {
        setBound(await metricsV2Api.listTerms(metricKey));
      } catch (e) {
        setError(e instanceof Error ? e.message : String(e));
      }
    })();
  }, [metricKey]);

  useEffect(() => {
    reload();
    void (async () => {
      try {
        const payload = await metricsV2Api.glossaryTerms();
        setOptions((payload.terms ?? []).filter((term) => term.status !== 'deprecated'));
      } catch {
        setOptions([]);   // 术语库不可用：绑定区降级为只读，不阻断指标页
      }
    })();
  }, [reload]);

  const act = (fn: () => Promise<string>) => {
    setBusy(true);
    setError('');
    void (async () => {
      try {
        setNote(await fn());
        reload();
      } catch (e) {
        setError(e instanceof Error ? e.message : String(e));
      } finally {
        setBusy(false);
      }
    })();
  };

  const bind = () => {
    if (!picked) return;
    act(async () => {
      const result = await metricsV2Api.bindTerm(metricKey, picked, 'web-user');
      setPicked('');
      const parts = [t('biMetrics.detail.boundNotice', { name: result.term.name })];
      if (result.warnings.length) parts.push(result.warnings.join(t('biMetrics.sep.item')));
      if (result.reproject_required) {
        parts.push(t('biMetrics.detail.reprojectNote'));
      } else if (!published) {
        parts.push(t('biMetrics.detail.notPublishedBindNote'));
      }
      return parts.join(t('biMetrics.sep.pipe'));
    });
  };

  const terms = bound?.terms ?? [];
  return (
    <SectionCard title={t('biMetrics.detail.termBindingTitle')}>
      <p className="mb-2 text-xs text-text-muted">{t('biMetrics.detail.termBindingHint')}</p>
      {terms.length > 0 ? (
        <div className="space-y-1.5">
          {terms.map((term) => (
            <div key={term.mapping_id}
                 className="flex items-center gap-2 rounded-lg border border-transparent bg-bg-muted px-2 py-1.5 text-xs">
              <span className={badge(term.status === 'confirmed' ? 'green' : 'amber')}>
                {term.status === 'confirmed' ? t('biMetrics.detail.confirmed') : term.status}
              </span>
              {term.resolved ? (
                <span className="min-w-0 flex-1 truncate text-text" title={term.definition}>
                  {term.name}<span className="ml-1.5 text-text-muted">{term.definition}</span>
                </span>
              ) : (
                <span className="min-w-0 flex-1 truncate text-warn" title={term.evidence}>
                  {t('biMetrics.detail.termMissing', { ref: term.target_ref })}
                </span>
              )}
              {term.resolved && (
                <button className={btn} disabled={busy}
                        onClick={() => act(async () => {
                          await metricsV2Api.unbindTerm(metricKey, term.term_id);
                          return t('biMetrics.detail.unboundNotice', { name: term.name });
                        })}>
                  {t('biMetrics.detail.unbind')}
                </button>
              )}
            </div>
          ))}
        </div>
      ) : (
        <p className="text-xs text-text-muted">{t('biMetrics.detail.noTerms')}</p>
      )}
      <div className="relative mt-3 flex items-center gap-2">
        <select className="min-w-0 flex-1 appearance-none rounded border border-border bg-bg-elevated py-1.5 pl-2.5 pr-7 text-xs text-text"
                value={picked} onChange={(e) => setPicked(e.target.value)}>
          <option value="">{t('biMetrics.detail.pickTerm')}</option>
          {options.map((option) => (
            <option key={option.term_id} value={option.term_id}>
              {option.name}{option.synonyms_list?.length
                ? t('biMetrics.detail.termSynonyms',
                    { list: option.synonyms_list.join(t('biMetrics.sep.enum')) })
                : ''}
            </option>
          ))}
        </select>
        <ChevronDown size={14} className="pointer-events-none absolute right-2.5 text-text-muted" aria-hidden="true" />
        <button className={btnPrimary} disabled={!picked || busy} onClick={bind}>
          {t('biMetrics.detail.bind')}
        </button>
      </div>
      {options.length === 0 && (
        <p className="mt-1.5 text-xs text-text-muted">
          {t('biMetrics.detail.noGlossaryTerms')}
        </p>
      )}
      {note && <p className="mt-1.5 text-xs text-ok">{note}</p>}
      {error && <p className="mt-1.5 text-xs text-danger">{error}</p>}
    </SectionCard>
  );
}

interface MetricDetailDrawerProps {
  metricKey: string;
  onClose: () => void;
  /** 候选映射确认等会改变列表的动作后通知父级刷新 */
  onChanged: () => void;
  /** 打开「新建修订」表单（口径以当前修订预填） */
  onCreateRevision: (detail: V2MetricDetail) => void;
}

export function MetricDetailDrawer({
  metricKey, onClose, onChanged, onCreateRevision,
}: MetricDetailDrawerProps) {
  const { t } = useTranslation();
  const [detail, setDetail] = useState<V2MetricDetail | null>(null);
  const [ctx, setCtx] = useState<V2SemanticContext | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');

  const reload = useCallback(() => {
    setError('');
    void (async () => {
      try {
        setDetail(await metricsV2Api.getMetric(metricKey));
      } catch (e) {
        setError(e instanceof Error ? e.message : String(e));
      }
    })();
  }, [metricKey]);

  useEffect(() => { reload(); }, [reload]);

  const confirmMap = (mappingId: string, reject: boolean) => {
    setBusy(true);
    setError('');
    void (async () => {
      try {
        await metricsV2Api.confirmMapping(mappingId, 'web-user', reject);
        reload();
        onChanged();
      } catch (e) {
        setError(e instanceof Error ? e.message : String(e));
      } finally {
        setBusy(false);
      }
    })();
  };

  const loadContext = () => {
    setBusy(true);
    setError('');
    void (async () => {
      try {
        setCtx(await metricsV2Api.context(metricKey));
      } catch (e) {
        setError(e instanceof Error ? e.message : String(e));
      } finally {
        setBusy(false);
      }
    })();
  };

  const latestOf = (revs: V2RevisionSummary[]) =>
    revs.reduce((a, b) => (b.revision_no > a.revision_no ? b : a));
  const currentRevision = detail?.revisions.find((rev) => rev.revision_id === detail.metric.current_revision_id);
  const published = currentRevision?.status === 'published';
  const publishedRevs = published && currentRevision ? [currentRevision] : [];
  const activeRevision = currentRevision ?? (detail?.revisions.length ? latestOf(detail.revisions) : null);
  // 历史修订按版本号倒序（新在上）；有待确认映射的 candidate 默认展开
  const revisionsDesc = detail ? [...detail.revisions].sort((a, b) => b.revision_no - a.revision_no) : [];

  return (
    <div className="fixed inset-0 z-50 flex justify-end bg-black/40" onClick={onClose}>
      <div className="flex h-full w-full max-w-3xl flex-col border-l border-border bg-bg shadow-2xl"
           onClick={(e) => e.stopPropagation()}>
        <div className="flex items-center justify-between border-b border-border px-5 py-4">
          <div className="min-w-0">
            <div className="flex items-center gap-2">
              <h3 className="truncate text-lg font-semibold text-text-strong">
                {detail?.metric.name ?? metricKey}
              </h3>
              {detail && (
                <span className={badge(published ? 'green' : 'gray')}>
                  {currentRevision?.status === 'outdated'
                    ? t('biMetrics.enum.revisionStatus.outdated')
                    : published ? t('biMetrics.enum.revisionStatus.published')
                    : t('biMetrics.detail.unpublished')}
                </span>
              )}
              {detail && detail.pending_concept_maps > 0 && (
                <span className={badge('amber')}>
                  {t('biMetrics.detail.pendingMaps', { count: detail.pending_concept_maps })}
                </span>
              )}
            </div>
            <div className="mt-1 font-mono text-xs text-text-muted">{metricKey}</div>
          </div>
          <button className="rounded p-1.5 text-text-muted transition-colors hover:bg-secondary hover:text-text"
                  onClick={onClose} aria-label={t('biMetrics.detail.close')}>
            <X size={18} />
          </button>
        </div>

        <div className="flex-1 space-y-4 overflow-y-auto p-5">
          {error && (
            <div className="rounded border border-danger/40 bg-danger-subtle px-3 py-2 text-sm text-danger">
              {error}
            </div>
          )}
          {!detail && !error && <div className="text-sm text-text-muted">{t('biMetrics.detail.loading')}</div>}
          {detail && activeRevision && (
            <>
              <div className="space-y-2">
                {detail.metric.description && (
                  <p className="text-sm leading-relaxed text-text">{detail.metric.description}</p>
                )}
                <div className="flex flex-wrap gap-x-4 gap-y-1 text-xs text-text-muted">
                  <span>{t('biMetrics.detail.ownerLabel', { value: detail.metric.owner || '—' })}</span>
                  <span>{t('biMetrics.detail.updatedAtLabel', { value: formatTime(detail.metric.updated_at) })}</span>
                  <span>{t('biMetrics.detail.revisionCountLabel', { count: detail.revisions.length })}</span>
                </div>
                <div className="flex gap-2 pt-1">
                  <button className={btnPrimary} disabled={busy}
                          onClick={() => onCreateRevision(detail)}>
                    {t('biMetrics.detail.createRevision')}
                  </button>
                  <button className={btn} disabled={busy || !published}
                          title={published ? undefined
                            : t('biMetrics.detail.contextNotPublishedHint')}
                          onClick={loadContext}>
                    {t('biMetrics.detail.viewContext')}
                  </button>
                </div>
              </div>

              {/* 当前口径：打开详情第一眼要回答的问题 */}
              <SectionCard
                accent
                title={<span className="flex items-center gap-2">
                  {publishedRevs.length
                    ? t('biMetrics.detail.activeCaliber')
                    : t('biMetrics.detail.latestCaliberUnpublished')}
                  <span className="font-mono text-xs font-normal text-text-muted">
                    r{activeRevision.revision_no}
                  </span>
                </span>}>
                {activeRevision.status === 'outdated' && (
                  <div className="mb-2 text-xs text-warn">
                    {t('biMetrics.detail.outdatedHint')}
                    {activeRevision.outdated_details?.map((item) => (
                      <div key={item.event_id}>{item.reason} · {item.event_id} · {item.created_at}</div>
                    ))}
                  </div>
                )}
                <RevisionBody rev={activeRevision} busy={busy} onConfirmMap={confirmMap} />
              </SectionCard>

              <TermBindingPanel
                metricKey={detail.metric.metric_key}
                published={published}
              />

              {revisionsDesc.length > 0 && (
                <SectionCard
                  title={t('biMetrics.detail.revisionHistory', { count: detail.revisions.length })}>
                  <div className="space-y-1">
                    {revisionsDesc.map((rev) => (
                      <details key={rev.revision_id} className="group"
                               open={rev.status !== 'published' && !!rev.candidate_maps?.length}>
                        <summary className="flex cursor-pointer list-none items-center gap-2 rounded-lg px-2 py-1.5 text-xs hover:bg-bg-hover">
                          <span className="font-mono text-text-muted">r{rev.revision_no}</span>
                          <span className={badge(rev.status === 'published' ? 'green'
                            : rev.status === 'retired' ? 'gray' : 'amber')}>
                            {enumLabel(t, 'revisionStatus', rev.status)}
                          </span>
                          {rev.revision_id === activeRevision.revision_id && (
                            <span className={badge('blue')}>{t('biMetrics.detail.currentlyActive')}</span>
                          )}
                          <span className="min-w-0 truncate text-text-muted">
                            {enumLabel(t, 'type', rev.metric_type)}
                            {rev.unit ? ` · ${rev.unit}` : ''}
                          </span>
                          {!!rev.candidate_maps?.length && (
                            <span className="shrink-0 text-warn">
                              {t('biMetrics.detail.pendingMaps', { count: rev.candidate_maps.length })}
                            </span>
                          )}
                          <ChevronRight size={14}
                                        className="ml-auto shrink-0 text-text-weak transition-transform group-open:rotate-90"
                                        aria-label={t('biMetrics.detail.expandCollapse')} />
                        </summary>
                        <div className="px-2 pb-2 pt-1.5">
                          <RevisionBody rev={rev} busy={busy} onConfirmMap={confirmMap} />
                        </div>
                      </details>
                    ))}
                  </div>
                </SectionCard>
              )}

              {ctx && (
                <SectionCard accent title={t('biMetrics.detail.semanticContext')}>
                  <FactGrid items={[
                    [t('biMetrics.detail.name'), ctx.context.label],
                    [t('biMetrics.detail.formulaSummary'),
                      <span className="font-mono">{ctx.context.formula_summary}</span>],
                    [t('biMetrics.detail.concept'), ctx.context.concept ?? '—'],
                    [t('biMetrics.detail.numDenom'),
                      `${ctx.context.numerator ?? '—'} / ${ctx.context.denominator ?? '—'}`],
                    [t('biMetrics.detail.timeFieldLabel'),
                      ctx.context.time_field ? <Chip>{ctx.context.time_field}</Chip> : '—'],
                    [t('biMetrics.detail.groupByFields'),
                      <ChipList values={ctx.context.group_by_fields} />],
                    [t('biMetrics.detail.dependencies'),
                      ctx.context.dependencies.map((d) =>
                        t('biMetrics.detail.dependencyItem', {
                          metricKey: d.metric_key,
                          roles: d.roles.map((r) => enumLabel(t, 'depRole', r))
                            .join(t('biMetrics.sep.enum')),
                          fields: d.fields.join(t('biMetrics.sep.enum')),
                        })).join(t('biMetrics.sep.item')) || '—'],
                  ]} />
                  {ctx.context.schema && (
                    <div className="mt-3">
                      <SchemaSubgraphView sub={ctx.context.schema}
                          snapshotId={ctx.context.schema_snapshot_id} />
                      {ctx.context.drift && (
                        <div className="mt-1.5 text-xs text-warn">
                          {t('biMetrics.detail.schemaDrift')}
                        </div>
                      )}
                    </div>
                  )}
                  <div className="mt-3">
                    <div className="mb-2 text-xs font-medium text-text">
                      {t('biMetrics.detail.graphTitle')}
                    </div>
                    <MetricSchemaGraph ctx={ctx} />
                  </div>
                </SectionCard>
              )}
            </>
          )}
        </div>
      </div>
    </div>
  );
}
