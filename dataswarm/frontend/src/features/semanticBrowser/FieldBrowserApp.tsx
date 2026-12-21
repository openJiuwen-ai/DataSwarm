// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  Background,
  Controls,
  ReactFlow,
  Position,
  useReactFlow,
  useStore,
  type Node,
  type Edge,
  type FitViewOptions,
} from '@xyflow/react';
import dagre from 'dagre';
import {
  BookOpen,
  Database,
  GitBranch,
  Search,
  ArrowLeft,
  ArrowRight,
  LayoutGrid,
  List,
  RefreshCw,
} from 'lucide-react';
import '@xyflow/react/dist/style.css';
import {
  browseSemantic,
  semanticPath,
  type BrowseResponse,
  type BrowserField,
  type FieldResponse,
  type SemanticItem,
  type SemanticEdge,
} from './api';
import { ProfileView } from './ProfileView';
import { TableProfiles } from './TableProfiles';
import './semanticBrowser.css';
import { requestChatHandoff } from '../../shared/chatHandoff';
import { useDatasourceWorkspaceStore } from '../../stores/datasourceWorkspaceStore';

const tabs = [
  ['graph', '关系地图'],
  ['documents', '知识资料'],
  ['values', '字段取值'],
  ['profile', '数据画像'],
] as const;
const kinds: Record<string, string> = {
  metric: '指标',
  term: '术语',
  table: '数据表',
  column: '字段',
  rule: '规则',
  mapping: '映射',
  example: '示例',
};
const empty: BrowseResponse = { items: [], total: 0, page: 1, page_size: 12, sources: [], warnings: [] };

function SemanticGraphAutoFit({ items, options }: { items: SemanticItem[]; options: FitViewOptions }) {
  const { fitView } = useReactFlow();
  const nodesMeasured = useStore(
    (state) =>
      items.length > 0 &&
      items.every((item) => {
        const node = state.nodeLookup.get(item.id);
        return (node?.measured.width ?? 0) > 0 && (node?.measured.height ?? 0) > 0;
      }),
  );
  const width = useStore((state) => state.width);
  const height = useStore((state) => state.height);
  const lastFit = useRef<{ items: SemanticItem[]; options: FitViewOptions; width: number; height: number }>();

  useEffect(() => {
    if (!nodesMeasured || width <= 0 || height <= 0) return;
    const previous = lastFit.current;
    if (
      previous?.items === items &&
      previous.options === options &&
      previous.width === width &&
      previous.height === height
    ) {
      return;
    }
    // Controlled nodes can have measured bounds while nodesInitialized is still false.
    lastFit.current = { items, options, width, height };
    void fitView(options);
  }, [items, options, nodesMeasured, width, height, fitView]);

  return null;
}

