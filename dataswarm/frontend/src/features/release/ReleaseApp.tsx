// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
/**
 * 语义版本页（第 7 页）：版本台账 + 版本图预览 + 导入导出任务。
 *
 * 只浏览不发布：发布入口全产品唯一在本体工作台（Q10 拍板）。本页负责选择生效版本：
 * 选中版本后可「设为生效版本」，只移动工作空间的 active 指针（新任务生效，已开着的任务不变）。
 * 版本图复用本体工作台的渲染组件——业务内容严格来自 Release 分节、物理底座读当前快照，幽灵表断端可视化，
 * 无法绑定的版本红条提示且断边仍可读（诊断）。导入导出是跨空间异步任务，留在本页。
 */
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { ArrowRight, Download, RefreshCw, Upload } from 'lucide-react';
import { useDatasourceWorkspaceStore } from '../../stores/datasourceWorkspaceStore';
import { EMPTY_PHYSICAL_LAYER, businessGraph, graphPositions, physicalLayer } from '../semanticBrowser/workbenchModel';
import { openSemanticPage } from '../semanticBrowser/routes';
import { WorkbenchGraph } from '../semanticBrowser/WorkbenchGraph';
import { GraphNodeInfo } from '../semanticBrowser/WorkbenchInspect';
import type { BusinessEdge } from '../semanticBrowser/workbenchApi';
import { confirmDialog, toast } from '../_shared/ui/Feedback';
import {
  activateRelease,
  bindRelease,
  artifactDownloadUrl,
  clearReleaseActive,
  createImportTask,
  exportRelease,
  fetchReleaseGraph,
  fetchReleases,
  fetchWorkingCopy,
  finalizeTask,
  getArtifact,
  pollTask,
  uploadTaskPackage,
  type ArtifactView,
  type PackageManifest,
  type ReleaseGraphData,
  type ReleaseRow,
  type TaskView,
  type WorkingCopySummary,
} from './api';
import { formatBytes, groupedCounts, isExpiredAt, netDiff, shortReleaseId, shortTimestamp } from './releaseModel';
import '../semanticBrowser/semanticBrowser.css';
import '../semanticBrowser/workbench.css';
import './release.css';

type ExportPhase = 'idle' | 'exporting' | 'polling' | 'done';
interface ExportState {
  phase: ExportPhase;
  taskId: string;
  artifact?: ArtifactView;
  error?: string;
}

type ImportPhase = 'idle' | 'uploading' | 'awaiting-confirm' | 'importing' | 'done' | 'error';
interface ImportState {
  phase: ImportPhase;
  taskId?: string;
  manifest?: PackageManifest | null;
  importedReleaseId?: string;
  error?: string;
}

