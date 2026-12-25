// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
import type {
  Database,
  PreviewResult,
  TableDetail,
  TableInfo,
} from '../types/metadata';
import { engineRequest, fetchAllPages } from '../../../utils/engineApi';

/** 库表浏览都在数据源下：/v1/workspaces/{workspace_id}/data-sources/{source_id}/catalog/...（空间由请求层解析） */
const CATALOG = '/v1/workspaces/{workspace_id}/data-sources/{source_id}/catalog';
const TABLES = `${CATALOG}/tables`;

/** 旧接口的 {db} 路径段服务端本就未使用（表按数据源自己的库列出），/v1 去掉了它；这里保留签名。 */
function tablePath(sourceId: string, table: string): { template: string; path: Record<string, string> } {
  return { template: `${TABLES}/{table}`, path: { source_id: sourceId, table } };
}

export const metadataApi = {
  listDatabases: async (sourceId: string): Promise<{ databases: Database[] }> => {
    if (!sourceId) throw new Error('source_id is required');
    const { items } = await fetchAllPages<Database>(`${CATALOG}/schemas`, { pageSize: 1000, path: { source_id: sourceId } });
    return { databases: items };
  },
  listTables: async (_db: string, sourceId: string): Promise<{ tables: TableInfo[] }> => {
    if (!sourceId) throw new Error('source_id is required');
    const { items } = await fetchAllPages<TableInfo>(TABLES, { pageSize: 2000, path: { source_id: sourceId } });
    return { tables: items };
  },
  getTable: async (db: string, table: string, sourceId: string, signal?: AbortSignal): Promise<TableDetail> => {
    if (!sourceId) throw new Error('source_id is required');
    const { template, path } = tablePath(sourceId, table);
    // data = {table}
    const data = await engineRequest<{ table: TableDetail }>(template, { path, signal });
    return data.table;
  },
  getPreview: async (
    db: string,
    table: string,
    sourceId: string,
    offset = 0,
    limit = 10,
  ): Promise<PreviewResult> => {
    if (!sourceId) throw new Error('source_id is required');
    const { template, path } = tablePath(sourceId, table);
    // data = {columns, rows, total}（部分源另带 has_more / window_truncated 等说明字段）
    return engineRequest<PreviewResult>(`${template}/page`, { path, query: { offset, limit } });
  },
};
