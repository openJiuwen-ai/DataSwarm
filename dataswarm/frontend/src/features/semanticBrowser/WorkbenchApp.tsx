// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { Box, GitBranch, Layers, Link2, Plus, RefreshCw, Search, Settings2, Tags, X } from 'lucide-react';
import {
  workbenchRequest,
  type BusinessEdge,
  type BusinessView,
  type Property,
  type WorkbenchData,
} from './workbenchApi';
import {
  EMPTY_PHYSICAL_LAYER,
  businessGraph,
  describeKnowledge,
  entityOf,
  graphPositions,
  kindOrder,
  knowledgeKinds,
  physicalLayer,
  resolveInitialSelection,
  statusName,
} from './workbenchModel';
import { EntityEditor, PropertyProfile } from './EntityEditor';
import { KnowledgeDialog, RelationDialog, ViewDialog } from './WorkbenchDialogs';
import { WorkbenchGraph } from './WorkbenchGraph';
import { WorkbenchKindIcon } from './WorkbenchKindIcon';
import {
  ChangeHistory,
  DataPreview,
  GraphNodeInfo,
  KnowledgeFacts,
  MetricDefinition,
  RelationDirectory,
  UsageInspector,
} from './WorkbenchInspect';
import { openSemanticBrowser } from './api';
import { PublishDialog } from './PublishDialog';
import { openSemanticPage } from './routes';
import { fetchRelease, fetchWorkingCopy, type ReleaseRow, type WorkingCopySummary } from '../release/api';
import { netDiff, shortReleaseId } from '../release/releaseModel';
import { toast } from '../_shared/ui/Feedback';
import './semanticBrowser.css';
import './workbench.css';

const empty: WorkbenchData = {
  items: [],
  edges: [],
  tables: [],
  views: [],
  sources: [],
  warnings: [],
  workspace_id: '',
};
const collections = [
  ['all', '全部知识', Layers],
  ['entity', '实体', Box],
  ['concepts', '术语与指标', Tags],
  ['rules', '规则与映射', Settings2],
  ['relations', '关系', Link2],
] as const;
/** 知识目录一次渲染的条数：条目很多时先显示这一批，其余点“显示更多”再展开。 */
const CATALOG_PAGE = 30;
/** 来源数据预览只按已保存的结构读取；按数据表派生、尚未保存的结构先提示保存。 */
function DerivedStructureNotice() {
  return <p className="ow-muted">这份结构按数据表派生，尚未保存。补充标识列和行粒度并保存结构后，才能预览来源数据。</p>;
}