export function ReleasesApp() {
  const currentWorkspace = useDatasourceWorkspaceStore((state) => state.currentWorkspaceId);
  const [route] = useState(() => new URLSearchParams(window.location.search));
  const workspace = route.get('workspace_id') || currentWorkspace || '';
  const requestedRelease = route.get('release') || '';

  const [releases, setReleases] = useState<ReleaseRow[]>([]);
  const [workingCopy, setWorkingCopy] = useState<WorkingCopySummary | null>(null);
  const [listError, setListError] = useState('');
  const [listLoading, setListLoading] = useState(true);
  const [refresh, setRefresh] = useState(0);
  const [selectedId, setSelectedId] = useState('');
  const [loadedGraph, setGraph] = useState<ReleaseGraphData | null>(null);
  const graph = loadedGraph?.release_id === selectedId && loadedGraph.workspace_id === workspace ? loadedGraph : null;
  const counts = useMemo(() => graph && groupedCounts(graph), [graph]);
  const [graphError, setGraphError] = useState('');
  const [graphLoading, setGraphLoading] = useState(false);
  const [graphView, setGraphView] = useState('');
  const [graphFocus, setGraphFocus] = useState('');
  const [edge, setEdge] = useState<BusinessEdge | null>(null);

  useEffect(() => {
    const controller = new AbortController();
    setListLoading(true);
    setListError('');
    void Promise.all([fetchReleases(workspace, controller.signal), fetchWorkingCopy(workspace, controller.signal)])
      .then(([rows, summary]) => {
        if (controller.signal.aborted) return;
        setReleases(rows);
        setWorkingCopy(summary);
      })
      .catch((reason: Error) => {
        if (!controller.signal.aborted) setListError(reason.message);
      })
      .finally(() => {
        if (!controller.signal.aborted) setListLoading(false);
      });
    return () => controller.abort();
  }, [workspace, refresh]);

  const activeRelease = releases.find((row) => row.is_active) || null;
  useEffect(() => {
    if (!releases.length) {
      setSelectedId('');
      return;
    }
    setSelectedId((current) => {
      if (current && releases.some((row) => row.release_id === current)) return current;
      if (requestedRelease && releases.some((row) => row.release_id === requestedRelease)) return requestedRelease;
      return activeRelease?.release_id || releases[0].release_id;
    });
  }, [releases, requestedRelease, activeRelease]);

  useEffect(() => {
    if (!workspace || !selectedId) {
      setGraph(null);
      setGraphError('');
      return;
    }
    const controller = new AbortController();
    setGraph(null);
    setEdge(null);
    setGraphLoading(true);
    setGraphError('');
    void fetchReleaseGraph(workspace, selectedId, controller.signal)
      .then((result) => {
        if (controller.signal.aborted) return;
        setGraph(result);
        setGraphView('');
        setGraphFocus('');
      })
      .catch((reason: Error) => {
        if (!controller.signal.aborted) setGraphError(reason.message);
      })
      .finally(() => {
        if (!controller.signal.aborted) setGraphLoading(false);
      });
    return () => controller.abort();
  }, [workspace, selectedId, refresh]);

  const selected = releases.find((row) => row.release_id === selectedId) || null;
  const pendingDiff = useMemo(
    () =>
      workingCopy && activeRelease && Object.keys(workingCopy.asset_counts).length
        ? netDiff(workingCopy.asset_counts, activeRelease.asset_counts)
        : null,
    [workingCopy, activeRelease],
  );
  const onImported = useCallback((releaseId: string) => {
    setRefresh((count) => count + 1);
    setSelectedId(releaseId);
  }, []);
  const [activating, setActivating] = useState(false);
  const [binding, setBinding] = useState(false);
  const [clearing, setClearing] = useState(false);
  // 设为生效版本只移动工作空间的 active 指针：新开的任务使用新版本，已经开着的任务不受影响
  const onActivate = async () => {
    if (!selected) return;
    const target = selected;
    const confirmed = await confirmDialog({
      title: `将 ${shortReleaseId(target.release_id)} 设为生效版本？`,
      message: '新开的任务将使用这个版本；已经开着的任务继续使用原来的版本。',
      confirmText: '设为生效版本',
    });
    if (!confirmed) return;
    setActivating(true);
    try {
      await activateRelease(workspace, target.release_id);
      toast.success(`已将 ${shortReleaseId(target.release_id)} 设为生效版本`);
      setRefresh((count) => count + 1);
    } catch (reason) {
      toast.error(reason instanceof Error && reason.message ? reason.message : '设为生效版本失败');
    } finally {
      setActivating(false);
    }
  };
  const onBind = async () => {
    if (!selected) return;
    setBinding(true);
    try {
      const result = await bindRelease(workspace, selected.release_id);
      setRefresh((count) => count + 1);
      if (result.status === 'ready') toast.success('版本已重新绑定');
      else toast.error(`仍无法绑定：${result.reason_detail}`);
    } catch (reason) {
      toast.error(reason instanceof Error && reason.message ? reason.message : '重新绑定失败');
    } finally {
      setBinding(false);
    }
  };
  // 清空生效版本（F_44）：active 指针回到空，新开的任务不再自动绑定版本；
  // 未绑定的对话按当前草稿的实时语义消费，已经绑定版本的任务不受影响
  const onClear = async () => {
    const confirmed = await confirmDialog({
      title: '清空生效版本？',
      message: '新开的任务将不再自动绑定版本：对话时直接使用当前草稿的实时语义；已经绑定版本的任务不受影响。',
      confirmText: '清空生效版本',
    });
    if (!confirmed) return;
    setClearing(true);
    try {
      await clearReleaseActive(workspace);
      toast.success('已清空生效版本，新任务默认使用实时草稿');
      setRefresh((count) => count + 1);
    } catch (reason) {
      toast.error(reason instanceof Error && reason.message ? reason.message : '清空生效版本失败');
    } finally {
      setClearing(false);
    }
  };

  return (
    <div className="ow-app rl-app" aria-busy={listLoading}>
      <header className="ow-topbar">
        <div>
          <small>版本与发布</small>
          <h1>语义版本</h1>
        </div>
        <div className="rl-summary">
          {activeRelease ? (
            <span>当前选择：{shortReleaseId(activeRelease.release_id)}{activeRelease.status === 'unbound' && '（无法绑定）'}</span>
          ) : !listLoading && (
            <span>{releases.length ? '未设置生效版本' : '尚未发布过版本'}</span>
          )}
          {workingCopy?.last_modified && <span>草稿更新于 {shortTimestamp(workingCopy.last_modified, true)}</span>}
          {pendingDiff !== null && pendingDiff !== 0 && (
            <span>未发布变更 {pendingDiff > 0 ? `+${pendingDiff}` : pendingDiff}</span>
          )}
        </div>
        <div className="ow-actions">
          <button
            className="rl-refresh"
            onClick={() => setRefresh((count) => count + 1)}
            disabled={listLoading}
            aria-label="刷新版本台账"
            title="刷新版本台账"
          >
            <RefreshCw size={16} />
          </button>
          <button className="rl-workbench" onClick={() => openSemanticPage('semantic-browser', '', workspace)}>
            前往工作台 <ArrowRight size={15} />
          </button>
        </div>
      </header>
      <div className="ow-layout">
        <nav className="ow-nav rl-versions" aria-label="版本列表">
          <div className="ow-section-label">版本列表 <span>{releases.length}</span></div>
          {releases.map((row) => (
            <button
              key={row.release_id}
              className={row.release_id === selectedId ? 'active' : ''}
              aria-current={row.release_id === selectedId ? 'true' : undefined}
              onClick={() => setSelectedId(row.release_id)}
              title={row.release_id}
            >
              <strong>{row.release_id}</strong>
              <small>{shortTimestamp(row.created_at, true)}</small>
              {row.is_active && <span className="ow-badge rl-badge-active">{row.status === 'ready' ? '生效' : '已选'}</span>}
              {(row.binding_status === 'unbound' || row.status === 'unbound') && <span className="ow-badge rl-badge-invalid">无法绑定</span>}
            </button>
          ))}
          {!releases.length && !listLoading && <p className="ow-nav-note">还没有发布过版本。</p>}
          <p className="ow-nav-foot">在本体工作台发布新版本，在这里选择生效版本。</p>
        </nav>
        <div className="ow-workspace rl-main">
          {listError && (
            <div className="ow-error" role="alert">
              {listError}
            </div>
          )}
          {listLoading && !releases.length ? (
            <p className="ow-empty">正在读取版本台账…</p>
          ) : !releases.length ? (
            <div className="ow-empty">
              <h2>还没有发布过版本</h2>
              <p>在本体工作台完成建模后，从工具栏的「发布新版本」发布第一个版本。</p>
              <TransferActions workspace={workspace} releaseId="" onImported={onImported} />
            </div>
          ) : selected ? (
            <>
              <section className="ow-card rl-version-bar">
                <div className="rl-heading">
                  <h2>Release 详情</h2>
                  {selected.is_active && <span className="ow-badge rl-badge-active">{selected.status === 'ready' ? '生效版本' : '已选版本'}</span>}
                  {(selected.binding_status === 'unbound' || selected.status === 'unbound') && <span className="ow-badge rl-badge-invalid">无法绑定</span>}
                  <TransferActions
                    key={selected.release_id}
                    workspace={workspace}
                    releaseId={selected.release_id}
                    onImported={onImported}
                  />
                </div>
                <dl className="rl-meta">
                  <div><dt>编号</dt><dd>{selected.release_id}</dd></div>
                  <div><dt>包大小</dt><dd>{formatBytes(selected.content_bytes)}</dd></div>
                  <div><dt>安装时间</dt><dd>{shortTimestamp(selected.created_at, true)}</dd></div>
                  <div><dt>操作人</dt><dd>{selected.created_by || '—'}</dd></div>
                  <div>
                    <dt>绑定状态</dt>
                    <dd>{selected.status === 'ready' ? '已绑定' : '无法绑定'}</dd>
                  </div>
                </dl>
                <div className="rl-chips" aria-live="polite">
                  {counts ? counts.map((entry) => (
                    <span key={entry.group} className={`rl-chip rl-chip-${entry.group}`}>
                      <i className="rl-chip-dot" />
                      <span>{entry.label}</span>
                      <strong>{entry.count}</strong>
                    </span>
                  )) : <span className="ow-muted">{graphError ? '知识统计暂不可用' : '正在读取知识统计…'}</span>}
                </div>
                {(selected.binding_status === 'unbound' || selected.status === 'unbound') ? (
                  <div className="rl-invalid-banner" role="alert">
                    <p>该版本当前无法绑定：{selected.binding_reason_detail || '目标 Workspace 的物理引用不可用'}</p>
                    <button className="ow-primary" disabled={binding} onClick={() => void onBind()}>
                      {binding ? '正在重新绑定…' : '重新绑定'}
                    </button>
                    {selected.is_active && (
                      <button className="rl-clear" disabled={clearing || binding} onClick={() => void onClear()}>
                        {clearing ? '正在清空…' : '清空生效版本'}
                      </button>
                    )}
                  </div>
                ) : (
                  <div className="rl-version-actions">
                    <span>
                      {selected.is_active
                        ? '新任务默认使用此版本。清空后，新任务将使用实时草稿。'
                        : '设为生效版本后，仅新任务使用此版本，已有任务不受影响。'}
                    </span>
                    {selected.is_active ? (
                      <button className="rl-clear" disabled={clearing} onClick={() => void onClear()}>
                        {clearing ? '正在清空…' : '清空生效版本'}
                      </button>
                    ) : (
                      <button className="ow-primary" disabled={activating} onClick={() => void onActivate()}>
                        {activating ? '正在切换…' : '设为生效版本'}
                      </button>
                    )}
                  </div>
                )}
              </section>
              <ReleaseGraphPanel
                graph={graph}
                loading={graphLoading}
                error={graphError}
                graphView={graphView}
                graphFocus={graphFocus}
                workspace={workspace}
                onSelectView={setGraphView}
                onSelect={setGraphFocus}
                onDismiss={() => setGraphFocus('')}
                onEdge={setEdge}
              />
            </>
          ) : null}
        </div>
      </div>
      {edge && (
        <div className="ow-overlay">
          <section className="ow-dialog" role="dialog" aria-modal="true" aria-label="关系详情">
            <header>
              <h2>{edge.label}</h2>
              <button onClick={() => setEdge(null)} aria-label="关闭关系详情">
                ✕
              </button>
            </header>
            <div className="ow-dialog-body">
              <p>
                {graph?.items.find((item) => item.id === edge.source)?.label} →{' '}
                {graph?.items.find((item) => item.id === edge.target)?.label}
              </p>
              {graph?.relation_types?.[edge.relation_type || ''] && (
                <p>关系类型：{graph.relation_types[edge.relation_type || ''].label}</p>
              )}
              <p>基数：{edge.cardinality || '未指定'}</p>
              <h3>来源依据</h3>
              <p>{edge.basis}</p>
              {edge.implementation?.pairs?.length ? (
                <section className="ow-card">
                  <h3>数据实现 / 关联设置</h3>
                  <p>{edge.implementation_status === 'stale' ? '来源或映射已变化，需重新配置' : '已配置字段对应'}</p>
                  {edge.implementation.pairs.map((pair, index) => (
                    <p key={index}>
                      <code>{pair.left}</code> → <code>{pair.right}</code>
                    </p>
                  ))}
                </section>
              ) : null}
              <p className="ow-muted">版本图只读：关系属于不可变的 Release 内容。</p>
            </div>
          </section>
        </div>
      )}
    </div>
  );
}

