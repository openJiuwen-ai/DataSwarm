// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
/**
 * 数据源工作空间 store。
 *
 * 注意与 workspaceStore.ts（项目工作区/ProjectInfo）是两个概念：
 * 这里管理工作空间目录及各空间的数据源列表。
 *
 * currentWorkspaceId 经 localStorage 持久化（key: dw.workspace）；
 * 新会话默认继承上次选择。存储不可用（无痕模式、非浏览器环境）时只保存在内存中。
 */
import { create } from 'zustand';
import i18n from '../i18n';
import { EngineApiError, engineRequest, fetchAllPages, setWorkspaceSource } from '../utils/engineApi';

export interface DatasourceWorkspaceSummary {
  workspace_id: string;
  name: string;
  /** 空间用途备注（可选） */
  description?: string;
  /** yaml = datasource.yaml 声明（只读）；ui = 界面创建 */
  origin?: 'yaml' | 'ui';
  sources: { source_id: string; name: string; type: string }[];
  metadata: { type: string; database: string };
}

export interface CreateDatasourceWorkspaceParams {
  name: string;
  description?: string;
  workspace_id?: string;
}

export interface UpdateDatasourceWorkspaceParams {
  name?: string;
  description?: string;
}

export interface DeleteWorkspaceResult {
  ok: boolean;
  error_code?: string;
  error?: string;
}

export interface BusinessDatasourceOption {
  source_id: string;
  name: string;
  ref: string;
  type: string;
  database: string;
  config_source: string;
}

interface DatasourceWorkspaceState {
  workspaces: DatasourceWorkspaceSummary[];
  currentWorkspaceId: string;
  isLoading: boolean;
  initialized: boolean;
  error: string | null;
  loadWorkspaces: () => Promise<void>;
  setCurrentWorkspace: (workspaceId: string) => void;
  createWorkspace: (params: CreateDatasourceWorkspaceParams) => Promise<DatasourceWorkspaceSummary>;
  /** 修改 UI 工作空间的 name/description；成功后重载列表 */
  updateWorkspace: (workspaceId: string, params: UpdateDatasourceWorkspaceParams) => Promise<DatasourceWorkspaceSummary>;
  /** 删除 UI 工作空间（物理删除元库文件）；成功后重载列表并自动回选 */
  deleteWorkspace: (workspaceId: string) => Promise<DeleteWorkspaceResult>;
}

const STORAGE_KEY = 'dw.workspace';
/**
 * 系统默认工作空间 id（后端空态自动创建，service.DEFAULT_WORKSPACE_ID 同值对齐）。
 * localStorage 无记忆时回退选它；'default' 是 YAML legacy 空间保留 id，语义不同。
 */
export const DEFAULT_WORKSPACE_ID = 'default-ws';
/** 工作空间列表请求超时：它是治理 API 的前置请求，挂住会连累整条链路。 */
const WORKSPACE_TIMEOUT_MS = 15_000;
let workspaceRequest: Promise<void> | null = null;

/** 浏览器存储；不可用（无痕模式、opaque origin、非浏览器环境）时返回 null。 */
function workspaceStorage(): Storage | null {
  try {
    return typeof window === 'undefined' ? null : window.localStorage ?? null;
  } catch {
    return null;
  }
}

function persistWorkspaceId(workspaceId: string): void {
  try {
    const storage = workspaceStorage();
    if (workspaceId) storage?.setItem(STORAGE_KEY, workspaceId);
    else storage?.removeItem(STORAGE_KEY);
  } catch {
    // 配额满或存储被禁用：选择仍保存在内存中
  }
}

function readInitialWorkspaceId(): string {
  try {
    if (typeof window === 'undefined') return '';
    const query = new URLSearchParams(window.location.search);
    return query.get('workspace_id') || workspaceStorage()?.getItem(STORAGE_KEY) || '';
  } catch {
    return '';
  }
}