export function SemanticBrowserApp({ fieldsOnly = false }: { fieldsOnly?: boolean }) {
  const initial = new URLSearchParams(window.location.search);
  const [view, setView] = useState(initial.get('view') || 'graph');
  const [workspace, setWorkspace] = useState(initial.get('workspace_id') || '');
  const [query, setQuery] = useState('');
  const [source, setSource] = useState('');
  const [kind, setKind] = useState('');
  const [page, setPage] = useState(1);
  const [size, setSize] = useState(12);
  const [sort, setSort] = useState('updated');
  const [list, setList] = useState(false);
  const [focus, setFocus] = useState(initial.get('focus') || '');
  const [data, setData] = useState<BrowseResponse>(empty);
  const [selected, setSelected] = useState<SemanticItem | null>(null);
  const [selectedEdge, setSelectedEdge] = useState<SemanticEdge | null>(null);
  const [fields, setFields] = useState<BrowserField[]>([]);
  const [fieldId, setFieldId] = useState(initial.get('field_id') || '');
  const [fieldQuery, setFieldQuery] = useState('');
  const [fieldPage, setFieldPage] = useState(1);
  const [fieldTotal, setFieldTotal] = useState(0);
  const [fieldData, setFieldData] = useState<FieldResponse | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');
  const [refresh, setRefresh] = useState(0);
  const isFields = view === 'values' || view === 'profile';
  const receiveProfileSources = useCallback(
    (sources: BrowseResponse['sources']) => setData((current) => ({ ...current, sources })),
    [],
  );
  const useKnowledge = () => {
    if (!selected) return;
    const input = `请结合“${selected.label}”回答我的问题。\n知识引用：${selected.id}\n我的问题：`;
    requestChatHandoff(input);
  };
  const loadRoute = useCallback(() => {
    const params = new URLSearchParams(window.location.search);
    setView(params.get('view') || 'graph');
    setFieldId(params.get('field_id') || '');
    setFocus(params.get('focus') || '');
    setWorkspace(params.get('workspace_id') || '');
  }, []);
  useEffect(() => {
    window.addEventListener('popstate', loadRoute);
    window.addEventListener('jiuwen:routechange', loadRoute);
    return () => {
      window.removeEventListener('popstate', loadRoute);
      window.removeEventListener('jiuwen:routechange', loadRoute);
    };
  }, [loadRoute]);
  const changeView = (next: string, nextField = fieldId) => {
    setView(next);
    setPage(1);
    setKind('');
    setQuery('');
    setFocus('');
    setSelectedEdge(null);
    setFieldData(null);
    setFieldId(nextField);
    window.history.replaceState(null, '', semanticPath(next, nextField, '', workspace));
  };
  useEffect(() => {
    if (isFields) return;
    const controller = new AbortController();
    setLoading(true);
    setError('');
    const timer = window.setTimeout(() => {
      void browseSemantic(
        { view, source_id: source, q: query, kind, page, page_size: view === 'graph' ? 48 : size, focus, sort },
        controller.signal,
        workspace,
      )
        .then((result) => {
          setData(result);
          setSelected(
            (current) =>
              result.items.find((item) => item.id === current?.id) ??
              (view === 'documents' && current?.id.startsWith('knowledge:')
                ? current
                : result.items.find((item) => item.kind === 'metric') || result.items[0]) ??
              null,
          );
        })
        .catch((reason) => {
          if (!controller.signal.aborted) setError(String(reason.message || reason));
        })
        .finally(() => {
          if (!controller.signal.aborted) setLoading(false);
        });
    }, 200);
    return () => {
      window.clearTimeout(timer);
      controller.abort();
    };
  }, [view, isFields, source, query, kind, page, size, focus, sort, refresh, workspace]);
  useEffect(() => {
    if (view !== 'values') return;
    const controller = new AbortController();
    const timer = window.setTimeout(() => {
      void browseSemantic<Omit<BrowseResponse, 'items'> & { items: BrowserField[] }>(
        { view: 'fields', source_id: source, q: fieldQuery, page: fieldPage, page_size: 40 },
        controller.signal,
        workspace,
      )
        .then((result) => {
          setFields(result.items);
          setFieldTotal(result.total);
          setData((current) => ({ ...current, sources: result.sources, warnings: result.warnings }));
          setFieldId((current) => current || result.items[0]?.id || '');
        })
        .catch((reason) => {
          if (!controller.signal.aborted) setError(String(reason.message || reason));
        });
    }, 200);
    return () => {
      controller.abort();
      window.clearTimeout(timer);
    };
  }, [isFields, view, source, fieldQuery, fieldPage, refresh, workspace]);
  useEffect(() => {
    if (view !== 'values' || !fieldId) return;
    const controller = new AbortController();
    setLoading(true);
    setError('');
    setFieldData(null);
    const timer = window.setTimeout(() => {
      void browseSemantic<FieldResponse>(
        { view, source_id: source, field_id: fieldId, q: query, page, page_size: size },
        controller.signal,
        workspace,
      )
        .then(setFieldData)
        .catch((reason) => {
          if (!controller.signal.aborted) setError(String(reason.message || reason));
        })
        .finally(() => {
          if (!controller.signal.aborted) setLoading(false);
        });
    }, 200);
    return () => {
      controller.abort();
      window.clearTimeout(timer);
    };
  }, [isFields, view, fieldId, source, query, page, size, refresh, workspace]);
  const nodes = useMemo<Node[]>(() => {
    const graph = new dagre.graphlib.Graph();
    graph.setGraph({ rankdir: 'LR', nodesep: 30, ranksep: 85, marginx: 20, marginy: 20 });
    graph.setDefaultEdgeLabel(() => ({}));
    const linked = new Set((data.edges || []).flatMap((edge) => [edge.source, edge.target]));
    data.items
      .filter((item) => linked.has(item.id))
      .forEach((item) => graph.setNode(item.id, { width: 200, height: 76 }));
    (data.edges || []).forEach((edge) => graph.setEdge(edge.source, edge.target));
    dagre.layout(graph);
    const graphBottom = Math.max(0, ...graph.nodes().map((id) => graph.node(id).y + 70));
    let isolated = 0;
    return data.items.map((item) => {
      const point = graph.node(item.id);
      const position = point
        ? { x: point.x - 100, y: point.y - 38 }
        : { x: (isolated % 4) * 240, y: graphBottom + 50 + Math.floor(isolated++ / 4) * 106 };
      return {
        id: item.id,
        position,
        sourcePosition: Position.Right,
        targetPosition: Position.Left,
        data: {
          label: (
            <div className="sb-node">
              <span>{item.kind_label}</span>
              <strong>{item.label}</strong>
            </div>
          ),
        },
        className: selected?.id === item.id ? 'sb-node-selected' : '',
      };
    });
  }, [data.items, data.edges, selected?.id]);
  const edges = useMemo<Edge[]>(
    () =>
      (data.edges ?? []).map((edge) => ({
        ...edge,
        label: edge.label,
        type: 'smoothstep',
        className: selectedEdge?.id === edge.id ? 'sb-edge-selected' : '',
      })),
    [data.edges, selectedEdge],
  );
  const fitViewOptions = useMemo<FitViewOptions>(
    () => ({
      padding: 0.2,
      maxZoom: 1,
      nodes:
        !focus && data.edges?.length
          ? [...new Set(data.edges.flatMap((edge) => [edge.source, edge.target]))].map((id) => ({ id }))
          : undefined,
    }),
    [focus, data.edges],
  );
  const total = isFields ? (fieldData?.total ?? 0) : data.total;
  const actualPage = isFields ? (fieldData?.page ?? page) : data.page;
  const actualSize = view === 'graph' ? data.page_size : size;
  const pages = Math.max(1, Math.ceil(total / actualSize));
  return (
    <div className="sb-app">
      <header className="sb-heading">
        <div>
          <span className="sb-eyebrow">语义浏览器</span>
          <h1>读懂你的数据。</h1>
          <p>从业务定义出发，查看联系、字段取值和数据画像。</p>
        </div>
        <button className="sb-button" onClick={() => setRefresh((value) => value + 1)}>
          <RefreshCw size={14} />
          刷新
        </button>
      </header>
      <div className="sb-toolbar">
        <div className="sb-tabs">
          {tabs
            .filter(([key]) => !fieldsOnly || key === 'values' || key === 'profile')
            .map(([key, label]) => (
              <button key={key} className={view === key ? 'active' : ''} onClick={() => changeView(key)}>
                {label}
              </button>
            ))}
        </div>
        <label className="sb-search">
          <Search size={15} />
          <input
            value={query}
            onChange={(event) => {
              setQuery(event.target.value);
              setPage(1);
              setFocus('');
            }}
            placeholder={view === 'values' ? '搜索字段中实际记录的值…' : '搜索名称或定义…'}
          />
        </label>
      </div>
      <div className="sb-filters">
        <select
          aria-label="数据源"
          value={source}
          onChange={(event) => {
            setSource(event.target.value);
            setPage(1);
            setFieldId('');
            setSelected(null);
            setFocus('');
          }}
        >
          <option value="">全部数据源</option>
          {data.sources.map((item) => (
            <option key={item.id} value={item.id}>
              {item.name}
            </option>
          ))}
        </select>
        {!isFields && (
          <>
            <select
              aria-label="资料类型"
              value={kind}
              onChange={(event) => {
                setKind(event.target.value);
                setPage(1);
              }}
            >
              <option value="">全部类型</option>
              {Object.entries(kinds).map(([key, label]) => (
                <option key={key} value={key}>
                  {label}
                </option>
              ))}
            </select>
            {view === 'documents' && (
              <>
                <select
                  aria-label="排序"
                  value={sort}
                  onChange={(event) => {
                    setSort(event.target.value);
                    setPage(1);
                  }}
                >
                  <option value="updated">最近更新</option>
                  <option value="name">名称排序</option>
                </select>
                <button className="sb-button" onClick={() => setList((value) => !value)}>
                  {list ? <LayoutGrid size={14} /> : <List size={14} />}
                  {list ? '卡片' : '列表'}
                </button>
              </>
            )}
          </>
        )}
        {focus && (
          <button className="sb-button" onClick={() => setFocus('')}>
            返回全部对象
          </button>
        )}
      </div>
      {workspace && (
        <div className="sb-workspace-note" role="status">
          正在查看工作空间「{workspace}」的语义资料（来自链接）。
        </div>
      )}
      {error && (
        <div className="sb-error" role="alert">
          {error}
          <button onClick={() => setRefresh((value) => value + 1)}>重试</button>
        </div>
      )}
      {data.warnings.length > 0 && (
        <details className="sb-warnings">
          <summary>部分资料尚不可用 · {data.warnings.length} 项</summary>
          {data.warnings.map((message) => (
            <p key={message}>{message}</p>
          ))}
        </details>
      )}
      {view === 'profile' ? (
        <TableProfiles
          key={source}
          source={source}
          refresh={refresh}
          initialField={fieldId}
          workspace={workspace}
          onSources={receiveProfileSources}
        />
      ) : (
        <div className="sb-layout">
          <section className="sb-main" aria-busy={loading}>
            {loading && (
              <div className="sb-loading" role="status">
                正在读取已发布资料…
              </div>
            )}
            {view === 'graph' ? (
              <>
                <div className="sb-canvas">
                  {data.items.length ? (
                    <ReactFlow
                      nodes={nodes}
                      edges={edges}
                      fitView
                      minZoom={0.001}
                      fitViewOptions={fitViewOptions}
                      nodesDraggable
                      nodesConnectable={false}
                      onNodeClick={(_, node) => {
                        setSelected(data.items.find((item) => item.id === node.id) ?? null);
                        setSelectedEdge(null);
                      }}
                      onEdgeClick={(_, edge) => {
                        setSelectedEdge(data.edges?.find((item) => item.id === edge.id) ?? null);
                      }}
                    >
                      <SemanticGraphAutoFit items={data.items} options={fitViewOptions} />
                      <Background />
                      <Controls showInteractive={false} />
                    </ReactFlow>
                  ) : (
                    <div className="sb-empty">
                      <GitBranch size={30} />
                      <h3>这里还没有匹配的语义对象</h3>
                      <p>发布指标、术语或采集数据结构后，关系会在这里呈现。</p>
                    </div>
                  )}
                </div>
                <div className="sb-graph-status">
                  {data.edges?.length
                    ? `${data.items.length} 个对象 · ${data.edges.length} 条已登记关系 · ${focus ? '已完整展示当前展开对象' : '默认聚焦关系网络，缩小可查看全部对象'}`
                    : '当前对象之间尚无已登记关系；可点选对象展开相关知识。'}
                </div>
                <button className="sb-hint" onClick={() => changeView('values')}>
                  <BookOpen size={18} />
                  <span>
                    <b>知识也在图之外。</b>
                    <small>字段取值与动态画像独立保存，仍可供检索和分析参考。</small>
                  </span>
                  <ArrowRight size={16} />
                </button>
              </>
            ) : isFields ? (
              <>
                <div className="sb-field-picker">
                  <label className="sb-search">
                    <Search size={14} />
                    <input
                      value={fieldQuery}
                      onChange={(event) => {
                        setFieldQuery(event.target.value);
                        setFieldPage(1);
                      }}
                      placeholder="搜索要查看的表或字段…"
                    />
                  </label>
                  <select
                    aria-label="字段"
                    value={fieldId}
                    onChange={(event) => {
                      setFieldId(event.target.value);
                      setPage(1);
                    }}
                  >
                    {fieldId && !fields.some((field) => field.id === fieldId) && (
                      <option value={fieldId}>{fieldData?.field.physical_name || '当前字段'}</option>
                    )}
                    {fields.map((field) => (
                      <option value={field.id} key={field.id}>
                        {field.table} / {field.label}
                      </option>
                    ))}
                  </select>
                  {fieldTotal > 40 && (
                    <div className="sb-pager">
                      <button disabled={fieldPage <= 1} onClick={() => setFieldPage((value) => value - 1)}>
                        上一组字段
                      </button>
                      <span>
                        {fieldPage} / {Math.ceil(fieldTotal / 40)}
                      </span>
                      <button
                        disabled={fieldPage * 40 >= fieldTotal}
                        onClick={() => setFieldPage((value) => value + 1)}
                      >
                        下一组字段
                      </button>
                    </div>
                  )}
                </div>
                <div className="sb-main-scroll">
                  {fieldData ? (
                    <>
                      <div className="sb-section-heading">
                        <div>
                          <span className="sb-eyebrow">{view === 'values' ? '字段取值' : '数据画像'}</span>
                          <h2>{fieldData.field.label}</h2>
                          <code>{fieldData.field.physical_name}</code>
                        </div>
                        <span className="sb-badge">{fieldData.field.data_type}</span>
                      </div>
                      {view === 'profile' ? (
                        <ProfileView context={fieldData.context} />
                      ) : fieldData.status === 'protected' ? (
                        <div className="sb-scope">
                          <strong>内容受保护</strong>
                          <p>不展示该字段的原始值或样本。</p>
                        </div>
                      ) : (
                        <>
                          <div className="sb-scope">
                            当前已发布快照记录了以下取值。取值字典不保证包含未来或全部业务值；业务映射请查阅知识资料。
                          </div>
                          <div className="sb-value-table">
                            <div className="sb-value-row">
                              <span>数据中实际记录的值</span>
                              <span>业务含义与依据</span>
                            </div>
                            {fieldData.items?.map((value) => (
                              <div className="sb-value-row" key={value.value_id}>
                                <code>{value.value_text}</code>
                                <span>
                                  {fieldData.mappings
                                    ?.filter((mapping) => String(mapping.code) === value.value_text)
                                    .map((mapping) => (
                                      <span className="sb-value-meaning" key={mapping.asset_id}>
                                        <b>{mapping.label}</b>
                                        <small>
                                          {mapping.title} · 第 {mapping.revision} 版
                                        </small>
                                      </span>
                                    )) || null}
                                  {!fieldData.mappings?.some(
                                    (mapping) => String(mapping.code) === value.value_text,
                                  ) && <span className="sb-muted">未记录业务映射</span>}
                                </span>
                              </div>
                            ))}
                          </div>
                          {!fieldData.items?.length && (
                            <p className="sb-empty">未记录匹配取值；这不代表业务数据为空。</p>
                          )}
                          <button className="sb-button" onClick={() => changeView('profile')}>
                            查看这个字段的数据画像 <ArrowRight size={14} />
                          </button>
                        </>
                      )}
                    </>
                  ) : (
                    !loading && (
                      <div className="sb-empty">
                        <Database size={28} />
                        <p>选择一个已发布字段，查看取值或画像。</p>
                      </div>
                    )
                  )}
                </div>
              </>
            ) : (
              <div className="sb-main-scroll">
                <div className={list ? 'sb-doc-list' : 'sb-doc-grid'}>
                  {data.items.map((item) => (
                    <button
                      className={`sb-document ${selected?.id === item.id ? 'active' : ''}`}
                      key={item.id}
                      onClick={() => {
                        setSelected(item);
                        setSelectedEdge(null);
                      }}
                    >
                      <span className="sb-badge">{item.kind_label}</span>
                      <h3>{item.label}</h3>
                      <p>{item.description}</p>
                      <footer>
                        <span>{String(item.details.updated_at || '已发布')}</span>
                        <ArrowRight size={13} />
                      </footer>
                    </button>
                  ))}
                </div>
                {!data.items.length && !loading && (
                  <div className="sb-empty">
                    <BookOpen size={28} />
                    <h3>暂无匹配资料</h3>
                    <p>调整关键词、类型或来源筛选。</p>
                  </div>
                )}
              </div>
            )}
            {view !== 'profile' && (
              <footer className="sb-pagination">
                <span>
                  {total ? (actualPage - 1) * actualSize + 1 : 0}—{Math.min(actualPage * actualSize, total)} / 共{' '}
                  {total} 项
                </span>
                <div className="sb-pager">
                  <button disabled={actualPage <= 1} onClick={() => setPage(actualPage - 1)} aria-label="上一页">
                    <ArrowLeft size={13} />
                  </button>
                  <span>
                    {actualPage} / {pages}
                  </span>
                  <button disabled={actualPage >= pages} onClick={() => setPage(actualPage + 1)} aria-label="下一页">
                    <ArrowRight size={13} />
                  </button>
                  {view !== 'graph' && (
                    <select
                      aria-label="每页数量"
                      value={size}
                      onChange={(event) => {
                        setSize(Number(event.target.value));
                        setPage(1);
                      }}
                    >
                      {[12, 24, 48].map((n) => (
                        <option key={n} value={n}>
                          {n} / 页
                        </option>
                      ))}
                    </select>
                  )}
                </div>
              </footer>
            )}
          </section>
          <aside className="sb-detail">
            {isFields ? (
              fieldData ? (
                <>
                  <span className="sb-badge">{view === 'values' ? '字段取值' : '数据画像'}</span>
                  <h2>{fieldData.field.label}</h2>
                  <p>{fieldData.field.physical_name}</p>
                  <div className="sb-kv">
                    <span>数据源</span>
                    <span>{fieldData.field.source_name}</span>
                  </div>
                  <div className="sb-kv">
                    <span>所属数据表</span>
                    <span>{fieldData.field.table}</span>
                  </div>
                  <div className="sb-kv">
                    <span>内容状态</span>
                    <span>{fieldData.field.sensitive ? '受保护' : '按发布快照读取'}</span>
                  </div>
                  <div className="sb-scope">这类资料不需要成为关系图节点，也可以被检索或按字段关联读取。</div>
                  <h3>使用边界</h3>
                  <p>画像说明观测范围；字段取值帮助识别数据条件。它们不替代本次问题的实际查询。</p>
                </>
              ) : (
                <p className="sb-muted">选择字段查看来源。</p>
              )
            ) : selectedEdge ? (
              <>
                <span className="sb-badge">知识关系</span>
                <h2>{selectedEdge.label}</h2>
                <p>
                  {data.items.find((item) => item.id === selectedEdge.source)?.label} →{' '}
                  {data.items.find((item) => item.id === selectedEdge.target)?.label}
                </p>
                <h3>关系依据</h3>
                <div className="sb-scope">{selectedEdge.basis}</div>
              </>
            ) : selected ? (
              <>
                <span className="sb-badge">{selected.kind_label}</span>
                <h2>{selected.label}</h2>
                <p className="sb-description">{selected.description || '尚未填写说明。'}</p>
                {Object.entries(selected.details)
                  .filter(([key]) =>
                    [
                      'unit',
                      'revision_no',
                      'source_name',
                      'physical_name',
                      'updated_at',
                      'data_type',
                      'origin',
                    ].includes(key),
                  )
                  .map(([key, value]) => (
                    <div className="sb-kv" key={key}>
                      <span>
                        {
                          {
                            unit: '单位',
                            revision_no: '口径版本',
                            source_name: '数据源',
                            physical_name: '数据定位',
                            updated_at: '更新时间',
                            data_type: '数据类型',
                            origin: '来源',
                          }[key]
                        }
                      </span>
                      <span>
                        {key === 'origin'
                          ? (
                              { manual: '人工维护', schema_auto: '数据结构派生', document: '文档资料' } as Record<
                                string,
                                string
                              >
                            )[String(value)] || '已发布业务资料'
                          : String(value ?? '未记录')}
                      </span>
                    </div>
                  ))}
                {selected.details.definition && (
                  <details className="sb-scope">
                    <summary>查看发布定义</summary>
                    <Definition value={selected.details.definition} />
                  </details>
                )}
                {Array.isArray(selected.details.synonyms) && selected.details.synonyms.length > 0 && (
                  <div className="sb-scope">
                    <strong>常用别名</strong>
                    <p>{selected.details.synonyms.join('、')}</p>
                  </div>
                )}
                {selected.details.payload && (
                  <div className="sb-scope">
                    <strong>结构化说明</strong>
                    <p>
                      {Object.entries(selected.details.payload as Record<string, unknown>).map(([key, value]) => (
                        <span className="sb-value-meaning" key={key}>
                          {(
                            {
                              field_refs: '关联字段',
                              field: '适用字段',
                              operator: '条件',
                              value: '取值',
                              mode: '规则方式',
                              entries: '映射',
                            } as Record<string, string>
                          )[key] || '说明'}
                          ：
                          {Array.isArray(value)
                            ? value
                                .map((item) =>
                                  typeof item === 'object'
                                    ? Object.entries(item)
                                        .filter(([k]) => k !== 'evidence_ref')
                                        .map(([, v]) => String(v))
                                        .join(' → ')
                                    : String(item),
                                )
                                .join('；')
                            : String(value)}
                        </span>
                      ))}
                    </p>
                  </div>
                )}
                {selected.details.evidence_quote && (
                  <div className="sb-scope">
                    <strong>来源摘录</strong>
                    <p>{String(selected.details.evidence_quote)}</p>
                  </div>
                )}
                {selected.kind === 'column' && (
                  <div className="sb-detail-actions">
                    <button
                      className="sb-button"
                      onClick={() => {
                        changeView('values', selected.id);
                      }}
                    >
                      字段取值
                    </button>
                    <button
                      className="sb-button"
                      onClick={() => {
                        changeView('profile', selected.id);
                      }}
                    >
                      数据画像
                    </button>
                  </div>
                )}
                {view === 'graph' && (
                  <button className="sb-button primary" onClick={() => setFocus(selected.id)}>
                    展开相关知识 <GitBranch size={14} />
                  </button>
                )}
                <button className="sb-button primary" onClick={useKnowledge}>
                  带入对话 <ArrowRight size={14} />
                </button>
                {data.neighborhood_total && data.neighborhood_total > 120 ? (
                  <p className="sb-muted">关系较多，仅展示前 120 个相邻对象；可继续选择节点展开。</p>
                ) : null}
              </>
            ) : (
              <div className="sb-empty">点击节点、关系或资料查看详情。</div>
            )}
          </aside>
        </div>
      )}
    </div>
  );
}

