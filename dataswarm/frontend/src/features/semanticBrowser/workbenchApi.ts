// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
import { engineRequest } from '../../utils/engineApi';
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
const WORKBENCH = '/v1/workspaces/{workspace_id}/semantic/workbench';
const ERROR_MESSAGE = '暂时无法读取本体工作台';

/**
 * 读取本体工作台（不带 body）或执行一次保存操作（PATCH，body 按 action 区分）。
 * 修订冲突是 409 REVISION_CONFLICT，校验失败 422 VALIDATION_FAILED，数据源不可用 404 SOURCE_NOT_FOUND：
 * 按 EngineApiError 的 code / status 分支，不靠错误文字。
 */
export async function workbenchRequest<T = WorkbenchData>(
  workspace: string,
  body?: Record<string, unknown>,
  signal?: AbortSignal,
): Promise<T> {
  const options = { path: { workspace_id: workspace }, signal, cache: 'no-store' as const, errorMessage: ERROR_MESSAGE };
  return body
    ? engineRequest<T>(WORKBENCH, { ...options, method: 'PATCH', body })
    : engineRequest<T>(WORKBENCH, options);
}

/** 修改历史：GET …/semantic/workbench:history?id=（不传 id 表示整个工作空间）。 */
export function workbenchHistory<T = unknown>(workspace: string, id = '', signal?: AbortSignal): Promise<T> {
  return engineRequest<T>(`${WORKBENCH}:history`, {
    path: { workspace_id: workspace },
    query: { id },
    signal,
    cache: 'no-store',
    errorMessage: ERROR_MESSAGE,
  });
}

/** 来源数据预览：GET …/semantic/workbench:preview?id=。 */
export function workbenchPreview<T = unknown>(workspace: string, id: string): Promise<T> {
  return engineRequest<T>(`${WORKBENCH}:preview`, {
    path: { workspace_id: workspace },
    query: { id },
    cache: 'no-store',
    errorMessage: ERROR_MESSAGE,
  });
}

/** 检验召回：POST …/semantic/workbench:inspect-usage，请求体 {question, source_ids?}（无副作用）。 */
export function workbenchInspectUsage<T = unknown>(
  workspace: string,
  question: string,
  sourceIds?: string[],
): Promise<T> {
  return engineRequest<T>(`${WORKBENCH}:inspect-usage`, {
    method: 'POST',
    path: { workspace_id: workspace },
    body: { question, source_ids: sourceIds },
    cache: 'no-store',
    errorMessage: ERROR_MESSAGE,
  });
}