/** 版本图预览：复用本体工作台的渲染组件，只读（不连线、不保存布局）。 */
function ReleaseGraphPanel({
  graph,
  loading,
  error,
  graphView,
  graphFocus,
  workspace,
  onSelectView,
  onSelect,
  onDismiss,
  onEdge,
}: {
  graph: ReleaseGraphData | null;
  loading: boolean;
  error: string;
  graphView: string;
  graphFocus: string;
  workspace: string;
  onSelectView: (viewId: string) => void;
  onSelect: (id: string) => void;
  onDismiss: () => void;
  onEdge: (edge: BusinessEdge) => void;
}) {
  const view = graph?.views.find((entry) => entry.id === graphView);
  const sub = useMemo(
    () => (graph ? businessGraph(graph, graphView, '', '') : null),
    [graph, graphView],
  );
  const physical = useMemo(
    () => (sub && graph ? physicalLayer(sub.items, graph) : EMPTY_PHYSICAL_LAYER),
    [sub, graph],
  );
  const layout = useMemo(
    () =>
      sub
        ? graphPositions(sub.items, sub.items.map((item) => item.id), view?.positions || {}, {})
        : {},
    [sub, view],
  );
  if (loading && !graph) return <p className="ow-empty">正在读取版本图…</p>;
  if (error && !graph) return <p className="ow-empty">{error}</p>;
  if (!graph || !sub) return <p className="ow-empty">暂无版本图数据。</p>;
  return (
    <section className="ow-graph-workspace">
      <div className="rl-graph-head">
        <h2>{view?.name || '全局知识图'}</h2>
        <div className="ow-switch">
          <button className={!graphView ? 'active' : ''} aria-pressed={!graphView} onClick={() => onSelectView('')}>
            全局图
          </button>
          <button
            className={graphView ? 'active' : ''}
            aria-pressed={!!graphView}
            disabled={!graph.views.length}
            onClick={() => onSelectView(graphView || graph.views[0]?.id || '')}
          >
            领域视图
          </button>
        </div>
        {graphView && (
          <select aria-label="选择领域视图" value={graphView} onChange={(event) => onSelectView(event.target.value)}>
            {graph.views.map((entry) => (
              <option key={entry.id} value={entry.id}>
                {entry.name}
              </option>
            ))}
          </select>
        )}
        <span className="rl-graph-hint">
          显示 {sub.items.length} 项 · {sub.edges.length} 条关系
          {physical.tables.length > 0 && ` · 绑定 ${physical.tables.length} 张数据表`}
        </span>
      </div>
      {graph.warnings.length > 0 && (
        <details className="ow-warnings">
          <summary>提示（{graph.warnings.length}）</summary>
          {graph.warnings.map((warning, index) => (
            <p key={index}>{warning}</p>
          ))}
        </details>
      )}
      <WorkbenchGraph
        key={`${graph.release_id}:${graphView}`}
        items={sub.items}
        edges={sub.edges}
        layout={layout}
        physical={physical}
        onSelect={onSelect}
        onDismiss={onDismiss}
        onEdge={onEdge}
        focus={graphFocus}
        onConnect={() => undefined}
        onPositions={() => undefined}
        info={
          graphFocus
            ? (anchor) => (
                <GraphNodeInfo
                  id={graphFocus}
                  data={graph}
                  items={sub.items}
                  physical={physical}
                  anchor={anchor}
                  onClose={onDismiss}
                  onOpen={onSelect}
                  onDirectory={(id) => openSemanticPage('semantic-browser', id, workspace)}
                />
              )
            : undefined
        }
      />
      <p className="ow-graph-legend">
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
        <span>知识来自所选版本，数据表来自当前快照</span>
      </p>
    </section>
  );
}