function Definition({ value }: { value: unknown }) {
  if (!value || typeof value !== 'object') return <p>{String(value ?? '')}</p>;
  return (
    <dl>
      {Object.entries(value as Record<string, unknown>)
        .filter(
          ([key, entry]) =>
            [
              'display_name',
              'unit',
              'expression',
              'time_dimension',
              'allowed_dimensions',
              'fixed_filters',
              'synonyms',
              'dependencies',
              'timezone',
              'time_grains',
            ].includes(key) &&
            entry != null &&
            entry !== '',
        )
        .map(([key, entry]) => (
          <div className="sb-kv" key={key}>
            <dt>
              {(
                {
                  unit: '单位',
                  display_name: '名称',
                  description: '说明',
                  formula: '公式',
                  time_dimension: '时间字段',
                  allowed_dimensions: '可分析维度',
                  fixed_filters: '固定条件',
                  synonyms: '常用别名',
                  dependencies: '依赖指标',
                  timezone: '时区',
                  time_grains: '时间粒度',
                  expression: '表达式',
                } as Record<string, string>
              )[key] || key}
            </dt>
            <dd>
              {typeof entry === 'object' && !Array.isArray(entry) ? (
                <DefinitionExpression value={entry} />
              ) : Array.isArray(entry) ? (
                entry
                  .map((item) => (typeof item === 'object' ? Object.values(item).map(String).join(' ') : String(item)))
                  .join('、')
              ) : (
                String(entry)
              )}
            </dd>
          </div>
        ))}
    </dl>
  );
}

function DefinitionExpression({ value }: { value: unknown }) {
  const expression = value as { dialects?: Record<string, string>; resolved_dialect?: string };
  return (
    <code>
      {expression.dialects?.[expression.resolved_dialect || ''] ||
        Object.values(expression.dialects || {})[0] ||
        '未记录表达式'}
    </code>
  );
}
