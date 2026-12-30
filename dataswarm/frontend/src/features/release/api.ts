// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
/**
 * 语义版本（Release）页与工作台发布入口的接口层。
 *
 * 发布走「干跑校验 → 确认 → 幂等发布」；导入导出是异步任务（创建 → 上传/等待 → 查询状态）。
 * 版本图的业务内容严格来自 Release 分节、物理底座读当前快照：渲染复用本体工作台的组件，
 * 这里只取数据与任务状态，不做推导。
 */
import { engineRequest, fetchAllPages } from '../../utils/engineApi';
import { toDataApiUrl } from '../../utils/dataEngineUrl';
import type { BusinessEdge, BusinessItem, BusinessView, PhysicalTable } from '../semanticBrowser/workbenchApi';

export interface AssetCounts {
  [section: string]: number;
}

export interface ReleaseRow {
  release_id: string;
  workspace_id: string;
  content_digest: string;
  status: 'ready' | 'unbound';
  binding_status?: 'ready' | 'unbound';
  binding_reason_code?: string;
  binding_reason_detail?: string;
  is_active: boolean;
  asset_counts: AssetCounts;
  content_bytes: number;
  created_by: string;
  created_at: string;
}

export interface WorkingCopySummary {
  workspace_id: string;
  asset_counts: AssetCounts;
  last_modified: string;
  active_release_id: string | null;
}

export interface ValidateResult {
  workspace_id: string;
  ok: boolean;
  issues: string[];
  asset_counts: AssetCounts;
}

/** 版本图的表条目：物理表之外还有引用缺失的幽灵表（`missing`，断端可视化）。 */
export type GraphTable = PhysicalTable & { missing?: boolean };

/** 版本图视图：与本体工作台的 WorkbenchData 同形，可直接复用渲染组件。 */
export interface ReleaseGraphData {
  release_id: string;
  workspace_id: string;
  status: 'ready' | 'unbound';
  binding_reason_detail: string;
  content_digest: string;
  items: BusinessItem[];
  edges: BusinessEdge[];
  tables: GraphTable[];
  views: BusinessView[];
  sources: { id: string; name: string }[];
  warnings: string[];
  relation_types?: Record<string, { label: string; sources: string[]; targets: string[]; consumption?: string }>;
}

export interface TaskView {
  task_id: string;
  task_type: 'release_import' | 'release_export';
  workspace_id: string;
  status: 'awaiting_upload' | 'queued' | 'running' | 'succeeded' | 'failed' | 'expired';
  created_at: string;
  updated_at: string;
  progress: Record<string, unknown>;
  result_ref: string | null;
  result_kind: 'release' | 'artifact' | null;
  error: { code: string; message: string } | null;
  principal_id: string;
  input_bytes: number;
  declared_bytes: number;
  upload_expires_at: string | null;
}

export interface UploadTarget {
  task_id: string;
  url: string;
  token: string;
  expires_at: string;
  max_bytes: number;
}

export interface PackageManifest {
  format_version: number;
  package_kind: string;
  content_digest: string;
  release_id: string;
}

export type UploadResult = TaskView & { package_manifest: PackageManifest | null };

export interface ImportCreated {
  workspace_id: string;
  task: TaskView;
  upload: UploadTarget;
}

export interface ArtifactView {
  artifact_id: string;
  workspace_id: string;
  task_id: string | null;
  kind: string;
  content_type: string;
  size_bytes: number;
  sha256: string;
  status: 'ready' | 'expired';
  expires_at: string;
  created_by: string;
  created_at: string;
  expired_at: string | null;
  download: { token: string; expires_at: string; content_type: string; size_bytes: number; sha256: string };
}

const WORKING_COPY = '/v1/workspaces/{workspace_id}/working-copy';
const RELEASES = '/v1/workspaces/{workspace_id}/releases';
const ERROR_MESSAGE = '暂时无法读取语义版本';

export function fetchWorkingCopy(workspace: string, signal?: AbortSignal): Promise<WorkingCopySummary> {
  return engineRequest<WorkingCopySummary>(WORKING_COPY, {
    path: { workspace_id: workspace },
    signal,
    cache: 'no-store',
    errorMessage: ERROR_MESSAGE,
  });
}

/** 发布前干跑校验（无副作用）：返回口径计数与阻塞发布的 issues。 */
export function validateWorkingCopy(workspace: string): Promise<ValidateResult> {
  return engineRequest<ValidateResult>(`${WORKING_COPY}:validate`, {
    method: 'POST',
    path: { workspace_id: workspace },
    body: {},
    cache: 'no-store',
    errorMessage: '发布前校验失败',
  });
}

/** 幂等发布：相同内容返回既有 Release；仅绑定成功时切换 active 指针。 */
export function publishRelease(workspace: string): Promise<ReleaseRow> {
  return engineRequest<ReleaseRow>(`${RELEASES}:publish`, {
    method: 'POST',
    path: { workspace_id: workspace },
    body: {},
    errorMessage: '发布失败',
  });
}

/** 把一个已有的 Release 设为工作空间的生效版本：只移动 active 指针，无法绑定的版本被服务端拒绝。 */
export function activateRelease(workspace: string, releaseId: string): Promise<ReleaseRow> {
  return engineRequest<ReleaseRow>(`${RELEASES}/{release_id}:activate`, {
    method: 'POST',
    path: { workspace_id: workspace, release_id: releaseId },
    body: {},
    errorMessage: '设为生效版本失败',
  });
}