/** 导出/导入：一行两个按钮 + 轻量内联流程（2026-12-28 预览定稿）。
 * 导出按钮旁内联出现下载链接（凭证到期时置灰提示重新导出）；导入点选 ZIP 包后在
 * 按钮行下方展开 manifest 确认条，确认后轮询任务直至导入完成（不切生效指针）。 */
function TransferActions({
  workspace,
  releaseId,
  onImported,
}: {
  workspace: string;
  releaseId: string;
  onImported: (releaseId: string) => void;
}) {
  const [exportState, setExportState] = useState<ExportState>({ phase: 'idle', taskId: '' });
  const [importState, setImportState] = useState<ImportState>({ phase: 'idle' });
  const fileInput = useRef<HTMLInputElement>(null);

  const startExport = async () => {
    setExportState({ phase: 'exporting', taskId: '' });
    try {
      const created = await exportRelease(workspace, releaseId);
      setExportState({ phase: 'polling', taskId: created.task_id });
      const done = await pollTask(created.task_id);
      const ok = done.status === 'succeeded';
      const message = done.error?.message || `导出任务${done.status}`;
      if (!ok) throw new Error(message);
      const artifactId = done.result_kind === 'artifact' ? String(done.result_ref || '') : '';
      const artifact = await getArtifact(artifactId);
      setExportState({ phase: 'done', taskId: created.task_id, artifact });
    } catch (reason: unknown) {
      setExportState({ phase: 'idle', taskId: '', error: reason instanceof Error ? reason.message : String(reason) });
    }
  };

  const pickImport = async (file: File) => {
    setImportState({ phase: 'uploading' });
    try {
      const bytes = new Uint8Array(await file.arrayBuffer());
      const created = await createImportTask(workspace, file.size);
      const uploaded = await uploadTaskPackage(created.task.task_id, created.upload.token, bytes);
      setImportState({ phase: 'awaiting-confirm', taskId: created.task.task_id, manifest: uploaded.package_manifest });
    } catch (reason: unknown) {
      setImportState({ phase: 'error', error: reason instanceof Error ? reason.message : String(reason) });
    }
  };

  const confirmImport = async () => {
    const current = importState;
    const taskId = current.taskId || '';
    if (!taskId) return;
    setImportState({ ...current, phase: 'importing' });
    try {
      await finalizeTask(taskId);
      const done: TaskView = await pollTask(taskId);
      const ok = done.status === 'succeeded';
      const message = done.error?.message || `导入任务${done.status}`;
      if (!ok) throw new Error(message);
      const imported = done.result_kind === 'release' ? String(done.result_ref || '') : '';
      setImportState({ phase: 'done', importedReleaseId: imported });
      toast.success(`导入完成：${shortReleaseId(imported)} 已安装，未切换生效版本`);
      onImported(imported);
    } catch (reason: unknown) {
      const detail = reason instanceof Error ? reason.message : String(reason);
      setImportState({ ...current, phase: 'error', error: `${detail}（修正后须新建导入任务）` });
    }
  };

  const exportBusy = exportState.phase === 'exporting' || exportState.phase === 'polling';
  const artifact = exportState.artifact;
  const expired = artifact ? isExpiredAt(artifact.download.expires_at) : false;
  const manifest = importState.manifest;
  const importActive = importState.phase === 'awaiting-confirm' || importState.phase === 'importing';
  const importBusy = importState.phase === 'uploading' || importState.phase === 'importing';
  return (
    <section className="rl-transfer">
      <div className="rl-actions">
        {releaseId && (
          <button disabled={exportBusy} onClick={() => void startExport()}>
            <Download size={15} />
            {exportBusy
              ? exportState.phase === 'exporting' ? '创建导出任务…' : '正在打包…'
              : artifact ? '重新导出' : '导出版本'}
          </button>
        )}
        <button disabled={importBusy} onClick={() => fileInput.current?.click()}>
          <Upload size={15} /> 导入版本
        </button>
        <input
          ref={fileInput}
          type="file"
          accept=".zip,application/zip"
          hidden
          onChange={(event) => {
            const file = event.target.files?.[0];
            event.target.value = '';
            if (file) void pickImport(file);
          }}
        />
        {importState.phase === 'uploading' && (
          <span className="rl-action-status">正在上传 ZIP 并读取 manifest…</span>
        )}
        {artifact && !expired && (
          <a
            className="rl-action-link"
            href={artifactDownloadUrl(artifact.artifact_id, artifact.download.token)}
            download={`release-${artifact.artifact_id}.zip`}
          >
            下载 ZIP · {formatBytes(artifact.size_bytes)}
          </a>
        )}
        {artifact && expired && <span className="rl-action-status">下载凭证已过期，请重新导出</span>}
        {exportState.error && (
          <span className="rl-action-error" role="alert">
            {exportState.error}
          </span>
        )}
      </div>
      {importActive && (
        <div className="rl-import-panel">
          <div className="rl-import-row">
            <span className="rl-import-item">
              <small>来源版本</small>
              <code>{manifest?.release_id ? shortReleaseId(manifest.release_id) : '—'}</code>
            </span>
            <span className="rl-import-item">
              <small>内容摘要</small>
              <code>{manifest?.content_digest ? shortReleaseId(manifest.content_digest) : '—'}</code>
            </span>
            <span className="rl-import-item">
              <small>包格式</small>
              <code>{manifest ? `${manifest.package_kind} v${manifest.format_version}` : '—'}</code>
            </span>
          </div>
          {!manifest && <span className="rl-action-status">包内 manifest 不可读，严格校验将在确认导入时执行。</span>}
          <div className="rl-import-ops">
            <button className="ow-primary" disabled={importBusy} onClick={() => void confirmImport()}>
              {importState.phase === 'importing' ? '正在导入…' : '确认导入'}
            </button>
            <span className="rl-action-status">导入仅安装并尝试绑定，不切换生效版本</span>
          </div>
        </div>
      )}
      {importState.phase === 'done' && (
        <span className="rl-action-status">
          已导入 {shortReleaseId(importState.importedReleaseId || '')}；绑定就绪后可设为生效版本。
        </span>
      )}
      {importState.error && (
        <span className="rl-action-error" role="alert">
          {importState.error}
        </span>
      )}
    </section>
  );
}