export const useDatasourceWorkspaceStore = create<DatasourceWorkspaceState>((set, get) => ({
  workspaces: [],
  currentWorkspaceId: readInitialWorkspaceId(),
  isLoading: false,
  initialized: false,
  error: null,

  loadWorkspaces: async () => {
    if (workspaceRequest) return workspaceRequest;
    const request = (async () => {
      set({ isLoading: true, error: null });
      // 超时兜底：workspace_id 是所有治理 API 的前置（inspectionApi.request 先 await
      // ensureDatasourceWorkspaceId 才发请求），这里挂住会把整个治理链路连同 loading
      // 一起卡死，所以必须限时。
      const controller = new AbortController();
      const timer = setTimeout(() => controller.abort(), WORKSPACE_TIMEOUT_MS);
      try {
        // 显式禁用浏览器启发式缓存，保证打开选择器时的强制重拉拿到最新绑定状态
        const { items } = await fetchAllPages<DatasourceWorkspaceSummary>('/v1/workspaces', {
          pageSize: 500,
          signal: controller.signal,
          cache: 'no-store',
        });
        if (items.some((workspace) => !workspace || typeof workspace.workspace_id !== 'string' || !workspace.workspace_id))
          throw new Error(i18n.t('datasourceWorkspace.invalidResponse'));
        const workspaces = items;
        const current = get().currentWorkspaceId;
        // A configured default, the system default, or the only workspace has
        // defined selection semantics. Multiple workspaces without either
        // require an explicit user choice.
        const selected =
          workspaces.find((ws) => ws.workspace_id === current) ??
          workspaces.find((ws) => ws.workspace_id === 'default') ??
          workspaces.find((ws) => ws.workspace_id === DEFAULT_WORKSPACE_ID) ??
          (workspaces.length === 1 ? workspaces[0] : undefined);
        const currentWorkspaceId = selected?.workspace_id ?? '';
        persistWorkspaceId(currentWorkspaceId);
        set({ workspaces, currentWorkspaceId, initialized: true, isLoading: false });
      } catch (error) {
        // 超时以可读文案入 error（而非 AbortError）：调用方据此恢复正常态
        const msg = controller.signal.aborted
          ? i18n.t('datasourceWorkspace.loadTimeout')
          : error instanceof Error ? error.message : String(error);
        set({ isLoading: false, error: msg });
      } finally {
        clearTimeout(timer);
      }
    })();
    workspaceRequest = request;
    try {
      await request;
    } finally {
      if (workspaceRequest === request) workspaceRequest = null;
    }
  },

  setCurrentWorkspace: (workspaceId) => {
    if (get().currentWorkspaceId === workspaceId) return;
    persistWorkspaceId(workspaceId);
    set({ currentWorkspaceId: workspaceId });
  },

  createWorkspace: async (params) => {
    let workspace: DatasourceWorkspaceSummary | undefined;
    try {
      // data = {workspace, notify_forwarded}
      const data = await engineRequest<{ workspace?: DatasourceWorkspaceSummary }>('/v1/workspaces', {
        method: 'POST',
        body: params,
      });
      workspace = data.workspace;
    } catch (error) {
      throw new Error(error instanceof EngineApiError ? error.message : String(error));
    }
    if (!workspace || typeof workspace.workspace_id !== 'string') {
      throw new Error(i18n.t('datasourceWorkspace.invalidResponse'));
    }
    await get().loadWorkspaces();
    get().setCurrentWorkspace(workspace.workspace_id);
    return workspace;
  },

  updateWorkspace: async (workspaceId, params) => {
    let workspace: DatasourceWorkspaceSummary | undefined;
    try {
      // data 就是工作空间对象（PATCH /v1/workspaces/{workspace_id}）
      workspace = await engineRequest<DatasourceWorkspaceSummary>('/v1/workspaces/{workspace_id}', {
        method: 'PATCH',
        path: { workspace_id: workspaceId },
        body: params,
      });
    } catch (error) {
      throw new Error(error instanceof EngineApiError ? error.message : String(error));
    }
    if (!workspace || typeof workspace.workspace_id !== 'string') {
      throw new Error(i18n.t('datasourceWorkspace.invalidResponse'));
    }
    workspaceRequest = null;
    await get().loadWorkspaces();
    return workspace;
  },

  deleteWorkspace: async (workspaceId) => {
    try {
      // 被拒绝（默认空间、YAML 空间、最后一个空间）是 409，稳定错误码在 error.code
      const data = await engineRequest<{ workspace_id: string; unbound_workspaces: string[]; warning: string }>(
        '/v1/workspaces/{workspace_id}',
        { method: 'DELETE', path: { workspace_id: workspaceId } },
      );
      // loadWorkspaces 内部自动回选 default/唯一空间并回写 localStorage；
      // 页面挂载点 key={workspaceId} 随 currentWorkspaceId 变化自动重挂载。
      workspaceRequest = null;
      await get().loadWorkspaces();
      return { ok: true, ...data };
    } catch (error) {
      if (error instanceof EngineApiError) return { ok: false, error_code: error.code, error: error.message };
      return { ok: false, error: error instanceof Error ? error.message : String(error) };
    }
  },
}));

/** 当前已选择的 workspace_id；空字符串表示尚未确认选择。 */
export function getCurrentDatasourceWorkspaceId(): string {
  return useDatasourceWorkspaceStore.getState().currentWorkspaceId;
}

/** Resolve the catalogue before issuing a workspace-scoped data request. */
export async function ensureDatasourceWorkspaceId(): Promise<string> {
  const state = useDatasourceWorkspaceStore.getState();
  if (!state.initialized || state.isLoading || state.error) await state.loadWorkspaces();
  const resolved = useDatasourceWorkspaceStore.getState();
  if (resolved.error) throw new Error(resolved.error);
  if (!resolved.currentWorkspaceId) throw new Error(i18n.t('datasourceWorkspace.selectRequired'));
  return resolved.currentWorkspaceId;
}

// 各 api 模块经 utils/engineApi 发 /v1 请求：路径里的 {workspace_id} 缺省时按这里的当前空间解析
setWorkspaceSource({ ensureId: ensureDatasourceWorkspaceId, currentId: getCurrentDatasourceWorkspaceId });

/**
 * P2-4 并发隔离（决策四 / 二轮 R5）：治理页 API 响应写入 store 前校验。
 * 先比较发出请求时的 workspaceId；即使响应未带 workspace_id，也不能跨空间写回。
 * 响应声明了 workspace_id 时，还需与已选择空间一致。
 */
export function responseBelongsToCurrentWorkspace(payload: unknown, requestedAt: string): boolean {
  const current = getCurrentDatasourceWorkspaceId();
  if (requestedAt !== current) return false;
  const wsId = (payload as { workspace_id?: unknown } | null)?.workspace_id;
  return typeof wsId !== 'string' || wsId === current;
}
