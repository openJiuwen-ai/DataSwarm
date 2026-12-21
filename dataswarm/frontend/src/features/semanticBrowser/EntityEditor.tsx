// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
import { useEffect, useState } from 'react';
import { Plus, Pencil, X, Database } from 'lucide-react';
import type { BusinessItem, EntityStructure, Property, WorkbenchData } from './workbenchApi';
import { browseSemantic, type FieldResponse } from './api';
import { ProfileView } from './ProfileView';
import { columnLabel, dataTypes, entityOf, switchMapping } from './workbenchModel';
import { FormDialog, type Submit } from './WorkbenchDialogs';

export function PropertyProfile({
  property,
  entity,
  workspace,
  onClose,
  onEdit,
  onMapping,
}: {
  property: Property;
  entity: EntityStructure;
  workspace: string;
  onClose: () => void;
  onEdit: () => void;
  onMapping: () => void;
}) {
  const [data, setData] = useState<FieldResponse | null>(null);
  const [error, setError] = useState('');
  const [loading, setLoading] = useState(false);
  const usable = entity.mapping_status === 'current' && !!property.column_id;
  useEffect(() => {
    setData(null);
    setError('');
    if (!usable) return;
    const controller = new AbortController();
    setLoading(true);
    void browseSemantic<FieldResponse>(
      { view: 'profile', field_id: property.column_id, source_id: entity.mapping.source_id || '' },
      controller.signal,
      workspace,
    )
      .then((result) => {
        if (entity.mapping.snapshot_id && result.context?.snapshot_id !== entity.mapping.snapshot_id) {
          throw new Error('字段画像所属快照已变化，请刷新并重新核对实体映射。');
        }
        if (!controller.signal.aborted) setData(result);
      })
      .catch((reason: Error) => {
        if (!controller.signal.aborted) setError(reason.message);
      })
      .finally(() => {
        if (!controller.signal.aborted) setLoading(false);
      });
    return () => controller.abort();
  }, [usable, entity.mapping.source_id, entity.mapping.snapshot_id, property.column_id, workspace]);
  return (
    <div className="ow-overlay ow-profile-overlay">
      <aside className="ow-profile" role="dialog" aria-modal="true" aria-label={`${property.name}属性详情`}>
        <header>
          <div>
            <small>实体 / 属性详情</small>
            <h2>{property.name}</h2>
          </div>
          <button onClick={onClose} aria-label="关闭属性详情">
            <X size={17} />
          </button>
        </header>
        <div className="ow-profile-body">
          <div className="ow-between">
            <span className="ow-badge">{dataTypes[property.data_type]}</span>
            <button onClick={onEdit}>
              <Pencil size={13} />
              编辑属性
            </button>
          </div>
          <p>{property.definition || '尚未填写属性说明'}</p>
          <section className="ow-card">
            <h3>
              <Database size={15} />
              字段绑定
            </h3>
            <code>
              {data ? `${data.field.table} / ${data.field.physical_name}` : property.column_id || '尚未绑定数据列'}
            </code>
            <button onClick={onMapping}>配置列映射</button>
          </section>
          <h3>数据画像</h3>
          {error && (
            <p className="ow-error" role="alert">
              {error}
            </p>
          )}
          {!usable ? (
            <p className="ow-muted">
              {entity.mapping_status === 'stale'
                ? '绑定来源或快照已变化，请重新核对映射。'
                : '绑定当前数据列后，可查看已有画像。'}
            </p>
          ) : loading ? (
            <p>正在读取画像…</p>
          ) : (
            <ProfileView context={data?.context} />
          )}
        </div>
      </aside>
    </div>
  );
}

