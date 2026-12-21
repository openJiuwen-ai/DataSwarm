// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
/** 指标新建 / 编辑身份 / 新建修订共用抽屉。
 *
 * 领域约束：口径（修订）不可变——「改口径」永远产生一个新的 candidate 修订，
 * 发布后才生效；编辑模式只改名称/说明/负责人。
 * 新建包含物理绑定区：原子指标发布要求绑定 verified，没有绑定就发不了布。
 *
 * 选择项一律走下拉：数据源/源表来自数据源目录，时间维度/允许维度来自表结构，
 * 依赖指标来自已有指标列表；读不到结构时降级为手动输入（并给出提示）。
 */

import { useCallback, useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Button, Field, inputClass } from '../_shared/ui';
import {
  metricsV2Api,
  type V2BindingDraft,
  type V2DatasourceOption,
  type V2MetricDetail,
  type V2MetricListItem,
  type V2RevisionWritePayload,
} from './api';
import { joinList, splitList } from './ui';
import { X } from 'lucide-react';

export type MetricFormMode = 'create' | 'edit' | 'revision';

const METRIC_TYPES: { value: string; labelKey: string; hintKey: string }[] = [
  {
    value: 'atomic',
    labelKey: 'biMetrics.form.types.atomic.label',
    hintKey: 'biMetrics.form.types.atomic.hint',
  },
  {
    value: 'derived',
    labelKey: 'biMetrics.form.types.derived.label',
    hintKey: 'biMetrics.form.types.derived.hint',
  },
  {
    value: 'ratio',
    labelKey: 'biMetrics.form.types.ratio.label',
    hintKey: 'biMetrics.form.types.ratio.hint',
  },
];

const TIME_GRAINS = ['day', 'week', 'month', 'year'];
const UNIT_OPTIONS = ['CNY', 'CNY/order', '元', '%', '单', '人', '次'];
const EMPTY_VALUES: string[] = [];

/** 'schema.table' → ['schema', 'table']；裸表名 → ['', name]。 */
function splitTableRef(ref: string): [string, string] {
  const index = ref.lastIndexOf('.');
  return index > 0 ? [ref.slice(0, index), ref.slice(index + 1)] : ['', ref];
}

interface MetricFormDrawerProps {
  /** 显隐开关：组件由父级常挂载，关闭不卸载——create 模式已写内容保留为缓存（防误触丢失） */
  open: boolean;
  mode: MetricFormMode;
  metric?: V2MetricListItem | null;
  /** 新建修订时用于预填当前修订口径与绑定 */
  detail?: V2MetricDetail | null;
  onClose: () => void;
  onSaved: (message: string) => void;
}

/** 单值下拉：有候选时用 select（预填值不在候选里也补一条），无候选时降级为输入框。 */
function PickSelect({ value, options, placeholder, onChange }: {
  value: string;
  options: string[];
  placeholder: string;
  onChange: (value: string) => void;
}) {
  const all = value && !options.includes(value) ? [value, ...options] : options;
  if (!all.length) {
    return (
      <input className={inputClass} value={value} placeholder={placeholder}
             onChange={(e) => onChange(e.target.value)} />
    );
  }
  return (
    <select className={inputClass} value={value} onChange={(e) => onChange(e.target.value)}>
      <option value="">{placeholder}</option>
      {all.map((option) => <option key={option} value={option}>{option}</option>)}
    </select>
  );
}

