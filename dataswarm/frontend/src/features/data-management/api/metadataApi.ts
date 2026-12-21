// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
import type {
  Database,
  PreviewResult,
  TableDetail,
  TableInfo,
} from '../types/metadata';

import {
  ensureDatasourceWorkspaceId,
  responseBelongsToCurrentWorkspace,
} from '../../../stores/datasourceWorkspaceStore';
import { toDataApiUrl } from '../../../utils/dataEngineUrl';

async function request<T>(url: string, sourceId: string, signal?: AbortSignal): Promise<T> {
  if (!sourceId) throw new Error('source_id is required');
  // 多工作空间（P2-4）：数据管理/血缘 API 统一注入当前 workspace_id
  const wsId = await ensureDatasourceWorkspaceId();
  const requestAt = wsId;
  const separator = url.includes('?') ? '&' : '?';
  const target = `${url}${separator}workspace_id=${encodeURIComponent(wsId)}&source_id=${encodeURIComponent(sourceId)}`;
  const response = await fetch(toDataApiUrl(target), { headers: { Accept: 'application/json' }, signal });
  const payload = (await response.json().catch(() => ({}))) as Record<string, unknown>;
  if (!response.ok) {
    throw new Error(
      typeof payload.error === 'string' ? payload.error : `${response.status} ${response.statusText}`,
    );
  }
  if (!responseBelongsToCurrentWorkspace(payload, requestAt)) {
    throw new Error('workspace_changed');
  }
  return payload as T;
}

export const metadataApi = {
  listDatabases: (sourceId: string) => request<{ databases: Database[] }>('/api/dataagent/databases', sourceId),
  listTables: (db: string, sourceId: string) =>
    request<{ tables: TableInfo[] }>(`/api/dataagent/databases/${encodeURIComponent(db)}/tables`, sourceId),
  getTable: (db: string, table: string, sourceId: string, signal?: AbortSignal) =>
    request<TableDetail>(
      `/api/dataagent/databases/${encodeURIComponent(db)}/tables/${encodeURIComponent(table)}`,
      sourceId,
      signal,
    ),
  getPreview: (db: string, table: string, sourceId: string, offset = 0, limit = 10) =>
    request<PreviewResult>(
      `/api/dataagent/databases/${encodeURIComponent(db)}/tables/${encodeURIComponent(table)}/preview?offset=${offset}&limit=${limit}`,
      sourceId,
    ),
};