export function bindRelease(workspace: string, releaseId: string): Promise<{
  workspace_id: string; release_id: string; status: 'ready' | 'unbound'; reason_code: string; reason_detail: string;
}> {
  return engineRequest(`${RELEASES}/{release_id}:bind`, {
    method: 'POST',
    path: { workspace_id: workspace, release_id: releaseId },
    body: {},
    errorMessage: '重新绑定失败',
  });
}

/** 清空工作空间的生效版本（active 指针）：新开的任务不再自动绑定版本，未绑定的对话按草稿实时消费。 */
export function clearReleaseActive(workspace: string): Promise<{ workspace_id: string; active_release_id: string | null }> {
  return engineRequest<{ workspace_id: string; active_release_id: string | null }>(`${RELEASES}/active:clear`, {
    method: 'POST',
    path: { workspace_id: workspace },
    body: {},
    errorMessage: '清空生效版本失败',
  });
}

export async function fetchReleases(workspace: string, signal?: AbortSignal): Promise<ReleaseRow[]> {
  const { items } = await fetchAllPages<ReleaseRow>(RELEASES, {
    pageSize: 100,
    path: { workspace_id: workspace },
    signal,
    cache: 'no-store',
    errorMessage: ERROR_MESSAGE,
  });
  return items;
}

export function fetchRelease(workspace: string, releaseId: string, signal?: AbortSignal): Promise<ReleaseRow> {
  return engineRequest<ReleaseRow>(`${RELEASES}/{release_id}`, {
    path: { workspace_id: workspace, release_id: releaseId },
    signal,
    cache: 'no-store',
    errorMessage: ERROR_MESSAGE,
  });
}

export function fetchReleaseGraph(workspace: string, releaseId: string, signal?: AbortSignal): Promise<ReleaseGraphData> {
  return engineRequest<ReleaseGraphData>(`${RELEASES}/{release_id}/graph`, {
    path: { workspace_id: workspace, release_id: releaseId },
    signal,
    cache: 'no-store',
    errorMessage: '暂时无法读取版本图',
  });
}

/** 创建 Release ZIP 导出任务；succeeded 后 result_ref 是 artifact_id。 */
export function exportRelease(workspace: string, releaseId: string): Promise<TaskView> {
  return engineRequest<TaskView>(`${RELEASES}/{release_id}:export`, {
    method: 'POST',
    path: { workspace_id: workspace, release_id: releaseId },
    body: {},
    errorMessage: '创建导出任务失败',
  });
}

/** 创建导入任务并返回受控上传目标；上传 ZIP 后调用 finalize 触发校验。 */
export function createImportTask(workspace: string, sizeBytes: number): Promise<ImportCreated> {
  return engineRequest<ImportCreated>(`${RELEASES}:import`, {
    method: 'POST',
    path: { workspace_id: workspace },
    body: { size_bytes: sizeBytes },
    errorMessage: '创建导入任务失败',
  });
}

/** 把 ZIP 上传到任务绑定的 staging 对象；响应附包内 manifest 溯源（可读时）。 */
export function uploadTaskPackage(taskId: string, token: string, data: Uint8Array): Promise<UploadResult> {
  return engineRequest<UploadResult>(`/v1/tasks/{task_id}:upload`, {
    method: 'POST',
    path: { task_id: taskId },
    query: { token },
    body: data,
    headers: { 'Content-Type': 'application/zip' },
    errorMessage: '上传 ZIP 失败',
  });
}

/** finalize 已上传的包：服务端校验 ZIP 和语义契约后由 worker 异步安装与绑定。 */
export function finalizeTask(taskId: string): Promise<TaskView> {
  return engineRequest<TaskView>(`/v1/tasks/{task_id}:finalize`, {
    method: 'POST',
    path: { task_id: taskId },
    body: {},
    errorMessage: '确认导入失败',
  });
}

export function getTask(taskId: string, signal?: AbortSignal): Promise<TaskView> {
  return engineRequest<TaskView>(`/v1/tasks/{task_id}`, {
    path: { task_id: taskId },
    signal,
    cache: 'no-store',
    errorMessage: '暂时无法读取任务状态',
  });
}

export function getArtifact(artifactId: string, signal?: AbortSignal): Promise<ArtifactView> {
  return engineRequest<ArtifactView>(`/v1/artifacts/{artifact_id}`, {
    path: { artifact_id: artifactId },
    signal,
    cache: 'no-store',
    errorMessage: '暂时无法读取导出制品',
  });
}

/** 制品受控下载地址（非 /v1 通道，短期凭证即鉴权）；给浏览器下载按钮直接用。 */
export function artifactDownloadUrl(artifactId: string, token: string): string {
  return toDataApiUrl(`/download/artifacts/${encodeURIComponent(artifactId)}?token=${encodeURIComponent(token)}`);
}

const TERMINAL: ReadonlySet<TaskView['status']> = new Set(['succeeded', 'failed', 'expired']);

/**
 * 轮询一个异步任务直到终态。
 *
 * 任务在引擎后台执行，页面不订阅事件流：按固定间隔查询权威状态，终态即停；
 * 超过 timeoutMs 仍未终态时抛错（刷新列表可再查），不无限等待。
 */
export async function pollTask(
  taskId: string,
  onUpdate?: (task: TaskView) => void,
  intervalMs = 1500,
  timeoutMs = 120_000,
): Promise<TaskView> {
  const start = Date.now();
  for (;;) {
    const task = await getTask(taskId);
    onUpdate?.(task);
    if (TERMINAL.has(task.status)) return task;
    if (Date.now() - start > timeoutMs) throw new Error('任务等待超时，可稍后刷新查看状态');
    await new Promise((resolve) => setTimeout(resolve, intervalMs));
  }
}