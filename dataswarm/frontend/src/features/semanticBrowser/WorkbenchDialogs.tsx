// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
import { useState, type ReactNode } from 'react';
import { X } from 'lucide-react';
import type { BusinessEdge, BusinessItem, BusinessView, WorkbenchData } from './workbenchApi';
import { columnLabel, knowledgeKinds, parseRuleValue } from './workbenchModel';

export type Submit = (body: Record<string, unknown>) => Promise<void>;
export function FormDialog({
  title,
  onClose,
  children,
  onSubmit,
  submitLabel = '保存',
}: {
  title: string;
  onClose: () => void;
  children: ReactNode;
  onSubmit: () => Promise<void>;
  submitLabel?: string;
}) {
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  return (
    <div
      className="ow-overlay"
      onKeyDown={(event) => {
        if (event.key === 'Escape' && !busy) onClose();
      }}
    >
      <form
        role="dialog"
        aria-modal="true"
        aria-label={title}
        className="ow-dialog"
        onSubmit={(event) => {
          event.preventDefault();
          if (busy) return;
          setBusy(true);
          setError('');
          void Promise.resolve()
            .then(onSubmit)
            .catch((reason: Error) => setError(reason.message))
            .finally(() => setBusy(false));
        }}
      >
        <header>
          <h2>{title}</h2>
          <button type="button" onClick={onClose} disabled={busy} aria-label="关闭弹窗">
            <X size={17} />
          </button>
        </header>
        <div className="ow-dialog-body">
          {children}
          {error && (
            <p role="alert" className="ow-error">
              {error}
            </p>
          )}
        </div>
        <footer>
          <button type="button" onClick={onClose} disabled={busy}>
            取消
          </button>
          <button className="ow-primary" disabled={busy}>
            {busy ? '正在保存…' : submitLabel}
          </button>
        </footer>
      </form>
    </div>
  );
}
export function ViewDialog({
  data,
  view,
  initialMembers = [],
  positions,
  submit,
  onClose,
}: {
  data: WorkbenchData;
  view?: BusinessView;
  initialMembers?: string[];
  positions: BusinessView['positions'];
  submit: Submit;
  onClose: () => void;
}) {
  const [name, setName] = useState(view?.name || '');
  const [members, setMembers] = useState(view?.members || initialMembers);
  const [search, setSearch] = useState('');
  return (
    <FormDialog
      title={view ? '调整领域视图' : '新建领域视图'}
      onClose={onClose}
      submitLabel={view ? '保存视图' : '创建视图'}
      onSubmit={() =>
        submit({
          action: 'save-view',
          id: view?.id || '',
          revision: view?.revision || 0,
          name,
          members,
          positions: Object.fromEntries(Object.entries(positions).filter(([id]) => members.includes(id))),
        })
      }
    >
      <p className="ow-muted">选择要一起查看的已有知识，已有关系会自动展示。</p>
      <label>
        视图名称
        <input autoFocus required maxLength={200} value={name} onChange={(e) => setName(e.target.value)} />
      </label>
      <label>
        搜索已有知识
        <input value={search} onChange={(e) => setSearch(e.target.value)} placeholder="搜索名称…" />
      </label>
      <div className="ow-between">
        <span>
          已选择 {members.length} / {data.items.length} 项
        </span>
        <div>
          <button type="button" onClick={() => setMembers(data.items.map((item) => item.id))}>
            全选
          </button>
          <button type="button" onClick={() => setMembers([])}>
            清空
          </button>
        </div>
      </div>
      <div className="ow-member-list">
        {data.items
          .filter((item) => item.label.includes(search))
          .map((item) => (
            <label key={item.id}>
              <input
                type="checkbox"
                checked={members.includes(item.id)}
                onChange={(e) =>
                  setMembers((current) =>
                    e.target.checked ? [...current, item.id] : current.filter((id) => id !== item.id),
                  )
                }
              />
              <span>
                <strong>{item.label}</strong>
                <small>{knowledgeKinds[item.kind]}</small>
              </span>
            </label>
          ))}
      </div>
      <p className="ow-muted">视图保存知识选择与布局，共享同一份定义。</p>
    </FormDialog>
  );
}
export function KnowledgeDialog({
  item,
  data,
  submit,
  onClose,
}: {
  item?: BusinessItem;
  data: WorkbenchData;
  submit: Submit;
  onClose: () => void;
}) {
  const [kind, setKind] = useState(item?.kind || 'entity');
  const [name, setName] = useState(item?.label || '');
  const [definition, setDefinition] = useState(item?.description || '');
  const [aliases, setAliases] = useState((item?.details.synonyms || []).join('，'));
  const existingPayload = (item?.details.payload || {}) as {
    mode?: string;
    field?: string;
    operator?: string;
    value?: unknown;
    field_refs?: string[];
    entries?: { code: string | number | boolean; label: string; evidence_ref: string }[];
    evidence_ref?: string;
  };
  const existingScope = item?.details.scope || {};
  const [evidence, setEvidence] = useState(
    String(item?.details.source?.note || item?.details.source?.evidence_quote || ''),
  );
  const [targets, setTargets] = useState<string[]>([
    ...((existingScope.term_ids || []) as string[]).map((id) => 'term:' + id),
    ...((existingScope.metric_keys || []) as string[]).map((id) => 'metric:' + id),
  ]);
  const [workspaceWide, setWorkspaceWide] = useState(existingScope.workspace_wide === true);
  const resolveField = (ref: string) => {
    const matches = data.tables.flatMap((t) =>
      t.columns.filter((c) => [c.id, `${t.name}.${c.name}`, `${t.name.split('.').at(-1)}.${c.name}`].includes(ref)),
    );
    return matches.length === 1 ? matches[0].id : ref;
  };
  const [fieldIds, setFieldIds] = useState<string[]>(
    (existingPayload.field_refs || (existingPayload.field ? [existingPayload.field] : [])).map(resolveField),
  );
  const [entryRows, setEntryRows] = useState<{ code: string; label: string; evidence_ref: string }[]>(
    existingPayload.entries?.map((e) => ({ ...e, code: String(e.code) })) || [
      { code: '', label: '', evidence_ref: 'manual_review' },
    ],
  );
  const [ruleMode, setRuleMode] = useState(existingPayload.mode || 'advisory');
  const [operator, setOperator] = useState(existingPayload.operator || '=');
  const [ruleValue, setRuleValue] = useState(
    existingPayload.value === undefined ? '' : JSON.stringify(existingPayload.value),
  );
  if (!item && kind === 'metric')
    return (
      <FormDialog
        title="新建知识"
        onClose={onClose}
        submitLabel="前往指标编辑"
        onSubmit={async () => {
          onClose();
          window.dispatchEvent(new CustomEvent('jiuwen:nav', { detail: 'metrics-v2' }));
        }}
      >
        <label>
          知识类型
          <select value={kind} onChange={(e) => setKind(e.target.value)}>
            {Object.entries(knowledgeKinds).map(([key, label]) => (
              <option key={key} value={key}>
                {label}
              </option>
            ))}
          </select>
        </label>
        <p>指标复用现有指标编辑器，统一配置公式、时间口径、维度和数据绑定。</p>
      </FormDialog>
    );
  return (
    <FormDialog
      title={item ? '编辑知识定义' : '新建知识'}
      onClose={onClose}
      submitLabel={item ? '保存定义' : '创建知识'}
      onSubmit={() => {
        const synonyms = aliases
          .split(/[,，]/)
          .map((v) => v.trim())
          .filter(Boolean);
        const scope: Record<string, unknown> = { ...existingScope };
        if (['rule', 'mapping'].includes(kind)) {
          scope.term_ids = targets.filter((id) => id.startsWith('term:')).map((id) => id.slice(5));
          scope.metric_keys = targets.filter((id) => id.startsWith('metric:')).map((id) => id.slice(7));
          scope.workspace_wide = workspaceWide;
          scope.column_ids = fieldIds;
          scope.source_ids = fieldIds.length
            ? [
                ...new Set(
                  data.tables.filter((t) => t.columns.some((c) => fieldIds.includes(c.id))).map((t) => t.source_id),
                ),
              ]
            : existingScope.source_ids || [];
          if (fieldIds.length) delete scope.physical_associations;
          // A changed field binding must be re-pinned by the existing publish boundary.
          delete scope.snapshot_ids;
        }
        const anchor =
          item?.details.source?.origin === 'manual' || !item
            ? 'manual_review'
            : String(existingPayload.evidence_ref || item.details.source?.evidence_id || '');
        let payload: Record<string, unknown> = {};
        if (kind === 'mapping') {
          if (!fieldIds.length) throw new Error('请选择对应字段');
          const codes = new Set<string>();
          payload = {
            field_refs: fieldIds,
            entries: entryRows.map((entry, index) => {
              if (!entry.code.trim() || !entry.label.trim()) throw new Error(`请补全第 ${index + 1} 条映射`);
              if (codes.has(entry.code.trim())) throw new Error('同一代码不能重复定义');
              codes.add(entry.code.trim());
              const old = existingPayload.entries?.find((e) => String(e.code) === entry.code.trim());
              return {
                code: old?.code ?? entry.code.trim(),
                label: entry.label.trim(),
                evidence_ref: entry.evidence_ref || anchor,
              };
            }),
          };
        } else if (kind === 'rule') {
          payload = { mode: ruleMode, evidence_ref: anchor };
          if (ruleMode === 'fixed_filter') {
            if (!fieldIds[0]) throw new Error('请选择规则字段');
            let value: unknown;
            value = parseRuleValue(ruleValue, operator);
            if (value === '' || (Array.isArray(value) && !value.length)) throw new Error('请填写规则值');
            payload = { ...payload, field: fieldIds[0], operator, value };
          }
        }
        if (item)
          return submit({
            action: 'save-definition',
            id: item.id,
            name,
            definition,
            synonyms,
            fingerprint: item.details.fingerprint,
            revision: item.details.revision,
            evidence,
            ...(['rule', 'mapping'].includes(kind) ? { scope, payload } : {}),
          });
        return submit({ action: 'create-knowledge', kind, name, definition, synonyms, evidence, scope, payload });
      }}
    >
      {!item && (
        <label>
          知识类型
          <select value={kind} onChange={(e) => setKind(e.target.value)}>
            {Object.entries(knowledgeKinds).map(([key, label]) => (
              <option key={key} value={key}>
                {label}
              </option>
            ))}
          </select>
        </label>
      )}
      {kind === 'entity' && (
        <p className="ow-muted">
          定义订单、客户等业务事物，创建后可添加属性、关系与表列映射。已有术语可在原条目上补充实体结构。
        </p>
      )}
      <label>
        名称
        <input autoFocus required maxLength={200} value={name} onChange={(e) => setName(e.target.value)} />
      </label>
      <label>
        业务定义
        <textarea required value={definition} maxLength={4000} onChange={(e) => setDefinition(e.target.value)} />
      </label>
      {['entity', 'term'].includes(kind) && (
        <label>
          别名
          <input value={aliases} onChange={(e) => setAliases(e.target.value)} placeholder="多个别名用逗号分隔" />
        </label>
      )}
      {['rule', 'mapping', 'example'].includes(kind) && (
        <>
          <label>
            来源依据
            <input required={!item} value={evidence} onChange={(e) => setEvidence(e.target.value)} />
          </label>
          {kind === 'rule' && (
            <>
              <fieldset className="ow-fieldset">
                <legend>适用知识</legend>
                <div className="ow-scope-list">
                  {data.items
                    .filter((n) => ['entity', 'term', 'metric'].includes(n.kind))
                    .map((n) => (
                      <label className="ow-check" key={n.id}>
                        <input
                          type="checkbox"
                          checked={targets.includes(n.id)}
                          onChange={(e) =>
                            setTargets((current) =>
                              e.target.checked ? [...current, n.id] : current.filter((id) => id !== n.id),
                            )
                          }
                        />
                        {n.label} · {knowledgeKinds[n.kind]}
                      </label>
                    ))}
                </div>
              </fieldset>
              <label className="ow-check">
                <input type="checkbox" checked={workspaceWide} onChange={(e) => setWorkspaceWide(e.target.checked)} />
                适用于整个工作空间
              </label>
              <label>
                规则使用方式
                <select aria-label="规则使用方式" value={ruleMode} onChange={(e) => setRuleMode(e.target.value)}>
                  <option value="advisory">业务说明</option>
                  <option value="fixed_filter">结构化过滤条件</option>
                </select>
              </label>
            </>
          )}
          {(kind === 'mapping' || (kind === 'rule' && ruleMode === 'fixed_filter')) && (
            <label>
              对应字段
              <select
                aria-label="知识对应字段"
                multiple={kind === 'mapping'}
                required
                value={kind === 'mapping' ? fieldIds : fieldIds[0] || ''}
                onChange={(e) => setFieldIds([...e.target.selectedOptions].map((o) => o.value).filter(Boolean))}
              >
                <option value="">选择当前字段…</option>
                {data.tables.map((t) => (
                  <optgroup key={t.id} label={`${t.source_name} / ${t.name}`}>
                    {t.columns.map((c) => (
                      <option key={c.id} value={c.id}>
                        {columnLabel(c)}
                      </option>
                    ))}
                  </optgroup>
                ))}
              </select>
            </label>
          )}
          {kind === 'rule' && ruleMode === 'fixed_filter' && (
            <div className="ow-form-grid">
              <label>
                比较方式
                <select value={operator} onChange={(e) => setOperator(e.target.value)}>
                  {['=', '!=', 'IN', 'NOT IN', '>', '>=', '<', '<='].map((op) => (
                    <option key={op}>{op}</option>
                  ))}
                </select>
              </label>
              <label>
                规则值
                <input
                  aria-label="规则值"
                  required
                  value={ruleValue}
                  onChange={(e) => setRuleValue(e.target.value)}
                  placeholder={
                    operator === 'IN' || operator === 'NOT IN' ? '多个值用逗号分隔，例如：A, B' : '例如：SUCCESS 或 10'
                  }
                />
              </label>
            </div>
          )}
          {kind === 'mapping' && (
            <section>
              <div className="ow-between">
                <h3>值映射条目</h3>
                <button
                  type="button"
                  onClick={() =>
                    setEntryRows((rows) => [
                      ...rows,
                      {
                        code: '',
                        label: '',
                        evidence_ref: existingPayload.entries?.[0]?.evidence_ref || 'manual_review',
                      },
                    ])
                  }
                >
                  添加条目
                </button>
              </div>
              {entryRows.map((entry, index) => (
                <div className="ow-entry-row" key={index}>
                  <input
                    aria-label={`代码 ${index + 1}`}
                    required
                    value={entry.code}
                    onChange={(e) =>
                      setEntryRows((rows) => rows.map((v, i) => (i === index ? { ...v, code: e.target.value } : v)))
                    }
                    placeholder="代码"
                  />
                  <input
                    aria-label={`含义 ${index + 1}`}
                    required
                    value={entry.label}
                    onChange={(e) =>
                      setEntryRows((rows) => rows.map((v, i) => (i === index ? { ...v, label: e.target.value } : v)))
                    }
                    placeholder="业务含义"
                  />
                  <button
                    type="button"
                    disabled={entryRows.length === 1}
                    onClick={() => setEntryRows((rows) => rows.filter((_, i) => i !== index))}
                  >
                    移除
                  </button>
                </div>
              ))}
            </section>
          )}
          <p className="ow-muted">保存适用范围和结构化内容；启用时使用已有发布校验。</p>
        </>
      )}
    </FormDialog>
  );
}
export function RelationDialog({
  data,
  initial,
  initialTarget = '',
  submit,
  onClose,
  edge,
}: {
  data: WorkbenchData;
  initial: string;
  initialTarget?: string;
  submit: Submit;
  onClose: () => void;
  edge?: BusinessEdge;
}) {
  const [source, setSource] = useState(edge?.source || initial || data.items[0]?.id || '');
  const [target, setTarget] = useState(edge?.target || initialTarget);
  const [label, setLabel] = useState(edge?.label || '');
  const [evidence, setEvidence] = useState(edge?.evidence || edge?.basis || '');
  const [cardinality, setCardinality] = useState(edge?.cardinality || '');
  const types = data.relation_types || {
    business: { label: '实体业务关系', sources: ['entity'], targets: ['entity'] },
    related: { label: '业务相关', sources: [], targets: [] },
  };
  const a = data.items.find((n) => n.id === source),
    b = data.items.find((n) => n.id === target);
  const accepts = (type: string, startId = source, targetId = target) => {
    const rule = types[type];
    const start = data.items.find((n) => n.id === startId);
    const end = data.items.find((n) => n.id === targetId);
    return (
      !!rule &&
      (!rule.sources.length || rule.sources.includes(start?.kind || '')) &&
      (!rule.targets.length || rule.targets.includes(end?.kind || ''))
    );
  };
  // After either end changes: a type that no longer fits falls back to a fitting one, and
  // the generic type gives way when exactly one specific type fits the new ends.
  const typeFor = (startId: string, targetId: string, current: string) => {
    const fits = accepts(current, startId, targetId);
    if (!fits || current === 'related') {
      const specific = Object.keys(types).filter((key) => key !== 'related' && accepts(key, startId, targetId));
      if (!fits || specific.length === 1) return specific[0] ?? 'related';
    }
    return current;
  };
  const [relationType, setRelationType] = useState(
    edge?.relation_type || (accepts('business') ? 'business' : 'related'),
  );
  const [physical, setPhysical] = useState(!!edge?.implementation?.pairs?.length);
  const [pairs, setPairs] = useState(edge?.implementation?.pairs || [{ left: '', right: '' }]);
  const [physicalEvidence, setPhysicalEvidence] = useState(edge?.implementation?.evidence || '');
  const leftTable = data.tables.find((t) => t.id === a?.details.entity?.mapping.table_id),
    rightTable = data.tables.find((t) => t.id === b?.details.entity?.mapping.table_id);
  const mappingReady = (item?: BusinessItem) => item?.details.entity?.mapping_status === 'current';
  const pairingReady = mappingReady(a) && mappingReady(b);
  return (
    <FormDialog
      title={edge ? '编辑业务关系' : '选择知识，建立关系'}
      onClose={onClose}
      onSubmit={() =>
        submit({
          action: 'save-relation',
          id: edge?.id || '',
          revision: edge?.revision || 0,
          source,
          target,
          label,
          evidence,
          cardinality,
          relation_type: relationType,
          implementation:
            physical && pairingReady && relationType === 'business' ? { pairs, evidence: physicalEvidence } : {},
        })
      }
    >
      <div className="ow-form-grid">
        <label>
          起点知识
          <select
            aria-label="关系起点"
            required
            value={source}
            onChange={(e) => {
              const next = e.target.value;
              setRelationType((current) => typeFor(next, target, current));
              setSource(next);
              setPhysical(false);
              setPairs([{ left: '', right: '' }]);
            }}
          >
            {data.items.map((n) => (
              <option key={n.id} value={n.id}>
                {n.label} · {knowledgeKinds[n.kind]}
              </option>
            ))}
          </select>
        </label>
        <label>
          终点知识
          <select
            aria-label="关系终点"
            required
            value={target}
            onChange={(e) => {
              const next = e.target.value;
              setRelationType((current) => typeFor(source, next, current));
              setTarget(next);
              setPhysical(false);
              setPairs([{ left: '', right: '' }]);
            }}
          >
            <option value="">选择已有知识…</option>
            {data.items
              .filter((n) => n.id !== source)
              .map((n) => (
                <option key={n.id} value={n.id}>
                  {n.label} · {knowledgeKinds[n.kind]}
                </option>
              ))}
          </select>
        </label>
      </div>
      <label>
        关系类型
        <select
          aria-label="关系类型"
          required
          value={relationType}
          onChange={(e) => {
            setRelationType(e.target.value);
            if (e.target.value !== 'business') setPhysical(false);
          }}
        >
          {Object.entries(types).map(([key, value]) => (
            <option key={key} value={key} disabled={!accepts(key)}>
              {value.label}
            </option>
          ))}
        </select>
      </label>
      {!accepts(relationType) && <p className="ow-notice">当前两端不适用此类型，请选择匹配的关系类型。</p>}
      {accepts(relationType) && types[relationType]?.consumption && (
        <p className="ow-muted">{types[relationType].consumption}</p>
      )}
      <label>
        关系名称
        <input
          aria-label="关系名称"
          required
          maxLength={120}
          value={label}
          onChange={(e) => setLabel(e.target.value)}
          placeholder="例如：订单归属客户"
        />
      </label>
      <label>
        业务基数
        <select value={cardinality} onChange={(e) => setCardinality(e.target.value)}>
          <option value="">未指定</option>
          {['1:1', '1:N', 'N:1', 'N:N'].map((v) => (
            <option key={v}>{v}</option>
          ))}
        </select>
      </label>
      <label>
        关系依据
        <textarea aria-label="关系依据" required value={evidence} onChange={(e) => setEvidence(e.target.value)} />
      </label>
      {relationType === 'business' && (
        <section className="ow-card">
          <h3>数据实现 / 关联设置</h3>
          <label className="ow-check">
            <input
              type="checkbox"
              checked={physical && pairingReady}
              disabled={!pairingReady}
              onChange={(e) => setPhysical(e.target.checked)}
            />
            配置字段关联
          </label>
          {!pairingReady && <p className="ow-muted">起点和终点都绑定当前来源表后，才能配置字段关联。</p>}
          {physical && pairingReady && (
            <>
              <p className="ow-muted">
                {leftTable?.name || '起点尚未绑定'} → {rightTable?.name || '终点尚未绑定'}
              </p>
              {pairs.map((pair, index) => (
                <div className="ow-entry-row" key={index}>
                  <select
                    aria-label={`起点关联字段 ${index + 1}`}
                    required
                    value={pair.left}
                    onChange={(e) =>
                      setPairs((rows) => rows.map((v, i) => (i === index ? { ...v, left: e.target.value } : v)))
                    }
                  >
                    <option value="">起点字段…</option>
                    {leftTable?.columns.map((c) => (
                      <option key={c.id} value={c.id}>
                        {columnLabel(c)}
                      </option>
                    ))}
                  </select>
                  <select
                    aria-label={`终点关联字段 ${index + 1}`}
                    required
                    value={pair.right}
                    onChange={(e) =>
                      setPairs((rows) => rows.map((v, i) => (i === index ? { ...v, right: e.target.value } : v)))
                    }
                  >
                    <option value="">终点字段…</option>
                    {rightTable?.columns.map((c) => (
                      <option key={c.id} value={c.id}>
                        {columnLabel(c)}
                      </option>
                    ))}
                  </select>
                  <button
                    type="button"
                    disabled={pairs.length === 1}
                    onClick={() => setPairs((rows) => rows.filter((_, i) => i !== index))}
                  >
                    移除
                  </button>
                </div>
              ))}
              <button
                type="button"
                disabled={pairs.length >= 8}
                onClick={() => setPairs((rows) => [...rows, { left: '', right: '' }])}
              >
                添加字段组
              </button>
              <label>
                字段关联依据
                <input required value={physicalEvidence} onChange={(e) => setPhysicalEvidence(e.target.value)} />
              </label>
            </>
          )}
          <p className="ow-muted">
            字段配置检查不证明标识唯一或关联粒度正确；跨源关系保留语义说明，不自动执行联邦查询。
          </p>
        </section>
      )}
      <p className="ow-muted">拖拽连线和表单创建使用同一份关系定义。保存后出现在全局图、领域视图与关系列表。</p>
    </FormDialog>
  );
}
