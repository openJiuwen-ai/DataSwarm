// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
import { ensureDatasourceWorkspaceId } from '../../stores/datasourceWorkspaceStore';
import { semanticPath } from './routes';
import { toDataApiUrl } from '../../utils/dataEngineUrl';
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
export async function browseSemantic<T = BrowseResponse>(
  params: Record<string, string | number>,
  signal?: AbortSignal,
  workspaceOverride = '',
): Promise<T> {
  // 链接带来源空间时按链接定位（如从分析工作台的字段画像链接打开），只影响本页请求，
  // 不写回 localStorage 的全局空间选择。
  const workspace = workspaceOverride || (await ensureDatasourceWorkspaceId());
  const query = new URLSearchParams({ workspace_id: workspace });
  Object.entries(params).forEach(([key, value]) => {
    if (value !== '') query.set(key, String(value));
  });
  const response = await fetch(toDataApiUrl(`/api/dataagent/semantic/browse?${query}`), {
    signal,
    cache: 'no-store',
    headers: { 'X-Workspace-Id': workspace, Accept: 'application/json' },
  });
  const data = await response.json();
  if (!response.ok) throw new Error(data.detail || data.error || '暂时无法读取语义资料');
  return data as T;
}

export function openSemanticBrowser(view = 'graph', fieldId = '', focus = '', workspaceId = ''): void {
  window.history.pushState(null, '', semanticPath(view, fieldId, focus, workspaceId));
  window.dispatchEvent(new Event('jiuwen:nav-semantic-browser'));
  window.dispatchEvent(new Event('jiuwen:routechange'));
}