/** 多值选择：已选项为 chip，可从下拉添加，也可输入自定义值后回车添加。 */
function MultiPick({ values, options, placeholder, onChange }: {
  values: string[];
  options: string[];
  placeholder: string;
  onChange: (next: string[]) => void;
}) {
  const { t } = useTranslation();
  const [draft, setDraft] = useState('');
  const add = (raw: string) => {
    const value = raw.trim();
    if (value && !values.includes(value)) onChange([...values, value]);
  };
  return (
    <div className="space-y-1.5">
      <div className="flex flex-wrap gap-1">
        {values.map((value) => (
          <span key={value}
                className="inline-flex items-center gap-1 rounded bg-accent-subtle px-2 py-0.5 text-xs text-text-link">
            {value}
            <button type="button" className="opacity-60 hover:opacity-100"
                    onClick={() => onChange(values.filter((item) => item !== value))}>
              ×
            </button>
          </span>
        ))}
        {values.length === 0 && <span className="text-xs text-text-muted">{t('biMetrics.form.noneSelected')}</span>}
      </div>
      <div className="flex gap-2">
        {options.length > 0 && (
          <select className={inputClass} value=""
                  onChange={(e) => add(e.target.value)}>
            <option value="">{placeholder}</option>
            {options.filter((option) => !values.includes(option))
              .map((option) => <option key={option} value={option}>{option}</option>)}
          </select>
        )}
        <input className={`${inputClass} ${options.length ? 'max-w-48' : ''}`}
               value={draft}
               placeholder={options.length ? t('biMetrics.form.customEnter') : t('biMetrics.form.inputEnter')}
               onChange={(e) => setDraft(e.target.value)}
               onKeyDown={(e) => {
                 if (e.key === 'Enter') {
                   e.preventDefault();
                   add(draft);
                   setDraft('');
                 }
               }} />
      </div>
    </div>
  );
}

/** 带候选提示的单值输入（单位等允许自由填写的字段）。 */
function SuggestInput({ value, options, listId, placeholder, onChange }: {
  value: string;
  options: string[];
  listId: string;
  placeholder: string;
  onChange: (value: string) => void;
}) {
  return (
    <>
      <input className={inputClass} list={listId} value={value} placeholder={placeholder}
             onChange={(e) => onChange(e.target.value)} />
      <datalist id={listId}>
        {options.map((option) => <option key={option} value={option} />)}
      </datalist>
    </>
  );
}

