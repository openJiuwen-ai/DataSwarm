// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
import { ensureDatasourceWorkspaceId } from '../../stores/datasourceWorkspaceStore';
import { toDataApiUrl } from '../../utils/dataEngineUrl';
import type { SemanticItem, SemanticEdge } from './api';

export interface Property {
  id: string;
  name: string;
  definition: string;
  data_type: 'string' | 'number' | 'datetime' | 'boolean';
  role: string;
  column_id: string;
}
export interface PhysicalTable {
  id: string;
  name: string;
  label: string;
  source_id: string;
  source_name: string;
  snapshot_id: string;
  binding_generation: number;
  sql_parts?: string[];
  columns: { id: string; name: string; label: string; data_type: string; sensitive: boolean }[];
}
export interface EntityMapping {
  table_id: string;
  source_id: string;
  snapshot_id: string;
  binding_generation: number;
  identity_column_id: string;
  grain: string;
  evidence: string;
}
export interface EntityStructure {
  id: string;
  revision: number;
  properties: Property[];
  mapping: Partial<EntityMapping>;
  mapping_status?: 'current' | 'unbound' | 'stale';
  updated_at?: string;
  /** 结构由后端按当前数据表派生、尚未保存；来源数据预览要等保存之后才可用。 */
  derived?: boolean;
}
export interface BusinessView {
  id: string;
  name: string;
  members: string[];
  positions: Record<string, { x: number; y: number }>;
  revision: number;
  unavailable_count?: number;
}
export interface BusinessItem extends SemanticItem {
  details: SemanticItem['details'] & {
    entity?: EntityStructure;
    status?: string;
    synonyms?: string[];
    scope?: Record<string, unknown>;
    origin?: string;
    updated_at?: string;
    revision?: number;
    fingerprint?: string;
    source?: Record<string, unknown>;
  };
}
export interface BusinessEdge extends SemanticEdge {
  revision?: number;
  cardinality?: string;
  editable?: boolean;
  consumption?: string;
  evidence?: string;
  relation_type?: string;
  implementation_status?: string;
  implementation?: { pairs: { left: string; right: string }[]; evidence: string; status?: string };
}
export interface WorkbenchData {
  items: BusinessItem[];
  edges: BusinessEdge[];
  tables: PhysicalTable[];
  views: BusinessView[];
  sources: { id: string; name: string }[];
  warnings: string[];
  workspace_id: string;
  relation_types?: Record<string, { label: string; sources: string[]; targets: string[]; consumption?: string }>;
}
export async function workbenchRequest<T = WorkbenchData>(
  workspace: string,
  body?: Record<string, unknown>,
  signal?: AbortSignal,
): Promise<T> {
  const wid = workspace || (await ensureDatasourceWorkspaceId());
  const response = await fetch(
    toDataApiUrl(`/api/dataagent/semantic/workbench?${new URLSearchParams({ workspace_id: wid })}`),
    {
      method: body ? 'POST' : 'GET',
      headers: { 'X-Workspace-Id': wid, 'Content-Type': 'application/json', Accept: 'application/json' },
      body: body ? JSON.stringify(body) : undefined,
      signal,
      cache: 'no-store',
    },
  );
  const result = await response.json();
  if (!response.ok) throw new Error(result.detail || result.error || `请求失败 (${response.status})`);
  return result as T;
}