export function WorkbenchApp({ workspace }: { workspace: string }) {
  const [data, setData] = useState<WorkbenchData>(empty);
  const [error, setError] = useState('');
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false);
  const [refresh, setRefresh] = useState(0);
  const [selected, setSelected] = useState(() => new URLSearchParams(window.location.search).get('focus') || '');
  // 深链携带的定位 id（版本页信息框「在目录中查看」跳入）：只在首载解析一次；
  // 条目可能来自历史版本而已不在草稿——不能静默换成列表第一项（会显示成别的知识）
  const focusRef = useRef(selected);
  const firstLoad = useRef(true);
  const [missingFocus, setMissingFocus] = useState('');
  const [collection, setCollection] = useState('all');
  const [query, setQuery] = useState('');
  const [catalogLimit, setCatalogLimit] = useState(CATALOG_PAGE);
  const [mode, setMode] = useState<'directory' | 'graph' | 'relations'>('directory');
  const [graphView, setGraphView] = useState('');
  const [graphQuery, setGraphQuery] = useState('');
  const [graphKind, setGraphKind] = useState('');
  const [showPhysical, setShowPhysical] = useState(true);
  const [positions, setPositions] = useState<BusinessView['positions']>({});
  const [tab, setTab] = useState('overview');
  const [dirty, setDirty] = useState(false);
  const [editorEpoch, setEditorEpoch] = useState(0);
  const [dialog, setDialog] = useState<'new' | 'edit' | 'relation' | 'new-view' | 'save-view' | 'edit-view' | ''>('');
  const [edge, setEdge] = useState<BusinessEdge | null>(null);
  const [editingEdge, setEditingEdge] = useState<BusinessEdge>();
  const [connection, setConnection] = useState<{ source: string; target: string }>();
  const [graphFocus, setGraphFocus] = useState('');
  const [inspect, setInspect] = useState(false);
  const [showHistory, setShowHistory] = useState(false);
  const [publishOpen, setPublishOpen] = useState(false);
  // 工具栏的版本信息：Working Copy 摘要 + 生效版本的口径计数（未发布变更 ↑N 的对照基线）
  const [toolbar, setToolbar] = useState<{
    summary: WorkingCopySummary | null;
    active: ReleaseRow | null;
    error: string;
  }>({ summary: null, active: null, error: '' });
  const [property, setProperty] = useState<Property | null>(null);
  const [editorRequest, setEditorRequest] = useState<{
    mode: 'mapping' | 'property';
    property?: Property;
    sequence: number;
  }>();
  const mounted = useRef(true);
  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);
  useEffect(() => {
    const controller = new AbortController();
    setLoading(true);
    setError('');
    void workbenchRequest(workspace, undefined, controller.signal)
      .then((result) => {
        if (controller.signal.aborted) return;
        setData(result);
        if (firstLoad.current) {
          // 首载按深链 focus 解析初始选中：指向的条目可能来自历史版本、已不在当前草稿
          firstLoad.current = false;
          const pick = resolveInitialSelection(result.items.map((n) => n.id), focusRef.current);
          setSelected(pick.selected);
          setMissingFocus(pick.missingFocus);
          return;
        }
        setSelected((id) => (result.items.some((n) => n.id === id) ? id : result.items[0]?.id || ''));
      })
      .catch((reason: Error) => {
        if (!controller.signal.aborted) setError(reason.message);
      })
      .finally(() => {
        if (!controller.signal.aborted) setLoading(false);
      });
    return () => controller.abort();
  }, [workspace, refresh]);
  useEffect(() => {
    const prevent = (event: BeforeUnloadEvent) => {
      if (dirty || (graphView && Object.keys(positions).length > 0)) {
        event.preventDefault();
        event.returnValue = '';
      }
    };
    window.addEventListener('beforeunload', prevent);
    return () => window.removeEventListener('beforeunload', prevent);
  }, [dirty, graphView, positions]);
  const navigate = useCallback(
    (action: () => void, preserveLayout = false) => {
      if (dirty && !window.confirm('实体结构尚未保存，是否放弃修改？')) return;
      if (
        !preserveLayout &&
        mode === 'graph' &&
        graphView &&
        Object.keys(positions).length &&
        !window.confirm('视图布局尚未保存，是否放弃布局修改？')
      )
        return;
      if (dirty) setEditorEpoch((n) => n + 1);
      if (!preserveLayout) setPositions({});
      setDirty(false);
      setProperty(null);
      setEdge(null);
      setEditingEdge(undefined);
      setConnection(undefined);
      setEditorRequest(undefined);
      action();
    },
    [dirty, mode, graphView, positions],
  );
  // 工具栏的生效版本与未发布变更数：读 Working Copy 摘要和生效版本的口径计数。
  // 读取失败只隐藏工具栏的版本信息，不阻塞工作台；发布对话框干跑会报告真实原因。
  useEffect(() => {
    let mounted = true;
    const load = async () => {
      try {
        const summary = await fetchWorkingCopy(workspace);
        const activeId = summary.active_release_id || '';
        const active = activeId ? await fetchRelease(workspace, activeId) : null;
        if (mounted) setToolbar({ summary, active, error: '' });
      } catch (reason: unknown) {
        if (mounted) {
          setToolbar({ summary: null, active: null, error: reason instanceof Error ? reason.message : '' });
        }
      }
    };
    void load();
    return () => {
      mounted = false;
    };
  }, [workspace, refresh]);
  const pendingDiff =
    toolbar.summary && toolbar.active && Object.keys(toolbar.summary.asset_counts).length
      ? netDiff(toolbar.summary.asset_counts, toolbar.active.asset_counts) : null;
  const viewRelease = (id = '') => navigate(() => openSemanticPage('releases', id, workspace));
  const onPublished = (release: ReleaseRow) => {
    setPublishOpen(false);
    const id = shortReleaseId(release.release_id);
    toast.success(release.is_active && release.status === 'ready'
      ? `已发布并生效：${id}` : `已发布 ${id}，当前无法绑定，未切换生效版本`);
    openSemanticPage('releases', release.release_id, workspace);
  };
  const item = data.items.find((n) => n.id === selected);
  const currentView = data.views.find((v) => v.id === graphView);
  const graph = useMemo(
    () => businessGraph(data, graphView, graphQuery, graphKind),
    [data, graphView, graphQuery, graphKind],
  );
  const catalogIds = useMemo(() => data.items.map((n) => n.id), [data.items]);
  // Data tables bound by the knowledge on screen, drawn beside the knowledge grid.
  const physical = useMemo(() => physicalLayer(graph.items, data), [graph.items, data]);
  const shownPhysical = showPhysical ? physical : EMPTY_PHYSICAL_LAYER;
  const layout = useMemo(
    () => graphPositions(graph.items, catalogIds, currentView?.positions || {}, positions),
    [graph.items, catalogIds, currentView?.positions, positions],
  );
  // Entities are what this workbench models, so they are listed ahead of other knowledge.
  const rows = data.items
    .filter(
      (n) =>
        (collection === 'all' ||
          n.kind === collection ||
          (collection === 'concepts' && ['term', 'metric'].includes(n.kind)) ||
          (collection === 'rules' && ['rule', 'mapping', 'example'].includes(n.kind))) &&
        `${n.label} ${n.description}`.toLocaleLowerCase().includes(query.trim().toLocaleLowerCase()),
    )
    .sort((a, b) => (kindOrder[a.kind] ?? 9) - (kindOrder[b.kind] ?? 9));
  // 选中的知识排在未显示的部分时（从关系图、新建知识或深链进入），把它所在的行一并显示出来
  const selectedIndex = rows.findIndex((n) => n.id === item?.id);
  const shown =
    rows.length > Math.max(catalogLimit, selectedIndex + 1)
      ? rows.slice(0, Math.max(catalogLimit, selectedIndex + 1))
      : rows;
  const switchGraph = (id: string) =>
    navigate(() => {
      setMode('graph');
      setGraphView(id);
      setGraphQuery('');
      setGraphKind('');
      setPositions({});
      setGraphFocus('');
    });
  const select = (id: string) =>
    navigate(() => {
      setSelected(id);
      setMode('directory');
      setTab('overview');
    });
  const mutate = async (body: Record<string, unknown>) => {
    setBusy(true);
    try {
      const result = await workbenchRequest<{ id: string }>(workspace, body);
      const next = await workbenchRequest(workspace);
      if (!mounted.current) return;
      setData(next);
      setDirty(false);
      setDialog('');
      if (body.action === 'remove-view') {
        setGraphView('');
        setMode('graph');
        setPositions({});
      }
      if (body.action === 'remove-relation') setEdge(null);
      if (body.action === 'save-view') {
        setGraphView(result.id);
        setMode('graph');
        setGraphQuery('');
        setGraphKind('');
        setPositions({});
      }
      if (['create-knowledge', 'revise-knowledge'].includes(String(body.action))) {
        setSelected(result.id);
        setMode('directory');
        setCollection('all');
        setQuery('');
        setTab('overview');
      }
    } finally {
      if (mounted.current) setBusy(false);
    }
  };
  const perform = (body: Record<string, unknown>) => {
    setError('');
    void mutate(body).catch((reason: Error) => setError(reason.message));
  };
  const open = (kind: typeof dialog) => navigate(() => setDialog(kind), true);
  const related = data.edges.filter((e) => e.source === item?.id || e.target === item?.id);
  const knowledgeNames = useMemo(() => Object.fromEntries(data.items.map((n) => [n.id, n.label])), [data.items]);
  const viewPositions = { ...currentView?.positions, ...positions };
  return (
    <div className="ow-app" aria-busy={loading || busy}>
      <header className="ow-topbar">
        <div>
          <small>知识与业务语义</small>
          <h1>本体工作台</h1>
        </div>
        <div className="ow-actions">
          <button onClick={() => navigate(() => setShowHistory(true))}>修改记录</button>
          <button onClick={() => navigate(() => openSemanticBrowser('profile', '', '', workspace))}>数据画像</button>
          <button onClick={() => navigate(() => openSemanticBrowser('values', '', '', workspace))}>字段取值</button>
          {toolbar.summary?.active_release_id && (
            <button
              title={toolbar.summary.active_release_id}
              onClick={() => viewRelease(toolbar.summary?.active_release_id || '')}
            >
              {toolbar.active?.status === 'unbound' ? '已选版本（无法绑定）' : '生效版本'} {shortReleaseId(toolbar.summary.active_release_id)}
            </button>
          )}
          {pendingDiff !== null && pendingDiff !== 0 && (
            <button
              title="工作副本与生效版本的口径行数差"
              onClick={() => viewRelease(toolbar.summary?.active_release_id || '')}
            >
              ↑{pendingDiff} 未发布变更
            </button>
          )}
          <button
            className="ow-primary"
            disabled={dirty || busy || loading}
            title={dirty ? '有未保存的建模修改，保存后再发布' : undefined}
            onClick={() => setPublishOpen(true)}
          >
            发布新版本
          </button>
          <button onClick={() => viewRelease()}>查看 Release→</button>
          <button
            onClick={() => navigate(() => setRefresh((n) => n + 1))}
            disabled={loading || busy}
            aria-label="刷新知识"
          >
            <RefreshCw size={15} />
          </button>
          <button className="ow-primary" disabled={busy} onClick={() => open('new')}>
            <Plus size={15} />
            新建知识
          </button>
        </div>
      </header>
      <div className="ow-layout">
        <nav className="ow-nav" aria-label="本体工作台导航">
          <div className="ow-section-label">知识目录</div>
          {collections.map(([id, label, Icon]) => (
            <button
              key={id}
              className={(mode === 'directory' || mode === 'relations') && collection === id ? 'active' : ''}
              onClick={() =>
                navigate(() => {
                  setMode(id === 'relations' ? 'relations' : 'directory');
                  setCollection(id);
                  setQuery('');
                  setCatalogLimit(CATALOG_PAGE);
                })
              }
            >
              <Icon size={15} />
              {label}
            </button>
          ))}
          <div className="ow-section-label">关系浏览</div>
          <button className={mode === 'graph' && !graphView ? 'active' : ''} onClick={() => switchGraph('')}>
            <GitBranch size={15} />
            全局图
          </button>
          <div className="ow-section-label ow-between">
            <span>领域视图</span>
            <button onClick={() => open('new-view')} aria-label="新建领域视图">
              <Plus size={15} />
            </button>
          </div>
          {data.views.map((v) => (
            <button
              key={v.id}
              className={mode === 'graph' && graphView === v.id ? 'active' : ''}
              onClick={() => switchGraph(v.id)}
            >
              <span className="ow-view-dot" />
              <span className="ow-view-name">{v.name}</span>
              <small>{v.members.length}</small>
            </button>
          ))}
          {!data.views.length && <p className="ow-muted ow-nav-note">点击 ＋，选择已有知识创建领域视图。</p>}
          <p className="ow-nav-foot">视图共用知识定义，保存后跨页面保留。</p>
        </nav>
        <div className="ow-workspace">
          {error && (
            <div className="ow-error" role="alert">
              {error}
            </div>
          )}
          {data.warnings.length > 0 && (
            <details className="ow-warnings">
              <summary>数据来源提示（{data.warnings.length}）</summary>
              {data.warnings.map((warning, i) => (
                <p key={i}>{warning}</p>
              ))}
            </details>
          )}
          {loading && !data.items.length ? (
            <p className="ow-empty">正在读取已有知识…</p>
          ) : mode === 'relations' ? (
            <RelationDirectory
              data={data}
              query={query}
              onQuery={setQuery}
              onDetail={setEdge}
              onCreate={() => open('relation')}
              onGraph={(relation) => {
                switchGraph('');
                setGraphFocus(relation.source);
                setEdge(relation);
              }}
            />
          ) : mode === 'graph' ? (
            <section className="ow-graph-workspace">
              <div className="ow-between">
                <div>
                  <small>知识关系图</small>
                  <h2>{currentView?.name || '全局知识图'}</h2>
                </div>
                <button onClick={() => open('relation')} disabled={data.items.length < 2}>
                  <Plus size={14} />
                  建立关系
                </button>
              </div>
              <div className="ow-graph-tools">
                <div className="ow-switch">
                  <button className={!graphView ? 'active' : ''} onClick={() => switchGraph('')}>
                    全局图
                  </button>
                  <button
                    className={graphView ? 'active' : ''}
                    disabled={!data.views.length}
                    onClick={() => switchGraph(graphView || data.views[0]?.id || '')}
                  >
                    领域视图
                  </button>
                </div>
                {graphView && (
                  <>
                    <select aria-label="选择领域视图" value={graphView} onChange={(e) => switchGraph(e.target.value)}>
                      {data.views.map((v) => (
                        <option key={v.id} value={v.id}>
                          {v.name}
                        </option>
                      ))}
                    </select>
                    <button onClick={() => open('edit-view')}>调整包含的知识</button>
                    <button
                      disabled={busy}
                      onClick={() => {
                        if (currentView && window.confirm('移除此领域视图？知识与关系会保留。'))
                          perform({ action: 'remove-view', id: currentView.id, revision: currentView.revision });
                      }}
                    >
                      移除视图
                    </button>
                  </>
                )}
                <div className="ow-grow" />
                <button onClick={() => open('save-view')}>另存领域视图</button>
                {currentView && Object.keys(positions).length > 0 && (
                  <button
                    disabled={busy}
                    onClick={() => perform({ action: 'save-view', ...currentView, positions: viewPositions })}
                  >
                    保存布局
                  </button>
                )}
              </div>
              <div className="ow-graph-tools">
                <label className="ow-search">
                  <Search size={14} />
                  <input
                    aria-label="搜索图中知识"
                    value={graphQuery}
                    placeholder="在当前范围搜索…"
                    onChange={(e) => setGraphQuery(e.target.value)}
                  />
                </label>
                <select aria-label="图知识类型" value={graphKind} onChange={(e) => setGraphKind(e.target.value)}>
                  <option value="">全部类型</option>
                  {Object.entries(knowledgeKinds).map(([k, v]) => (
                    <option key={k} value={k}>
                      {v}
                    </option>
                  ))}
                </select>
                <span className="ow-muted">
                  显示 {graph.items.length} 项 · {graph.edges.length} 条关系
                  {shownPhysical.tables.length > 0 && ` · 绑定 ${shownPhysical.tables.length} 张数据表`}
                </span>
                {physical.tables.length > 0 && (
                  <button aria-pressed={showPhysical} onClick={() => setShowPhysical((value) => !value)}>
                    {showPhysical ? '隐藏数据表' : '显示数据表'}
                  </button>
                )}
                {(graphQuery || graphKind) && (
                  <button
                    onClick={() => {
                      setGraphQuery('');
                      setGraphKind('');
                    }}
                  >
                    清除筛选
                  </button>
                )}
              </div>
              {currentView?.unavailable_count ? (
                <p className="ow-notice">{currentView.unavailable_count} 项知识已失效或当前不可见，未在视图中展示。</p>
              ) : null}
              <p className="ow-muted ow-graph-hint">
                从节点右侧连接点拖到另一节点左侧，即可建立关系；点击节点查看信息，点击连线查看关系。
              </p>
              <p className="ow-muted ow-graph-legend">
                <span>
                  <i className="ow-line-manual" />
                  手动建立的关系
                </span>
                <span>
                  <i className="ow-line-derived" />
                  由知识定义产生的关系
                </span>
                <span>箭头由起点指向终点</span>
                <span>
                  <i className="ow-line-binding" />
                  知识绑定到数据表（虚线，不带箭头）
                </span>
              </p>
              <WorkbenchGraph
                key={graphView || 'global'}
                items={graph.items}
                edges={graph.edges}
                layout={layout}
                physical={shownPhysical}
                onSelect={setGraphFocus}
                onDismiss={() => setGraphFocus('')}
                onEdge={setEdge}
                focus={graphFocus}
                onConnect={(link) => {
                  if (!link.source || !link.target || link.source === link.target) return;
                  setConnection({ source: link.source, target: link.target });
                  setEditingEdge(undefined);
                  setDialog('relation');
                }}
                onPositions={(patch) => setPositions((p) => ({ ...p, ...patch }))}
                info={
                  graphFocus
                    ? (anchor) => (
                        <GraphNodeInfo
                          id={graphFocus}
                          data={data}
                          items={graph.items}
                          physical={shownPhysical}
                          anchor={anchor}
                          onClose={() => setGraphFocus('')}
                          onOpen={setGraphFocus}
                          onDirectory={select}
                        />
                      )
                    : undefined
                }
              />
            </section>
          ) : (
            <div className="ow-directory">
              <aside className="ow-catalog">
                <div className="ow-between">
                  <h2>{collections.find(([id]) => id === collection)?.[1]}</h2>
                  <small>{shown.length < rows.length ? `${shown.length} / ${rows.length}` : rows.length}</small>
                </div>
                <label className="ow-search">
                  <Search size={14} />
                  <input
                    aria-label="搜索知识"
                    value={query}
                    onChange={(e) => setQuery(e.target.value)}
                    placeholder="搜索名称或定义…"
                  />
                </label>
                <div className="ow-catalog-list">
                  {shown.map((n) => (
                    <button key={n.id} className={n.id === item?.id ? 'selected' : ''} onClick={() => select(n.id)}>
                      <WorkbenchKindIcon kind={n.kind} />
                      <span>
                        <strong>{n.label}</strong>
                        <small>
                          {knowledgeKinds[n.kind]} · {statusName(n)}
                        </small>
                      </span>
                    </button>
                  ))}
                  {shown.length < rows.length && (
                    <button
                      className="ow-catalog-more"
                      aria-label="显示更多知识"
                      onClick={() => setCatalogLimit((count) => count + CATALOG_PAGE)}
                    >
                      显示更多（还有 {rows.length - shown.length} 项）
                    </button>
                  )}
                  {!rows.length && <p className="ow-empty">暂无匹配知识，可新建或调整筛选。</p>}
                </div>
              </aside>
              <main className="ow-detail">
                {item ? (
                  <>
                    <div className="ow-between">
                      <span className="ow-muted">
                        {knowledgeKinds[item.kind]} / {item.label}
                      </span>
                      <span className="ow-badge">{statusName(item)}</span>
                    </div>
                    <div className="ow-detail-heading">
                      <button onClick={() => navigate(() => setInspect(true))}>检验使用</button>
                      <WorkbenchKindIcon kind={item.kind} />
                      <h2>{item.label}</h2>
                      <div className="ow-grow" />
                      <button onClick={() => open('relation')} disabled={data.items.length < 2}>
                        添加关系
                      </button>
                      {item.kind === 'metric' ? (
                        <button
                          onClick={() =>
                            navigate(() =>
                              window.dispatchEvent(new CustomEvent('jiuwen:nav', { detail: 'metrics-v2' })),
                            )
                          }
                        >
                          编辑指标
                        </button>
                      ) : ['published', 'outdated'].includes(item.details.status || '') &&
                        item.id.startsWith('knowledge:') ? (
                        <button disabled={busy} onClick={() => perform({ action: 'revise-knowledge', id: item.id })}>
                          新建修订
                        </button>
                      ) : (
                        <button onClick={() => open('edit')}>编辑定义</button>
                      )}
                      {item.id.startsWith('knowledge:') &&
                        ['candidate', 'approved'].includes(item.details.status || '') && (
                          <button
                            disabled={busy}
                            className="ow-primary"
                            onClick={() => perform({ action: 'enable-knowledge', id: item.id })}
                          >
                            启用知识
                          </button>
                        )}
                    </div>
                    <p className="ow-description">{item.description}</p>
                    <div className="ow-tabs">
                      {[
                        'overview',
                        ...(['entity', 'term'].includes(item.kind) ? ['properties'] : []),
                        'relations',
                        ...(item.kind === 'entity' ? ['datasource'] : []),
                        'evidence',
                        'history',
                      ].map((id) => (
                        <button
                          key={id}
                          className={tab === id ? 'active' : ''}
                          onClick={() => navigate(() => setTab(id))}
                        >
                          {
                            {
                              overview: '概览',
                              properties: item.kind === 'term' ? '补充实体结构' : '属性与映射',
                              relations: '关系',
                              datasource: '数据来源',
                              evidence: '来源依据',
                              history: '变更记录',
                            }[id]
                          }
                        </button>
                      ))}
                    </div>
                    {tab === 'properties' ? (
                      <EntityEditor
                        key={item.id + ':' + editorEpoch}
                        item={item}
                        data={data}
                        submit={mutate}
                        dirty={dirty}
                        onDirty={setDirty}
                        onProfile={setProperty}
                        request={editorRequest}
                      />
                    ) : tab === 'datasource' ? (
                      <section className="ow-card">
                        <h3>当前实体的数据来源</h3>
                        <p>
                          {data.tables.find((t) => t.id === entityOf(item).mapping.table_id)?.name || '尚未绑定数据表'}
                        </p>
                        <p>行粒度：{entityOf(item).mapping.grain || '尚未配置'}</p>
                        <p>
                          标识列：
                          {data.tables
                            .find((t) => t.id === entityOf(item).mapping.table_id)
                            ?.columns.find((c) => c.id === entityOf(item).mapping.identity_column_id)?.name ||
                            '尚未配置'}
                        </p>
                        <p>
                          映射状态：
                          {entityOf(item).mapping_status === 'current'
                            ? '当前有效'
                            : entityOf(item).mapping_status === 'stale'
                              ? '来源或结构已变化'
                              : '未绑定'}
                        </p>
                        <button
                          onClick={() => {
                            setTab('properties');
                            setEditorRequest({ mode: 'mapping', sequence: Date.now() });
                          }}
                        >
                          管理表列映射
                        </button>
                        {entityOf(item).derived ? (
                          <DerivedStructureNotice />
                        ) : (
                          <DataPreview
                            key={item.id + entityOf(item).revision}
                            workspace={workspace}
                            identity={item.id}
                          />
                        )}
                      </section>
                    ) : tab === 'history' ? (
                      <ChangeHistory key={item.id} workspace={workspace} identity={item.id} />
                    ) : tab === 'relations' ? (
                      <div className="ow-card">
                        {related.map((e) => (
                          <button key={e.id} className="ow-relation-row" onClick={() => setEdge(e)}>
                            <span>
                              {data.items.find((n) => n.id === e.source)?.label} → {e.label} →{' '}
                              {data.items.find((n) => n.id === e.target)?.label}
                            </span>
                            <small>查看详情</small>
                          </button>
                        ))}
                        {!related.length && (
                          <p className="ow-empty">尚未关联其他知识，可从已有知识中选择两端建立关系。</p>
                        )}
                      </div>
                    ) : tab === 'evidence' ? (
                      <section className="ow-card">
                        <h3>来源依据</h3>
                        <p>
                          {String(
                            item.details.source?.evidence_quote ||
                              item.details.source?.note ||
                              item.details.origin ||
                              '来自现有知识定义',
                          )}
                        </p>
                        <p className="ow-muted">{item.details.updated_at || ''}</p>
                      </section>
                    ) : (
                      <div className="ow-overview">
                        <section className="ow-card">
                          <h3>业务定义</h3>
                          <p>{item.description}</p>
                          {item.details.synonyms?.length ? <p>别名：{item.details.synonyms.join('、')}</p> : null}
                          {['rule', 'mapping'].includes(item.kind) && (
                            <>
                              <KnowledgeFacts facts={describeKnowledge(item, data)} />
                              <details>
                                <summary>查看原始定义</summary>
                                <pre>
                                  {JSON.stringify(
                                    { payload: item.details.payload || {}, scope: item.details.scope || {} },
                                    null,
                                    2,
                                  )}
                                </pre>
                              </details>
                            </>
                          )}
                          {item.kind === 'entity' && (
                            <>
                              <h3>实体结构</h3>
                              <p>
                                {entityOf(item).properties.length} 个属性 ·{' '}
                                {entityOf(item).mapping_status === 'current'
                                  ? '已绑定当前数据表'
                                  : entityOf(item).mapping_status === 'stale'
                                    ? '映射需更新'
                                    : '尚未绑定数据表'}
                              </p>
                              <button onClick={() => setTab('properties')}>查看属性与映射</button>
                            </>
                          )}
                          {item.kind === 'metric' && <MetricDefinition item={item} data={data} onOpen={select} />}
                        </section>
                        <section className="ow-card">
                          <h3>相关知识</h3>
                          <p>{related.length} 条已有关系</p>
                          <button
                            onClick={() => {
                              switchGraph('');
                              setGraphFocus(item.id);
                            }}
                          >
                            在全局图中查看
                          </button>
                        </section>
                      </div>
                    )}
                    {tab === 'overview' &&
                      item.kind === 'entity' &&
                      (entityOf(item).derived ? (
                        <DerivedStructureNotice />
                      ) : (
                        <DataPreview key={item.id + entityOf(item).revision} workspace={workspace} identity={item.id} />
                      ))}
                  </>
                ) : missingFocus ? (
                  <div className="ow-empty">
                    <h2>链接定位的知识不在当前草稿中</h2>
                    <p>它可能已被删除，或仅存在于历史版本的快照里。可从左侧目录选择其他知识，或到语义版本页查看其所在版本的内容。</p>
                  </div>
                ) : (
                  <div className="ow-empty">
                    <h2>从已有知识开始建模</h2>
                    <p>派生或文档抽取的知识将在这里展示，也可以手动新建。</p>
                    <button onClick={() => open('new')}>新建知识</button>
                  </div>
                )}
              </main>
            </div>
          )}
        </div>
      </div>
      {dialog === 'new' && <KnowledgeDialog data={data} submit={mutate} onClose={() => setDialog('')} />}
      {publishOpen && (
        <PublishDialog
          data={data}
          workspace={workspace}
          onClose={() => setPublishOpen(false)}
          onPublished={onPublished}
        />
      )}
      {dialog === 'edit' && item && (
        <KnowledgeDialog data={data} item={item} submit={mutate} onClose={() => setDialog('')} />
      )}
      {dialog === 'relation' && (
        <RelationDialog
          data={data}
          initial={connection?.source || selected}
          initialTarget={connection?.target}
          edge={editingEdge}
          submit={mutate}
          onClose={() => setDialog('')}
        />
      )}
      {['new-view', 'save-view', 'edit-view'].includes(dialog) && (
        <ViewDialog
          data={data}
          view={dialog === 'edit-view' ? currentView : undefined}
          initialMembers={dialog === 'save-view' ? graph.items.map((n) => n.id) : []}
          positions={dialog === 'new-view' ? {} : viewPositions}
          submit={mutate}
          onClose={() => setDialog('')}
        />
      )}
      {property && item && (
        <PropertyProfile
          key={property.id}
          property={property}
          entity={entityOf(item)}
          workspace={workspace}
          onClose={() => setProperty(null)}
          onEdit={() => {
            setEditorRequest({ mode: 'property', property, sequence: Date.now() });
            setProperty(null);
            setTab('properties');
          }}
          onMapping={() => {
            setEditorRequest({ mode: 'mapping', sequence: Date.now() });
            setProperty(null);
            setTab('properties');
          }}
        />
      )}
      {inspect && item && (
        <UsageInspector
          workspace={workspace}
          initial={`${item.label}涉及哪些知识和数据字段？`}
          onClose={() => setInspect(false)}
        />
      )}
      {showHistory && (
        <div className="ow-overlay">
          <section className="ow-dialog" role="dialog" aria-modal="true" aria-label="工作台修改记录">
            <header>
              <h2>工作台修改记录</h2>
              <button onClick={() => setShowHistory(false)} aria-label="关闭修改记录">
                <X size={17} />
              </button>
            </header>
            <div className="ow-dialog-body">
              <ChangeHistory workspace={workspace} names={knowledgeNames} embedded />
            </div>
          </section>
        </div>
      )}
      {edge && (
        <div className="ow-overlay">
          <section className="ow-dialog" role="dialog" aria-modal="true" aria-label="关系详情">
            <header>
              <h2>{edge.label}</h2>
              <button onClick={() => setEdge(null)} aria-label="关闭关系详情">
                <X size={17} />
              </button>
            </header>
            <div className="ow-dialog-body">
              <p>
                {data.items.find((n) => n.id === edge.source)?.label} →{' '}
                {data.items.find((n) => n.id === edge.target)?.label}
              </p>
              <p>关系类型：{data.relation_types?.[edge.relation_type || '']?.label || '已有定义关系'}</p>
              <p>基数：{edge.cardinality || '未指定'}</p>
              <h3>来源依据</h3>
              <p>{edge.basis}</p>
              {edge.implementation?.pairs?.length ? (
                <section className="ow-card">
                  <h3>数据实现 / 关联设置</h3>
                  <p>
                    {edge.implementation_status === 'stale'
                      ? '来源或映射已变化，需重新配置'
                      : '已配置字段对应，尚不自动生成执行关联'}
                  </p>
                  {edge.implementation.pairs.map((pair, i) => (
                    <p key={i}>
                      <code>{pair.left}</code> → <code>{pair.right}</code>
                    </p>
                  ))}
                  <p>{edge.implementation.evidence}</p>
                </section>
              ) : null}
              {!edge.editable && (
                <button
                  onClick={() => {
                    const target = data.items.find((n) => n.id === edge.source);
                    setEdge(null);
                    if (target?.kind === 'metric')
                      window.dispatchEvent(new CustomEvent('jiuwen:nav', { detail: 'metrics-v2' }));
                    else select(edge.source);
                  }}
                >
                  查看所属定义
                </button>
              )}
              <h3>使用方式</h3>
              <p>{edge.consumption}</p>
              {edge.editable && (
                <button
                  onClick={() => {
                    setEditingEdge(edge);
                    setEdge(null);
                    setDialog('relation');
                  }}
                >
                  编辑关系
                </button>
              )}
              {edge.editable && (
                <button
                  disabled={busy}
                  onClick={() => {
                    if (window.confirm('移除此手动关系？两端知识会保留。'))
                      perform({ action: 'remove-relation', id: edge.id, revision: edge.revision });
                  }}
                >
                  移除关系
                </button>
              )}
            </div>
          </section>
        </div>
      )}
    </div>
  );
}
