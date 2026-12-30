// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
/**
 * 知识引擎 `/v1` 正式接口的请求层。各 api 模块都经这里发请求，不再自己 fetch。
 *
 * - 工作空间在路径里：地址模板的 `{workspace_id}` 没显式给定时用数据源工作空间 store 解析当前空间；
 *   查询参数和请求体里不再带 workspace_id，也不需要 X-Workspace-Id 请求头。
 * - 成功信封 `{request_id, trace_id, data}` 只把 `data` 交给调用方；失败信封转成 EngineApiError。
 * - 查询参数只发非空的值，调用方用 pickDeclared 只保留接口声明过的参数；写入 JSON 里接口没声明的
 *   字段会被服务端 422，请求体由各 api 模块自己拼。
 * - POST 自动带 Idempotency-Key（页面里每个写请求一把新键）；PATCH、DELETE 不带。
 * - 跨空间写入保护：响应回显的 workspace_id 与请求时的空间不一致，或等待期间用户已经切换了空间，
 *   抛 `new Error('workspace_changed')`；调用方显式指定空间的请求只校验回显，不因 afterwards 的
 *   切换而丢弃结果。
 *
 * 这里不直接引用 store：store 自己的接口也经这里发出，且本模块要能在 node --test 里单独加载。
 */
import { toDataApiUrl } from './dataEngineUrl.ts';

/** 稳定错误码 + HTTP 状态 + 服务端给的补充信息；不要靠 message 的文字判断错误种类。 */
export class EngineApiError extends Error {
  readonly code: string;
  readonly status: number;
  readonly details: Record<string, unknown>;
  readonly retryable: boolean;
  readonly requestId: string;
  readonly traceId: string;

  constructor(init: {
    code: string;
    status: number;
    message: string;
    details?: Record<string, unknown>;
    retryable?: boolean;
    requestId?: string;
    traceId?: string;
  }) {
    super(init.message);
    this.name = 'EngineApiError';
    this.code = init.code;
    this.status = init.status;
    this.details = init.details ?? {};
    this.retryable = init.retryable === true;
    this.requestId = init.requestId ?? '';
    this.traceId = init.traceId ?? '';
  }
}

export interface WorkspaceSource {
  /** 解析当前数据源工作空间的编号（必要时先加载目录）；没有选定空间时抛错 */
  ensureId: () => Promise<string>;
  /** 当前已选定的编号，不触发加载；空串表示尚未选定 */
  currentId: () => string;
}

let workspaceSource: WorkspaceSource | null = null;

/** 登记数据源工作空间的来源；由 datasourceWorkspaceStore 在模块加载时调用，测试里替换成桩。 */
export function setWorkspaceSource(source: WorkspaceSource | null): void {
  workspaceSource = source;
}

function requireWorkspaceSource(): WorkspaceSource {
  if (!workspaceSource) throw new Error('数据源工作空间来源尚未登记（setWorkspaceSource）');
  return workspaceSource;
}

export type QueryValue = string | number | boolean | null | undefined;

export interface EngineRequestOptions {
  method?: 'GET' | 'POST' | 'PATCH' | 'PUT' | 'DELETE';
  /** 路径参数；`workspace_id` 为空时用当前空间，其余参数为空视为编程错误 */
  path?: Record<string, string | undefined>;
  /** 查询参数：undefined / null / 空串不会发出 */
  query?: Record<string, QueryValue>;
  /** JSON 请求体；`Uint8Array` 作为二进制原始体发出（Content-Type 由 headers 指定）；`undefined` 表示不带请求体 */
  body?: unknown;
  signal?: AbortSignal;
  cache?: RequestCache;
  headers?: Record<string, string>;
  /** 响应不是错误信封时（网关、代理返回的非 JSON）给用户看的文案 */
  errorMessage?: string;
}

/** 只保留 `keys` 里声明的字段，并去掉空值（undefined / null / 空串）：查询参数和写入 JSON 都只接受接口声明过的字段。 */
export function pickDeclared<T>(params: Record<string, T>, keys: readonly string[]): Record<string, T> {
  const picked: Record<string, T> = {};
  for (const key of keys) {
    const value = params[key];
    if (value !== undefined && value !== null && value !== '') picked[key] = value;
  }
  return picked;
}

