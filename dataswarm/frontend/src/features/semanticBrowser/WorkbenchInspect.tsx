// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
import { useEffect, useState } from 'react';
import { Table2, X } from 'lucide-react';
import { workbenchRequest, type BusinessEdge, type BusinessItem, type WorkbenchData } from './workbenchApi';
import {
  columnLabel,
  describeMetric,
  entityOf,
  knowledgeKinds,
  statusName,
  type PhysicalLayer,
} from './workbenchModel';
import { WorkbenchKindIcon } from './WorkbenchKindIcon';

interface HistoryData {
  items: {
    id: string;
    asset_id?: string;
    title?: string;
    action: string;
    at: string;
    summary: string;
    revision?: number;
  }[];
  limit: number;
}
interface PreviewData {
  columns: string[];
  rows: unknown[][];
  source_id: string;
  snapshot_id: string;
  limit: number;
  data_scope?: Record<string, unknown>;
}
interface UsageData {
  question: string;
  route: string;
  route_reasons?: string[];
  shortcut?: { term_name?: string; metric_key?: string } | null;
  warnings: string[];
  terms: { name: string; definition: string }[];
  metrics: { display_name: string; metric_key: string }[];
  knowledge?: { title?: string; content?: string }[];
  rules: { title?: string; content?: string }[];
  entities: { name: string; mapping_status: string; properties: { name: string; column_id: string }[] }[];
  relations: BusinessEdge[];
  tables: { table: string; source_id: string; columns: { name: string; node_id?: string }[] }[];
  executed_sql: boolean;
  answer_generated: boolean;
}
const eventNames: Record<string, string> = {
  relation_remove: '移除手动关系',
  view_remove: '移除领域视图',
  entity_save: '更新实体结构',
  entity_create: '新建实体',
  term_create: '新建术语',
  definition_save: '更新定义',
  relation_save: '更新业务关系',
  view_save: '保存视图',
  create: '创建知识',
  update: '修改知识',
  publish: '启用知识',
  clone_candidate: '创建修订',
  superseded: '被新版本替换',
  projection: '同步知识关系图',
};

function shownTime(value: string): string {
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? value : date.toLocaleString('zh-CN', { hour12: false });
}

/** 规则、值映射的概况：名称与几项内容，不展示内部编号。 */
export function KnowledgeFacts({ facts }: { facts: { name: string; values: string[] }[] }) {
  return (
    <dl className="ow-facts">
      {facts.map((fact) => (
        <div key={fact.name}>
          <dt>{fact.name}</dt>
          <dd>
            {fact.values.length ? (
              fact.values.map((value, index) => <p key={index}>{value}</p>)
            ) : (
              <span className="ow-muted">未配置</span>
            )}
          </dd>
        </div>
      ))}
    </dl>
  );
}

/** 指标定义：类型、单位、时间口径和维度按名称列出，计算表达式整段等宽显示。 */
export function MetricDefinition({
  item,
  data,
  onOpen,
}: {
  item: BusinessItem;
  data: WorkbenchData;
  onOpen: (id: string) => void;
}) {
  const metric = describeMetric(item, data);
  return (
    <>
      <KnowledgeFacts facts={metric.facts} />
      {metric.expression.sql && (
        <div className="ow-expression">
          <h4>计算表达式{metric.expression.dialect ? ` · ${metric.expression.dialect}` : ''}</h4>
          <pre>{metric.expression.sql}</pre>
        </div>
      )}
      {metric.dependencies.length > 0 && (
        <div className="ow-dependencies">
          <h4>依赖指标</h4>
          {metric.dependencies.map((dependency) => (
            <button key={dependency.id} onClick={() => onOpen(dependency.id)}>
              {dependency.label}
            </button>
          ))}
        </div>
      )}
      <details>
        <summary>查看原始定义</summary>
        <pre>{JSON.stringify(item.details.definition || {}, null, 2)}</pre>
      </details>
    </>
  );
}