export function MetricFormDrawer({ open, mode, metric, detail, onClose, onSaved }: MetricFormDrawerProps) {
  const { t } = useTranslation();
  const isEdit = mode === 'edit';
  const recoveryRevision = detail?.revisions.find((item) => item.revision_id === detail.metric.current_revision_id
    && item.status === 'outdated');
  const latest = mode === 'revision' ? recoveryRevision ?? detail?.revisions[0] : undefined;
  const latestBinding = latest?.bindings?.[0];

  const [metricKey, setMetricKey] = useState(metric?.metric_key ?? '');
  const [name, setName] = useState(metric?.name ?? '');
  const [description, setDescription] = useState(metric?.description ?? '');
  const [owner, setOwner] = useState(metric?.owner ?? '');

  const [metricType, setMetricType] = useState(latest?.metric_type ?? 'atomic');
  const [expression, setExpression] = useState(latest?.expression_sql ?? '');
  const [unit, setUnit] = useState(latest?.unit ?? '');
  const [synonyms, setSynonyms] = useState(joinList(latest?.synonyms));
  const [timeDimension, setTimeDimension] = useState(latest?.time_dimension ?? '');
  const [allowedDimensions, setAllowedDimensions] = useState<string[]>(latest?.allowed_dimensions ?? []);
  const [timeGrains, setTimeGrains] = useState<string[]>(latest?.time_grains ?? []);
  const [dependencies, setDependencies] = useState<string[]>(latest?.dependencies ?? []);
  const [zeroDenominator, setZeroDenominator] = useState(latest?.zero_denominator ?? '');

  const [bindingAlias, setBindingAlias] = useState(
    latestBinding?.datasource_alias || latestBinding?.datasource_ref || '');
  const [bindingTable, setBindingTable] = useState(latestBinding?.source_table ?? '');
  const [columnMapJson, setColumnMapJson] = useState(
    latestBinding?.column_map ? JSON.stringify(latestBinding.column_map, null, 2) : '');
  const [showAdvanced, setShowAdvanced] = useState(false);

  const [datasources, setDatasources] = useState<V2DatasourceOption[]>([]);
  const [datasourcesReady, setDatasourcesReady] = useState(isEdit);
  const [metricOptions, setMetricOptions] = useState<string[]>([]);
  const [tableOptions, setTableOptions] = useState<string[]>([]);
  const [columnOptions, setColumnOptions] = useState<string[]>(EMPTY_VALUES);
  const [structureNote, setStructureNote] = useState('');
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState('');

  // edit/revision 打开时按目标指标重新预填（避免上次上下文串数据）；create 不清空，保留已写内容
  const applyContext = useCallback(() => {
    const revision = mode === 'revision' ? recoveryRevision ?? detail?.revisions[0] : undefined;
    const revisionBinding = revision?.bindings?.[0];
    setMetricKey(metric?.metric_key ?? '');
    setName(metric?.name ?? '');
    setDescription(metric?.description ?? '');
    setOwner(metric?.owner ?? '');
    setMetricType(revision?.metric_type ?? 'atomic');
    setExpression(revision?.expression_sql ?? '');
    setUnit(revision?.unit ?? '');
    setSynonyms(joinList(revision?.synonyms));
    setTimeDimension(revision?.time_dimension ?? '');
    setAllowedDimensions(revision?.allowed_dimensions ?? []);
    setTimeGrains(revision?.time_grains ?? []);
    setDependencies(revision?.dependencies ?? []);
    setZeroDenominator(revision?.zero_denominator ?? '');
    setBindingAlias(revisionBinding?.datasource_alias || revisionBinding?.datasource_ref || '');
    setBindingTable(revisionBinding?.source_table ?? '');
    setColumnMapJson(revisionBinding?.column_map
      ? JSON.stringify(revisionBinding.column_map, null, 2) : '');
    setShowAdvanced(false);
    setError('');
  }, [mode, metric, detail, recoveryRevision]);

  useEffect(() => {
    if (!open) return;
    if (mode !== 'create') applyContext();
    else setError('');
  }, [open, mode, applyContext]);

  // 清空全部已写内容（create 缓存重置），数据源/表/列候选随绑定字段联动归零
  const resetAll = () => {
    setMetricKey('');
    setName('');
    setDescription('');
    setOwner('');
    setMetricType('atomic');
    setExpression('');
    setUnit('');
    setSynonyms('');
    setTimeDimension('');
    setAllowedDimensions([]);
    setTimeGrains([]);
    setDependencies([]);
    setZeroDenominator('');
    setBindingAlias('');
    setBindingTable('');
    setColumnMapJson('');
    setShowAdvanced(false);
    setError('');
  };

  useEffect(() => {
    if (!open || isEdit) return;
    void (async () => {
      try {
        const payload = await metricsV2Api.datasources();
        // 可读结构（有 source_id 的托管源）排前面，YAML 只读源仍可选但通常读不到目录
        setDatasources([...(payload.datasources ?? [])].sort(
          (a, b) => Number(b.managed ?? false) - Number(a.managed ?? false)));
      } catch {
        setDatasources([]);   // 数据源模块不可用：绑定区降级为手填
      } finally {
        setDatasourcesReady(true);
      }
    })();
  }, [open, isEdit]);

  useEffect(() => {
    if (!open || isEdit) return;
    void (async () => {
      try {
        const payload = await metricsV2Api.listMetrics();
        setMetricOptions(payload.metrics.map((item) => item.metric_key)
          .filter((key) => key !== metric?.metric_key));
      } catch {
        setMetricOptions([]);
      }
    })();
  }, [open, isEdit, metric?.metric_key]);

  // 源表候选：数据源变化 → 拉目录；YAML 只读源读不到 → 降级手填
  const selectedSource = datasources.find((source) =>
    source.source_id === bindingAlias || source.ref === bindingAlias);
  const catalogSourceId = selectedSource?.source_id ?? '';
  useEffect(() => {
    if (isEdit || !bindingAlias) {
      setTableOptions([]);
      setStructureNote('');
      return;
    }
    if (!datasourcesReady) {
      setStructureNote(t('biMetrics.form.readingSourceInfo'));
      return;
    }
    if (!catalogSourceId) {
      setTableOptions([]);
      setStructureNote(t('biMetrics.form.noCatalog'));
      return;
    }
    let cancelled = false;
    setStructureNote(t('biMetrics.form.readingCatalog'));
    void (async () => {
      try {
        const catalog = await metricsV2Api.sourceCatalog(catalogSourceId);
        if (cancelled) return;
        const defaultDatabase = selectedSource?.database ?? '';
        const tables = new Set<string>();
        for (const schema of catalog.schemas ?? []) {
          for (const table of schema.tables) {
            // 连接默认库之外的表带库名前缀（MySQL/Doris 的 db.table 可执行）
            tables.add(schema.name && schema.name !== defaultDatabase
              ? `${schema.name}.${table.name}` : table.name);
          }
        }
        for (const dataset of catalog.datasets ?? []) {
          tables.add(dataset.name);
        }
        setTableOptions([...tables]);
        setStructureNote('');
      } catch (e) {
        if (cancelled) return;
        setTableOptions([]);
        setStructureNote(t('biMetrics.form.manualTableHint', {
          message: e instanceof Error ? e.message : t('biMetrics.form.readFailed'),
        }));
      }
    })();
    return () => { cancelled = true; };
  }, [bindingAlias, catalogSourceId, datasourcesReady, selectedSource?.database, isEdit, t]);

  // 列候选：源表变化 → 拉表结构；维度存裸列名（编译/校验/图投影都按列名匹配）
  useEffect(() => {
    if (isEdit || !catalogSourceId || !bindingTable) {
      setColumnOptions(EMPTY_VALUES);
      return;
    }
    const [schemaName, dataset] = splitTableRef(bindingTable);
    let cancelled = false;
    void (async () => {
      try {
        const schema = await metricsV2Api.sourceSchema(catalogSourceId, dataset, schemaName);
        if (cancelled) return;
        setColumnOptions((schema.columns ?? []).map((column) => column.name));
      } catch {
        if (!cancelled) setColumnOptions(EMPTY_VALUES);
      }
    })();
    return () => { cancelled = true; };
  }, [catalogSourceId, bindingTable, isEdit]);

  const title = mode === 'create' ? t('biMetrics.form.createTitle')
    : mode === 'revision'
      ? t('biMetrics.form.revisionTitle', { name: metric?.name ?? metricKey })
      : t('biMetrics.form.editTitle');

  const toggleGrain = (grain: string) => {
    setTimeGrains((prev) => prev.includes(grain)
      ? prev.filter((item) => item !== grain) : [...prev, grain]);
  };

  const buildBinding = (): V2BindingDraft | undefined => {
    const alias = bindingAlias.trim();
    const table = bindingTable.trim();
    const raw = columnMapJson.trim();
    if (!alias && !table && !raw) return undefined;
    if (!alias || !table) {
      throw new Error(t('biMetrics.form.errors.bindingRequired'));
    }
    let columnMap: Record<string, string> | undefined;
    if (raw) {
      let parsed: unknown;
      try {
        parsed = JSON.parse(raw);
      } catch {
        throw new Error(t('biMetrics.form.errors.columnMapBadJson'));
      }
      if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
        throw new Error(t('biMetrics.form.errors.columnMapNotObject'));
      }
      columnMap = Object.fromEntries(
        Object.entries(parsed as Record<string, unknown>)
          .map(([key, value]) => [key, String(value)]));
    }
    return {
      datasource_alias: alias,
      source_table: table,
      ...(columnMap ? { column_map: columnMap } : {}),
    };
  };

  const save = () => {
    setError('');
    setSaving(true);
    void (async () => {
      try {
        if (isEdit) {
          if (!name.trim()) throw new Error(t('biMetrics.form.errors.nameRequired'));
          await metricsV2Api.updateMetric(metricKey, {
            name: name.trim(), description: description.trim(), owner: owner.trim(),
          });
          onSaved(t('biMetrics.form.savedIdentity'));
          return;
        }
        const key = metricKey.trim();
        const displayName = name.trim();
        if (!key) throw new Error(t('biMetrics.form.errors.keyRequired'));
        if (!displayName) throw new Error(t('biMetrics.form.errors.nameRequired'));
        if (metricType === 'atomic' && !expression.trim()) {
          throw new Error(t('biMetrics.form.errors.atomicExpressionRequired'));
        }
        if (metricType !== 'atomic' && dependencies.length === 0) {
          throw new Error(t('biMetrics.form.errors.dependenciesRequired', {
            type: t(`biMetrics.enum.type.${metricType}`),
          }));
        }
        if (metricType === 'ratio' && dependencies.length !== 2) {
          throw new Error(t('biMetrics.form.errors.ratioDependencies'));
        }
        const revision: V2RevisionWritePayload = {
          metric_type: metricType,
          expression: expression.trim(),
          unit: unit.trim(),
          synonyms: splitList(synonyms),
          time_dimension: timeDimension.trim(),
          allowed_dimensions: allowedDimensions,
          time_grains: timeGrains,
          // 原子指标不声明依赖/零分母；切换类型后旧输入不应带进口径
          dependencies: metricType === 'atomic' ? [] : dependencies,
          zero_denominator: metricType === 'ratio' ? zeroDenominator : '',
        };
        const binding = buildBinding();
        const result = mode === 'create'
          ? await metricsV2Api.createMetric({
              metric_key: key, name: displayName,
              description: description.trim(), owner: owner.trim(),
              revision, ...(binding ? { binding } : {}),
            })
          : await metricsV2Api.createRevision(key, { ...revision, ...(binding ? { binding } : {}) });
        const rev = result.revision;
        const parseNote = rev.unparsed_reason
          ? t('biMetrics.detail.unparsedReason', { reason: rev.unparsed_reason })
          : t('biMetrics.form.parseNote', {
              operator: rev.parsed_operator || '—',
              fields: rev.parsed_fields.join(', ') || '—',
            });
        // 创建成功即清缓存：下次新建从空白开始
        if (mode === 'create') resetAll();
        onSaved(t('biMetrics.form.createdNotice', { no: rev.revision_no, note: parseNote }));
      } catch (e) {
        setError(e instanceof Error ? e.message : String(e));
      } finally {
        setSaving(false);
      }
    })();
  };

  // 关闭时不出 DOM（组件仍挂载，字段 state 保留）
  if (!open) return null;

  const metricTypeMeta = METRIC_TYPES.find((type) => type.value === metricType);
  const aliasOptions = datasources
    .map((source) => ({
      value: source.source_id || source.ref,
      label: t('biMetrics.form.datasourceOption', {
        name: source.workspace_name || source.database || source.source_id || source.ref,
        type: source.type,
        readonly: source.managed ? '' : t('biMetrics.form.datasourceReadonly'),
      }),
    }))
    .filter((option) => option.value);
  if (bindingAlias && !aliasOptions.some((option) => option.value === bindingAlias)) {
    aliasOptions.unshift({
      value: bindingAlias,
      label: t('biMetrics.form.existingBinding', { alias: bindingAlias }),
    });
  }

  return (
    <div className="fixed inset-0 z-50 flex justify-end bg-black/40" onClick={onClose}>
      <div className="flex h-full w-full max-w-2xl flex-col border-l border-border bg-bg shadow-2xl"
           onClick={(e) => e.stopPropagation()}>
        <div className="flex items-center justify-between border-b border-border px-5 py-3">
          <h3 className="text-base font-semibold text-text-strong">{title}</h3>
          <button className="rounded p-1 text-text-muted hover:bg-secondary" onClick={onClose}>
            <X size={18} />
          </button>
        </div>

        <div className="flex-1 space-y-5 overflow-y-auto p-5">
          {mode === 'revision' && latestBinding?.verify_status === 'failed' && (
            <div className="rounded-lg border border-warn p-3 text-xs text-warn">
              {t('biMetrics.detail.outdatedHint')} {latestBinding.verify_detail}
            </div>
          )}
          <section className="space-y-3">
            <h4 className="text-xs font-semibold uppercase tracking-wide text-text-muted">
              {t('biMetrics.form.sectionIdentity')}
            </h4>
            <Field label="metric_key" hint={t('biMetrics.form.keyHint')}>
              <input className={inputClass} value={metricKey} disabled={mode !== 'create'}
                     placeholder={t('biMetrics.form.keyPlaceholder')}
                     onChange={(e) => setMetricKey(e.target.value)} />
            </Field>
            <Field label={t('biMetrics.form.name')}>
              <input className={inputClass} value={name}
                     onChange={(e) => setName(e.target.value)} />
            </Field>
            <Field label={t('biMetrics.form.businessDescription')}>
              <textarea className={`${inputClass} h-20`} value={description}
                        onChange={(e) => setDescription(e.target.value)} />
            </Field>
            <Field label={t('biMetrics.form.owner')}>
              <input className={inputClass} value={owner}
                     onChange={(e) => setOwner(e.target.value)} />
            </Field>
          </section>

          {!isEdit && (
            <>
              {/* 依赖顺序：先定物理来源，口径字段的候选列由它决定 */}
              <section className="space-y-3">
                <h4 className="text-xs font-semibold uppercase tracking-wide text-text-muted">
                  {t('biMetrics.form.sectionPhysical')}
                  <span className="ml-2 font-normal normal-case tracking-normal text-text-muted">
                    {t('biMetrics.form.physicalHint')}
                  </span>
                </h4>
                <div className="grid grid-cols-2 gap-3">
                  <Field label={t('biMetrics.form.datasourceLabel')}
                         hint={!datasourcesReady
                           ? t('biMetrics.form.readingDatasources')
                           : datasources.length === 0
                             ? t('biMetrics.form.noDatasources')
                             : undefined}>
                    <select className={inputClass} value={bindingAlias}
                            onChange={(e) => {
                              setBindingAlias(e.target.value);
                              // 换数据源后旧表/列映射不再适用
                              setBindingTable('');
                              setColumnMapJson('');
                            }}>
                      <option value="">{t('biMetrics.form.pickDatasource')}</option>
                      {aliasOptions.map((option) => (
                        <option key={option.value} value={option.value}>{option.label}</option>
                      ))}
                    </select>
                  </Field>
                  <Field label={t('biMetrics.form.sourceTable')}
                         hint={structureNote
                           || (bindingAlias ? undefined : t('biMetrics.form.pickDatasourceFirst'))}>
                    {bindingAlias ? (
                      <PickSelect value={bindingTable} options={tableOptions}
                                  placeholder={t('biMetrics.form.pickSourceTable')}
                                  onChange={setBindingTable} />
                    ) : (
                      <select className={inputClass} disabled value="">
                        <option value="">{t('biMetrics.form.pickDatasourceFirst')}</option>
                      </select>
                    )}
                  </Field>
                </div>
                {(!bindingAlias || !bindingTable) && (
                  <p className="rounded border border-warn bg-warn-subtle px-3 py-2 text-xs text-warn">
                    {t('biMetrics.form.incompleteBindingWarn')}
                  </p>
                )}
                <button className="text-xs text-text-link hover:underline"
                        onClick={() => setShowAdvanced((prev) => !prev)}>
                  {showAdvanced
                    ? t('biMetrics.form.hideAdvanced')
                    : t('biMetrics.form.showAdvanced')}
                </button>
                {showAdvanced && (
                  <Field label={t('biMetrics.form.columnMapJson')} hint={t('biMetrics.form.columnMapHint')}>
                    <textarea className={`${inputClass} h-32 font-mono text-xs`} value={columnMapJson}
                              onChange={(e) => setColumnMapJson(e.target.value)} />
                  </Field>
                )}
              </section>

              <section className="space-y-3">
                <h4 className="text-xs font-semibold uppercase tracking-wide text-text-muted">
                  {t('biMetrics.form.sectionCaliber')}
                </h4>
                <Field label={t('biMetrics.form.type')}
                       hint={metricTypeMeta ? t(metricTypeMeta.hintKey) : undefined}>
                  <select className={inputClass} value={metricType}
                          onChange={(e) => setMetricType(e.target.value)}>
                    {METRIC_TYPES.map((type) => (
                      <option key={type.value} value={type.value}>{t(type.labelKey)}</option>
                    ))}
                  </select>
                </Field>
                {metricType !== 'atomic' && (
                  <Field label={t('biMetrics.form.dependencyMetrics')}
                         hint={metricType === 'ratio'
                           ? t('biMetrics.form.ratioDepsHint')
                           : t('biMetrics.form.derivedDepsHint')}>
                    <MultiPick values={dependencies} options={metricOptions}
                               placeholder={t('biMetrics.form.addDependency')}
                               onChange={setDependencies} />
                  </Field>
                )}
                <Field label={t('biMetrics.form.aggregationExpression')}
                       hint={columnOptions.length
                         ? t('biMetrics.form.availableColumns', {
                             columns: columnOptions.slice(0, 8).join(', ')
                               + (columnOptions.length > 8
                                 ? t('biMetrics.form.moreColumns', { count: columnOptions.length })
                                 : ''),
                           })
                         : t('biMetrics.form.aggregationExpressionHint')}>
                  <textarea className={`${inputClass} h-24 font-mono text-xs`} value={expression}
                            onChange={(e) => setExpression(e.target.value)} />
                </Field>
                <div className="grid grid-cols-2 gap-3">
                  <Field label={t('biMetrics.form.unit')}>
                    <SuggestInput value={unit} options={UNIT_OPTIONS} listId="metric-unit-options"
                                  placeholder={t('biMetrics.form.pickOrInput')} onChange={setUnit} />
                  </Field>
                  <Field label={t('biMetrics.form.synonymsLabel')} hint={t('biMetrics.form.synonymsHint')}>
                    <input className={inputClass} value={synonyms}
                           onChange={(e) => setSynonyms(e.target.value)} />
                  </Field>
                </div>
                <div className={`grid gap-3 ${metricType === 'ratio' ? 'grid-cols-2' : 'grid-cols-1'}`}>
                  <Field label={t('biMetrics.form.timeDimension')}
                         hint={columnOptions.length
                           ? t('biMetrics.form.candidatesFromColumns')
                           : bindingAlias && bindingTable
                             ? t('biMetrics.form.manualColumns')
                             : t('biMetrics.form.pickSourceForCandidates')}>
                    <PickSelect value={timeDimension} options={columnOptions}
                                placeholder={t('biMetrics.form.pickTimeColumn')}
                                onChange={setTimeDimension} />
                  </Field>
                  {metricType === 'ratio' && (
                    <Field label={t('biMetrics.form.zeroDenominator')}
                           hint={t('biMetrics.form.zeroDenominatorHint')}>
                      <select className={inputClass} value={zeroDenominator}
                              onChange={(e) => setZeroDenominator(e.target.value)}>
                        <option value="">{t('biMetrics.form.zeroDenominatorNone')}</option>
                        <option value="null">{t('biMetrics.form.zeroDenominatorNullif')}</option>
                      </select>
                    </Field>
                  )}
                </div>
                <Field label={t('biMetrics.form.allowedDimensions')}
                       hint={t('biMetrics.form.allowedDimensionsHint')}>
                  <MultiPick values={allowedDimensions} options={columnOptions}
                             placeholder={t('biMetrics.form.addDimension')}
                             onChange={setAllowedDimensions} />
                </Field>
                <Field label={t('biMetrics.form.timeGrainLabel')}>
                  <div className="flex flex-wrap gap-3 text-sm text-text">
                    {TIME_GRAINS.map((grain) => (
                      <label key={grain} className="flex items-center gap-1">
                        <input type="checkbox" checked={timeGrains.includes(grain)}
                               onChange={() => toggleGrain(grain)} />
                        {grain}
                      </label>
                    ))}
                  </div>
                </Field>
              </section>
            </>
          )}
        </div>

        {error && <span className="px-5 pb-1 text-xs text-danger">{error}</span>}

        <div className={`flex items-center border-t border-border px-5 py-3 ${mode === 'create' ? 'justify-between' : 'justify-end'}`}>
          {mode === 'create' && (
            <Button variant="ghost" onClick={resetAll}>{t('biMetrics.form.clearAll')}</Button>
          )}
          <div className="flex items-center gap-2">
            <Button variant="ghost" onClick={onClose}>{t('biMetrics.form.cancel')}</Button>
            <Button variant="primary" loading={saving} onClick={save}>
              {mode === 'create'
                ? t('biMetrics.form.create')
                : mode === 'revision' ? t('biMetrics.form.createRevision') : t('biMetrics.form.save')}
            </Button>
          </div>
        </div>
      </div>
    </div>
  );
}