function buildQuery(query: Record<string, QueryValue> | undefined): string {
  if (!query) return '';
  const search = new URLSearchParams();
  for (const [key, value] of Object.entries(query)) {
    if (value === undefined || value === null || value === '') continue;
    search.set(key, String(value));
  }
  const text = search.toString();
  return text ? `?${text}` : '';
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

async function readJson(response: Response): Promise<unknown> {
  const text = await response.text();
  if (!text) return undefined;
  try {
    return JSON.parse(text);
  } catch {
    return undefined;
  }
}

function toApiError(response: Response, payload: unknown, fallbackMessage?: string): EngineApiError {
  const envelope = isRecord(payload) ? payload : undefined;
  const error = isRecord(envelope?.error) ? envelope.error : undefined;
  const code = typeof error?.code === 'string' && error.code ? error.code : `HTTP_${response.status}`;
  const message =
    typeof error?.message === 'string' && error.message
      ? error.message
      : fallbackMessage ?? `${response.status} ${response.statusText}`.trim();
  return new EngineApiError({
    code,
    status: response.status,
    message,
    details: isRecord(error?.details) ? error.details : {},
    retryable: error?.retryable === true,
    requestId: typeof envelope?.request_id === 'string' ? envelope.request_id : '',
    traceId: typeof envelope?.trace_id === 'string' ? envelope.trace_id : '',
  });
}

function newIdempotencyKey(): string {
  if (typeof crypto.randomUUID === 'function') return crypto.randomUUID();
  // 非安全上下文（局域网 http 地址）没有 randomUUID：用 getRandomValues 拼一把同格式的键
  const bytes = crypto.getRandomValues(new Uint8Array(16));
  const hex = Array.from(bytes, (byte) => byte.toString(16).padStart(2, '0')).join('');
  return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`;
}

/**
 * 向 `/v1` 接口发一次请求，成功时返回信封里的 `data`。
 *
 * 地址模板形如 `/v1/workspaces/{workspace_id}/data-sources/{source_id}`：路径参数逐个编码后填入；
 * `{workspace_id}` 缺省时用当前空间。失败抛 EngineApiError；跨空间保护命中时抛 `workspace_changed`。
 */
export async function engineRequest<T = Record<string, unknown>>(
  template: string,
  options: EngineRequestOptions = {},
): Promise<T> {
  const method = options.method ?? 'GET';
  const scoped = template.includes('{workspace_id}');
  let workspaceId = '';
  let explicitWorkspace = false;
  if (scoped) {
    const given = options.path?.workspace_id;
    if (given) {
      workspaceId = given;
      explicitWorkspace = true;
    } else {
      workspaceId = await requireWorkspaceSource().ensureId();
    }
  }
  const path = template.replace(/\{([A-Za-z_][A-Za-z0-9_]*)\}/g, (_match, name: string) => {
    if (name === 'workspace_id') return encodeURIComponent(workspaceId);
    const value = options.path?.[name];
    if (value === undefined || value === '') throw new Error(`路径参数 ${name} 不能为空：${template}`);
    return encodeURIComponent(value);
  });
  const headers: Record<string, string> = { Accept: 'application/json', ...options.headers };
  const init: RequestInit = { method, headers, signal: options.signal };
  if (options.cache) init.cache = options.cache;
  if (options.body !== undefined) {
    if (options.body instanceof Uint8Array) {
      // 二进制请求体（如 Release ZIP 上传）：Content-Type 由调用方经 headers 显式指定。
      // 经 unknown 中转收窄 TS 5.7 的 Uint8Array 泛型拆分（ArrayBufferLike → BodyInit）
      init.body = options.body as unknown as BodyInit;
    } else {
      headers['Content-Type'] = 'application/json';
      init.body = JSON.stringify(options.body);
    }
  }
  if (method === 'POST') headers['Idempotency-Key'] = newIdempotencyKey();

  const response = await fetch(toDataApiUrl(`${path}${buildQuery(options.query)}`), init);
  const payload = await readJson(response);
  if (!response.ok) throw toApiError(response, payload, options.errorMessage);
  const data = isRecord(payload) ? payload.data : undefined;
  if (!isRecord(data)) {
    throw new Error(options.errorMessage ?? `知识引擎返回了无效的响应（HTTP ${response.status}）`);
  }
  if (scoped) {
    const echoed = data.workspace_id;
    if (typeof echoed === 'string' && echoed !== workspaceId) throw new Error('workspace_changed');
    if (!explicitWorkspace && requireWorkspaceSource().currentId() !== workspaceId) {
      throw new Error('workspace_changed');
    }
  }
  return data as T;
}

/** 列表接口的一页：`items` 加游标，通常还带 `total` 和一些计数。 */
export interface EnginePage<T> {
  items: T[];
  next_page_token?: string;
  total?: number;
  [key: string]: unknown;
}

export interface EngineListOptions {
  /** 每页条数，取接口在 OpenAPI 里声明的上限 */
  pageSize: number;
  /** 与 page_size、page_token 一起发出的筛选参数 */
  query?: Record<string, QueryValue>;
  path?: Record<string, string | undefined>;
  signal?: AbortSignal;
  cache?: RequestCache;
  headers?: Record<string, string>;
  errorMessage?: string;
}

/**
 * 按游标取完一个列表的所有页。
 *
 * 返回合并后的 `items` 和每一页的原样载荷 `pages`（计数、`total` 之类的字段从页里取）。
 * `next_page_token` 为空即最后一页；某一页没有行却仍给出游标时也停止，避免服务端口径不一致时死循环。
 */
export async function fetchAllPages<T = Record<string, unknown>>(
  template: string,
  options: EngineListOptions,
): Promise<{ items: T[]; pages: EnginePage<T>[] }> {
  const { pageSize, query, ...rest } = options;
  const items: T[] = [];
  const pages: EnginePage<T>[] = [];
  let token = '';
  for (;;) {
    const page = await engineRequest<EnginePage<T>>(template, {
      ...rest,
      query: { ...query, page_size: pageSize, page_token: token },
    });
    pages.push(page);
    const rows = Array.isArray(page.items) ? page.items : [];
    items.push(...rows);
    token = typeof page.next_page_token === 'string' ? page.next_page_token : '';
    if (!token || rows.length === 0) break;
  }
  return { items, pages };
}