export function EntityEditor({
  item,
  data,
  submit,
  dirty,
  onDirty,
  onProfile,
  request,
}: {
  item: BusinessItem;
  data: WorkbenchData;
  submit: Submit;
  dirty: boolean;
  onDirty: (dirty: boolean) => void;
  onProfile: (p: Property) => void;
  request?: { mode: 'mapping' | 'property'; property?: Property; sequence: number };
}) {
  const original = entityOf(item);
  const [draft, setDraft] = useState<EntityStructure>(() => structuredClone(original));
  const [mode, setMode] = useState<'properties' | 'mapping'>('properties');
  const [editing, setEditing] = useState<Property | null | undefined>(undefined);
  const [error, setError] = useState('');
  const [saving, setSaving] = useState(false);
  useEffect(() => {
    if (!request) return;
    if (request.mode === 'mapping') setMode('mapping');
    else if (request.property) setEditing(request.property);
  }, [request]);
  const table = data.tables.find((t) => t.id === draft.mapping.table_id);
  useEffect(() => {
    setDraft(structuredClone(entityOf(item)));
    onDirty(false);
  }, [item, onDirty]);
  const change = (next: EntityStructure) => {
    setDraft(next);
    onDirty(true);
    setError('');
  };
  const save = async () => {
    setSaving(true);
    setError('');
    try {
      await submit({ action: 'save-entity', ...draft });
      onDirty(false);
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : String(reason));
    } finally {
      setSaving(false);
    }
  };
  const fieldName = (id: string) =>
    data.tables.flatMap((t) => t.columns).find((c) => c.id === id)?.name || (id ? '字段已失效' : '未映射');
  return (
    <section>
      <div className="ow-between ow-property-toolbar">
        <div className="ow-switch">
          <button className={mode === 'properties' ? 'active' : ''} onClick={() => setMode('properties')}>
            属性定义
          </button>
          <button className={mode === 'mapping' ? 'active' : ''} onClick={() => setMode('mapping')}>
            列映射
          </button>
        </div>
        <div>
          <button onClick={() => setEditing(null)}>
            <Plus size={14} />
            新增属性
          </button>
          <button className="ow-primary" disabled={!dirty || saving} onClick={() => void save()}>
            {saving ? '正在保存…' : '保存结构'}
          </button>
        </div>
      </div>
      {item.kind === 'term' && <p className="ow-notice">在原术语身份上补充实体结构，已有定义和关系会保留。</p>}
      {original.mapping_status === 'stale' && (
        <p className="ow-notice">物理来源已变化，请重新选择当前来源表并核对字段。</p>
      )}
      {error && (
        <p className="ow-error" role="alert">
          {error}
        </p>
      )}
      {mode === 'properties' ? (
        <div className="ow-card ow-table-scroll">
          <table>
            <thead>
              <tr>
                <th>属性名称</th>
                <th>类型</th>
                <th>对应数据列</th>
                <th>操作</th>
              </tr>
            </thead>
            <tbody>
              {draft.properties.map((p) => (
                <tr key={p.id}>
                  <td>
                    <button
                      className="ow-text-button"
                      onClick={() => {
                        if (dirty) {
                          setError('请先保存结构，再查看对应字段画像。');
                          return;
                        }
                        onProfile(p);
                      }}
                    >
                      {p.name}
                    </button>
                    <small>
                      {p.role === 'identifier'
                        ? '标识'
                        : p.role === 'dimension'
                          ? '维度'
                          : p.role === 'time'
                            ? '时间'
                            : ''}
                    </small>
                  </td>
                  <td>{dataTypes[p.data_type]}</td>
                  <td>
                    <code>{fieldName(p.column_id)}</code>
                  </td>
                  <td>
                    <button onClick={() => setEditing(p)} aria-label={`编辑${p.name}`}>
                      <Pencil size={13} />
                    </button>
                    <button
                      aria-label={`移除${p.name}`}
                      onClick={() => {
                        if (window.confirm(`移除属性“${p.name}”？对应源字段不受影响。`))
                          change({ ...draft, properties: draft.properties.filter((v) => v.id !== p.id) });
                      }}
                    >
                      移除
                    </button>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
          {!draft.properties.length && <div className="ow-empty">还没有属性，可手动新增。</div>}
          <p className="ow-table-note">点击属性名称查看业务定义、字段绑定与数据画像。</p>
        </div>
      ) : (
        <>
          <div className="ow-card ow-form-grid">
            <label>
              来源表
              <select
                aria-label="实体来源表"
                value={table?.id || ''}
                onChange={(e) =>
                  change(
                    switchMapping(
                      draft,
                      data.tables.find((t) => t.id === e.target.value),
                    ),
                  )
                }
              >
                <option value="">选择已接入的数据表…</option>
                {data.tables.map((t) => (
                  <option key={t.id} value={t.id}>
                    {t.source_name} / {t.name}
                  </option>
                ))}
              </select>
            </label>
            {table && (
              <>
                <label>
                  标识列
                  <select
                    value={draft.mapping.identity_column_id}
                    onChange={(e) =>
                      change({ ...draft, mapping: { ...draft.mapping, identity_column_id: e.target.value } })
                    }
                  >
                    <option value="">选择标识列…</option>
                    {table.columns.map((c) => (
                      <option key={c.id} value={c.id}>
                        {columnLabel(c)}
                      </option>
                    ))}
                  </select>
                </label>
                <label>
                  每行数据代表
                  <input
                    value={draft.mapping.grain}
                    onChange={(e) => change({ ...draft, mapping: { ...draft.mapping, grain: e.target.value } })}
                    placeholder="说明业务粒度"
                  />
                </label>
                <label>
                  映射依据
                  <input
                    value={draft.mapping.evidence}
                    onChange={(e) => change({ ...draft, mapping: { ...draft.mapping, evidence: e.target.value } })}
                  />
                </label>
              </>
            )}
          </div>
          {table && (
            <div className="ow-card ow-table-scroll">
              <table>
                <thead>
                  <tr>
                    <th>业务属性</th>
                    <th>属性类型</th>
                    <th>对应列</th>
                    <th>数据类型</th>
                  </tr>
                </thead>
                <tbody>
                  {draft.properties.map((p) => (
                    <tr key={p.id}>
                      <td>{p.name}</td>
                      <td>{dataTypes[p.data_type]}</td>
                      <td>
                        <select
                          aria-label={`${p.name}对应列`}
                          value={p.column_id}
                          onChange={(e) =>
                            change({
                              ...draft,
                              properties: draft.properties.map((v) =>
                                v.id === p.id ? { ...v, column_id: e.target.value } : v,
                              ),
                            })
                          }
                        >
                          <option value="">未映射</option>
                          {table.columns.map((c) => (
                            <option key={c.id} value={c.id}>
                              {columnLabel(c)}
                            </option>
                          ))}
                        </select>
                      </td>
                      <td>{table.columns.find((c) => c.id === p.column_id)?.data_type || '—'}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
              <p className="ow-table-note">
                {table.snapshot_id} · 来源代际 {table.binding_generation}。类型检查不证明标识唯一或业务粒度正确。
              </p>
            </div>
          )}
        </>
      )}
      {editing !== undefined && (
        <PropertyDialog
          property={editing}
          submit={async (p) => {
            change({
              ...draft,
              properties: editing ? draft.properties.map((v) => (v.id === p.id ? p : v)) : [...draft.properties, p],
            });
            setEditing(undefined);
          }}
          onClose={() => setEditing(undefined)}
        />
      )}
    </section>
  );
}
function PropertyDialog({
  property,
  submit,
  onClose,
}: {
  property: Property | null;
  submit: (p: Property) => Promise<void>;
  onClose: () => void;
}) {
  const [value, setValue] = useState<Property>(
    property || {
      id: `prop_${crypto.randomUUID().replaceAll('-', '').slice(0, 16)}`,
      name: '',
      definition: '',
      data_type: 'string',
      role: '',
      column_id: '',
    },
  );
  return (
    <FormDialog title={property ? '编辑属性' : '新增属性'} onClose={onClose} onSubmit={() => submit(value)}>
      <label>
        属性名称
        <input
          autoFocus
          required
          maxLength={200}
          value={value.name}
          onChange={(e) => setValue({ ...value, name: e.target.value })}
        />
      </label>
      <label>
        类型
        <select
          value={value.data_type}
          onChange={(e) => setValue({ ...value, data_type: e.target.value as Property['data_type'] })}
        >
          {Object.entries(dataTypes).map(([key, label]) => (
            <option key={key} value={key}>
              {label}
            </option>
          ))}
        </select>
      </label>
      <label>
        角色
        <select value={value.role} onChange={(e) => setValue({ ...value, role: e.target.value })}>
          <option value="">普通属性</option>
          <option value="identifier">业务标识</option>
          <option value="time">业务时间</option>
          <option value="dimension">分析维度</option>
        </select>
      </label>
      <label>
        业务说明
        <textarea value={value.definition} onChange={(e) => setValue({ ...value, definition: e.target.value })} />
      </label>
    </FormDialog>
  );
}
