// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
import { engineRequest, pickDeclared, type QueryValue } from '../../utils/engineApi';
import { semanticPath } from './routes';
export { semanticPath } from './routes';

export interface SemanticItem {
  id: string;
  kind: string;
  kind_label: string;
  label: string;
  description: string;
  details: Record<string, unknown>;
}
export interface SemanticEdge {
  id: string;
  source: string;
  target: string;
  label: string;
  basis: string;
}
export interface BrowserField {
  id: string;
  label: string;
  table: string;
  table_id?: string;
  source_id: string;
  source_name: string;
  data_type: string;
  physical_name: string;
  sensitive: boolean;
  snapshot_id: string;
}
export interface BrowseResponse {
  items: SemanticItem[];
  total: number;
  page: number;
  page_size: number;
  edges?: SemanticEdge[];
  neighborhood_total?: number;
  sources: { id: string; name: string }[];
  warnings: string[];
}
export interface FieldContext {
  status: string;
  snapshot_id?: string;
  profile?: {
    sample_rows?: number | null;
    null_ratio?: number | null;
    distinct_count?: number | null;
    population_scope?: string;
    complete?: boolean;
    observed_at?: string;
    collection_status?: string;
    numeric_profile?: Record<string, unknown>;
  };
  observed_values?: Record<string, unknown>[];
}
export interface FieldResponse {
  mappings?: { code: string | number | boolean; label: string; title: string; asset_id: string; revision: number }[];
  field: BrowserField;
  context?: FieldContext;
  status?: string;
  items?: { value_id: string; value_text: string }[];
  total?: number;
  page?: number;
  page_size?: number;
}
/** browse 接口声明的查询参数（OpenAPI）；`page` 不再接受，页码在下面换成游标。 */
const BROWSE_PARAMS = ['view', 'source_id', 'q', 'kind', 'focus', 'field_id', 'table_id', 'sort'] as const;
/** browse 的 page_size 上限（OpenAPI）；超出时服务端也按上限处理 */
const BROWSE_PAGE_SIZE_MAX = 60;
const BROWSE_PATH = '/v1/workspaces/{workspace_id}/semantic/browse';

interface BrowsePage {
  page: number;
  page_size: number;
  next_page_token?: string;
  [key: string]: unknown;
}

/**
 * 游标缓存：同一组筛选条件、同一 page_size 下每一页的 page_token 是确定的（服务端游标只记
 * 偏移、页大小和筛选摘要）。走到过的页记下来，翻回上一页、再翻下一页都只发一次请求；
 * 冷启动跳到第 N 页才需要沿游标走 N 次。key = 筛选条件 + page_size，值按页号存游标（第 1 页不用游标）。
 */
const pageTokens = new Map<string, string[]>();
const PAGE_TOKEN_CACHE_LIMIT = 50;

function cacheToken(key: string, page: number, token: string): void {
  if (!pageTokens.has(key) && pageTokens.size >= PAGE_TOKEN_CACHE_LIMIT) {
    for (const oldest of pageTokens.keys()) {
      pageTokens.delete(oldest);
      break;
    }
  }
  const tokens = pageTokens.get(key) ?? [];
  tokens[page] = token;
  pageTokens.set(key, tokens);
}

async function fetchBrowsePage(
  workspace: string,
  query: Record<string, QueryValue>,
  pageSize: number,
  page: number,
  signal?: AbortSignal,
): Promise<BrowsePage> {
  const key = `${JSON.stringify(query)}|${pageSize}`;
  const tokens = pageTokens.get(key) ?? [];
  // 从已经知道游标的最近一页开始走（第 1 页不需要游标）
  let current = 1;
  for (let known = page - 1; known >= 2; known -= 1) {
    if (tokens[known]) {
      current = known;
      break;
    }
  }
  for (;;) {
    const token = current === 1 ? '' : tokens[current] ?? '';
    const result = await engineRequest<BrowsePage>(BROWSE_PATH, {
      path: { workspace_id: workspace },
      query: { ...query, page_size: pageSize, page_token: token },
      signal,
      cache: 'no-store',
      errorMessage: '暂时无法读取语义资料',
    });
    if (result.next_page_token) cacheToken(key, current + 1, result.next_page_token);
    // 走到要的页就停；没有下一页游标时停在最后一页（与旧接口把页码夹到最后一页一致）
    if (current >= page || !result.next_page_token) return result;
    current += 1;
  }
}

export async function browseSemantic<T = BrowseResponse>(
  params: Record<string, string | number>,
  signal?: AbortSignal,
  workspaceOverride = '',
): Promise<T> {
  // 链接带来源空间时按链接定位（如从分析工作台的字段画像链接打开），只影响本页请求，
  // 不写回 localStorage 的全局空间选择。
  const query = pickDeclared(params, BROWSE_PARAMS);
  const wantedSize = Math.floor(Number(params.page_size));
  const pageSize = Math.min(Number.isFinite(wantedSize) && wantedSize > 0 ? wantedSize : 12, BROWSE_PAGE_SIZE_MAX);
  const page = Math.max(1, Math.floor(Number(params.page)) || 1);
  const result = await fetchBrowsePage(workspaceOverride, query, pageSize, page, signal);
  return result as T;
}

export function openSemanticBrowser(view = 'graph', fieldId = '', focus = '', workspaceId = ''): void {
  window.history.pushState(null, '', semanticPath(view, fieldId, focus, workspaceId));
  window.dispatchEvent(new Event('jiuwen:nav-semantic-browser'));
  window.dispatchEvent(new Event('jiuwen:routechange'));
}