export function ChangeHistory({
  workspace,
  identity = '',
  names = {},
  embedded = false,
}: {
  workspace: string;
  identity?: string;
  names?: Record<string, string>;
  embedded?: boolean;
}) {
  const [data, setData] = useState<HistoryData>();
  const [error, setError] = useState('');
  useEffect(() => {
    const controller = new AbortController();
    setData(undefined);
    setError('');
    void workbenchRequest<HistoryData>(workspace, { action: 'history', id: identity }, controller.signal)
      .then((value) => {
        if (!controller.signal.aborted) setData(value);
      })
      .catch((e: Error) => {
        if (!controller.signal.aborted) setError(e.message);
      });
    return () => controller.abort();
  }, [workspace, identity]);
  return (
    <section className={embedded ? 'ow-history-embedded' : 'ow-card'}>
      {!embedded && <h3>修改记录</h3>}
      {error && (
        <p role="alert" className="ow-error">
          {error}
        </p>
      )}
      {data?.items.map((e) => {
        const subject = e.title || (e.asset_id ? names[e.asset_id] : undefined);
        return (
          <article key={e.id} className="ow-history-row">
            <strong>
              {eventNames[e.action] || e.action}
              {subject ? ` · ${subject}` : ''}
              {e.revision ? ` · 修订 ${e.revision}` : ''}
            </strong>
            <p>{e.summary}</p>
            <small>{shownTime(e.at)}</small>
          </article>
        );
      })}
      {data && !data.items.length && <p className="ow-muted">还没有记录的修改。</p>}
      {!data && !error && <p>正在读取…</p>}
      <p className="ow-muted">最近 {data?.limit || 100} 条已记录操作。</p>
    </section>
  );
}
export function DataPreview({ workspace, identity }: { workspace: string; identity: string }) {
  const [data, setData] = useState<PreviewData>();
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  return (
    <section className="ow-card ow-preview">
      <div className="ow-between">
        <h3>来源数据预览</h3>
        <button
          disabled={busy}
          onClick={() => {
            setBusy(true);
            setError('');
            void workbenchRequest<PreviewData>(workspace, { action: 'preview', id: identity })
              .then(setData)
              .catch((e: Error) => {
                setData(undefined);
                setError(e.message);
              })
              .finally(() => setBusy(false));
          }}
        >
          {busy ? '正在读取…' : data ? '重新读取' : '读取前 10 行'}
        </button>
      </div>
      <p className="ow-muted">按当前已保存映射读取非敏感字段，点击后执行一次只读查询。</p>
      {error && (
        <p className="ow-error" role="alert">
          {error}
        </p>
      )}
      {data && (
        <>
          <div className="ow-table-scroll">
            <table>
              <thead>
                <tr>
                  {data.columns.map((c) => (
                    <th key={c}>{c}</th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {data.rows.map((row, index) => (
                  <tr key={index}>
                    {row.map((v, i) => (
                      <td key={i}>{v === null ? 'NULL' : typeof v === 'object' ? JSON.stringify(v) : String(v)}</td>
                    ))}
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          <p className="ow-muted">
            {data.rows.length} 行预览 · {data.snapshot_id}。不代表全量数据分布。
          </p>
          {data.data_scope && (
            <details>
              <summary>读取范围</summary>
              <pre>{JSON.stringify(data.data_scope, null, 2)}</pre>
            </details>
          )}
        </>
      )}
    </section>
  );
}
const routeNotes: Record<string, string> = {
  full_context: '工作空间的知识规模较小，全部已发布知识直接提供给分析，不按问题筛选。',
  term_shortcut: '问题明确提到了一个知识，且它只对应一个已发布指标，分析直接采用这个指标的口径。',
  full_recall: '按问题筛选相关的知识、指标和数据字段。',
};
export function UsageInspector({
  workspace,
  initial,
  onClose,
}: {
  workspace: string;
  initial: string;
  onClose: () => void;
}) {
  const [question, setQuestion] = useState(initial);
  const [data, setData] = useState<UsageData>();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const columnNames = Object.fromEntries(
    (data?.tables || []).flatMap((table) => table.columns.map((column) => [column.node_id, column.name])),
  );
  return (
    <div className="ow-overlay">
      <section className="ow-dialog" role="dialog" aria-modal="true" aria-label="检验知识使用">
        <header>
          <h2>检验知识使用</h2>
          <button onClick={onClose} disabled={busy} aria-label="关闭使用检验">
            <X size={17} />
          </button>
        </header>
        <div className="ow-dialog-body">
          <p className="ow-muted">
            使用当前工作空间的真实召回通路，查看命中知识与实体映射。此处不执行取数 SQL，也不生成分析答案。
          </p>
          <label className="ow-block-label">
            验证问题
            <input aria-label="验证问题" value={question} onChange={(e) => setQuestion(e.target.value)} />
          </label>
          <button
            disabled={busy || !question.trim()}
            className="ow-primary"
            onClick={() => {
              setBusy(true);
              setError('');
              void workbenchRequest<UsageData>(workspace, { action: 'inspect-usage', question })
                .then(setData)
                .catch((e: Error) => setError(e.message))
                .finally(() => setBusy(false));
            }}
          >
            {busy ? '正在召回…' : '检验当前知识'}
          </button>
          {error && (
            <p role="alert" className="ow-error">
              {error}
            </p>
          )}
          {data && (
            <div className="ow-usage-results">
              <p>{routeNotes[data.route] || `实际召回路径：${data.route}`}</p>
              {data.shortcut?.metric_key && (
                <p className="ow-notice">
                  直接采用的指标：
                  {data.metrics.find((m) => m.metric_key === data.shortcut?.metric_key)?.display_name ||
                    data.shortcut.metric_key}
                  {data.shortcut.term_name ? `（对应「${data.shortcut.term_name}」）` : ''}
                </p>
              )}
              <h3>概念与实体</h3>
              {data.terms.map((t, i) => (
                <p key={i}>
                  <strong>{t.name}</strong> · {t.definition}
                </p>
              ))}
              {data.entities.map((entity, i) => (
                <div className="ow-card" key={i}>
                  <h3>{entity.name}</h3>
                  <p>{entity.mapping_status === 'current' ? '映射当前有效' : '暂无有效物理映射'}</p>
                  {entity.properties.map((p, j) => (
                    <p key={j}>
                      {p.name} → <code>{columnNames[p.column_id] || p.column_id || '未映射或已失效'}</code>
                    </p>
                  ))}
                </div>
              ))}
              <h3>指标与规则</h3>
              {data.metrics.map((m, i) => (
                <p key={i}>{m.display_name || m.metric_key}</p>
              ))}
              {data.rules.map((r, i) => (
                <p key={i}>{r.title || r.content}</p>
              ))}
              {data.knowledge?.length ? (
                <>
                  <h3>其他召回知识</h3>
                  {data.knowledge.map((entry, index) => (
                    <p key={index}>{entry.title || entry.content}</p>
                  ))}
                </>
              ) : null}
              <h3>召回表列</h3>
              {data.tables.map((t, i) => (
                <p key={i}>
                  <strong>{t.table}</strong> · {t.source_id}
                  <br />
                  <small>{t.columns.map((c) => c.name).join('、')}</small>
                </p>
              ))}
              {data.relations.length > 0 && (
                <>
                  <h3>相关业务关系</h3>
                  {data.relations.map((r) => (
                    <p key={r.id}>{r.label} · 仅语义资料</p>
                  ))}
                </>
              )}
              {!data.terms.length && !data.tables.length && !data.metrics.length && <p>没有召回匹配材料。</p>}
              {data.warnings.map((v, i) => (
                <p className="ow-muted" key={i}>
                  {v}
                </p>
              ))}
              <p className="ow-notice">召回材料用于分析准备；实际答案仍需后续规划、编译和执行验证。</p>
            </div>
          )}
        </div>
      </section>
    </div>
  );
}
export function RelationDirectory({
  data,
  query,
  onQuery,
  onDetail,
  onGraph,
  onCreate,
}: {
  data: WorkbenchData;
  query: string;
  onQuery: (q: string) => void;
  onDetail: (edge: BusinessEdge) => void;
  onGraph: (edge: BusinessEdge) => void;
  onCreate: () => void;
}) {
  const [kind, setKind] = useState('');
  const [origin, setOrigin] = useState('');
  const name = (id: string) => data.items.find((n) => n.id === id)?.label || id;
  const rows = data.edges.filter(
    (e) =>
      (!kind || e.relation_type === kind) &&
      (!origin || (origin === 'manual') === !!e.editable) &&
      `${name(e.source)} ${e.label} ${name(e.target)} ${e.basis}`.toLowerCase().includes(query.toLowerCase()),
  );
  return (
    <section className="ow-relations-directory">
      <div className="ow-between">
        <div>
          <small>知识目录</small>
          <h2>关系</h2>
          <p className="ow-muted">集中查看已有关系，与图和实体详情共享定义。</p>
        </div>
        <button className="ow-primary" onClick={onCreate}>
          新建关系
        </button>
      </div>
      <div className="ow-graph-tools">
        <input
          aria-label="搜索关系"
          placeholder="搜索关系或两端知识…"
          value={query}
          onChange={(e) => onQuery(e.target.value)}
        />
        <select aria-label="筛选关系类型" value={kind} onChange={(e) => setKind(e.target.value)}>
          <option value="">全部类型</option>
          {Object.entries(data.relation_types || {}).map(([k, v]) => (
            <option key={k} value={k}>
              {v.label}
            </option>
          ))}
        </select>
        <select aria-label="筛选关系来源" value={origin} onChange={(e) => setOrigin(e.target.value)}>
          <option value="">全部来源</option>
          <option value="manual">手动建立</option>
          <option value="derived">已有定义派生</option>
        </select>
        <span className="ow-muted">{rows.length} 条关系</span>
      </div>
      <div className="ow-card ow-table-scroll">
        <table>
          <thead>
            <tr>
              <th>起点</th>
              <th>关系</th>
              <th>终点</th>
              <th>类型 / 基数</th>
              <th>来源</th>
              <th>数据实现</th>
              <th>操作</th>
            </tr>
          </thead>
          <tbody>
            {rows.map((e) => (
              <tr key={e.id}>
                <td>{name(e.source)}</td>
                <td>
                  <button className="ow-text-button" onClick={() => onDetail(e)}>
                    {e.label}
                  </button>
                </td>
                <td>{name(e.target)}</td>
                <td>
                  {data.relation_types?.[e.relation_type || '']?.label || '已有定义关系'}
                  <small>{e.cardinality || '未指定基数'}</small>
                </td>
                <td>{e.editable ? '手动建立' : '已有定义派生'}</td>
                <td>
                  {e.implementation_status === 'stale'
                    ? '需更新'
                    : e.implementation_status === 'configured'
                      ? '已配置字段'
                      : '未配置 / 不适用'}
                </td>
                <td>
                  <button onClick={() => onDetail(e)}>详情</button>
                  <button onClick={() => onGraph(e)}>图中定位</button>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
        {!rows.length && <p className="ow-empty">没有匹配关系。可以从图上拖拽连线或新建关系。</p>}
      </div>
    </section>
  );
}

/**
 * 关系图里点选节点后弹出的信息框：留在图上查看知识或数据表的要点，需要时再进入目录。
 * 只列出当前图上显示的知识，避免跳到被筛选掉的节点。
 */
export function GraphNodeInfo({
  id,
  data,
  items,
  physical,
  anchor,
  onClose,
  onOpen,
  onDirectory,
}: {
  id: string;
  data: WorkbenchData;
  items: BusinessItem[];
  physical: PhysicalLayer;
  /** 信息框的位置：关系图按被选中的节点算出，让信息框出现在这个节点的另一侧。 */
  anchor?: { side: 'left' | 'right'; top: number; maxHeight?: number };
  onClose: () => void;
  onOpen: (id: string) => void;
  onDirectory: (id: string) => void;
}) {
  const item = items.find((entry) => entry.id === id);
  const table = physical.tables.find((entry) => entry.id === id);
  if (!item && !table) return null;
  const columnName = (ref: string) => {
    const column = data.tables.flatMap((entry) => entry.columns).find((entry) => entry.id === ref);
    return column ? columnLabel(column) : ref;
  };
  const columnsText = (columns: string[], label: string) =>
    columns.length ? columns.map(columnName).join('、') : `${label}整表`;
  return (
    <aside
      className={`ow-graph-info ow-graph-info-${anchor?.side || 'right'}`}
      style={{ top: anchor?.top ?? 12, maxHeight: anchor?.maxHeight }}
      role="dialog"
      aria-label={item ? '知识信息' : '数据表信息'}
    >
      <header className="ow-graph-info-head">
        {item ? (
          <WorkbenchKindIcon kind={item.kind} />
        ) : (
          <span className="ow-kind-icon ow-kind-table">
            <Table2 size={17} />
          </span>
        )}
        <div>
          <strong>{item ? item.label : table?.label}</strong>
          <small>
            {item ? `${knowledgeKinds[item.kind]} · ${statusName(item)}` : `${table?.name} · ${table?.source_name}`}
          </small>
        </div>
        <button onClick={onClose} aria-label="关闭信息框">
          <X size={15} />
        </button>
      </header>
      {item ? (
        <>
          {item.description && <p className="ow-graph-info-text">{item.description}</p>}
          <h4>数据绑定</h4>
          {physical.bindings
            .filter((binding) => binding.source === id)
            .map((binding) => (
              <button key={binding.id} className="ow-graph-info-row" onClick={() => onOpen(binding.target)}>
                <span>{physical.tables.find((entry) => entry.id === binding.target)?.label}</span>
                <small>{columnsText(binding.columns, binding.label)}</small>
              </button>
            ))}
          {!physical.bindings.some((binding) => binding.source === id) && (
            <p className="ow-muted">
              {item.kind === 'entity' && entityOf(item).mapping_status === 'stale' ? '表列映射需更新' : '未绑定数据表'}
            </p>
          )}
          <h4>关系</h4>
          {data.edges
            .filter(
              (edge) =>
                (edge.source === id || edge.target === id) &&
                items.some((entry) => entry.id === (edge.source === id ? edge.target : edge.source)),
            )
            .map((edge) => {
              const other = edge.source === id ? edge.target : edge.source;
              return (
                <button key={edge.id} className="ow-graph-info-row" onClick={() => onOpen(other)}>
                  <span>{items.find((entry) => entry.id === other)?.label}</span>
                  <small>{edge.label}</small>
                </button>
              );
            })}
          {!data.edges.some((edge) => edge.source === id || edge.target === id) && (
            <p className="ow-muted">尚未关联其他知识</p>
          )}
          <button className="ow-graph-info-link" onClick={() => onDirectory(id)}>
            在目录中查看
          </button>
        </>
      ) : (
        <>
          <h4>绑定的知识</h4>
          {physical.bindings
            .filter((binding) => binding.target === id)
            .map((binding) => (
              <button key={binding.id} className="ow-graph-info-row" onClick={() => onOpen(binding.source)}>
                <span>{items.find((entry) => entry.id === binding.source)?.label}</span>
                <small>{columnsText(binding.columns, binding.label)}</small>
              </button>
            ))}
          <h4>全部列（{table?.columns.length}）</h4>
          <ul className="ow-graph-info-columns">
            {table?.columns.map((column) => (
              <li
                key={column.id}
                className={
                  physical.bindings.some((binding) => binding.target === id && binding.columns.includes(column.id))
                    ? 'ow-bound'
                    : undefined
                }
              >
                <span>{column.name}</span>
                <small>{column.data_type}</small>
              </li>
            ))}
          </ul>
        </>
      )}
    </aside>
  );
}
