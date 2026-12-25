// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
import type {
  CsvInferenceResult,
  CatalogResult,
  DataSourceEntry,
  DataSourceListResult,
  KnowledgeDerivationStatus,
  ProbeResult,
  SemanticRun,
  SemanticRunListResult,
  SourceTypeCatalogEntry,
  SourceTypeCatalogResult,
  SourceFormParams,
  SourceMutationResult,
  TestConnectionResult,
  SourceQueryResult,
  SourceSchemaResult,
} from '../types/dataSource';
import { EngineApiError, engineRequest, fetchAllPages } from '../../../utils/engineApi';

const BASE = '/v1/workspaces/{workspace_id}';
const SOURCE = `${BASE}/data-sources/{source_id}`;
/** 管理类接口的 data 不带旧式的 ok，取回后由这里补上 */
type MutationData = Omit<SourceMutationResult, 'ok'>;
type InferenceData = Omit<CsvInferenceResult, 'ok'>;

/** 去掉接口不再接受的字段：写入 JSON 里出现没声明的字段会被服务端 422。 */
function omit(params: Record<string, unknown>, keys: string[]): Record<string, unknown> {
  return Object.fromEntries(Object.entries(params).filter(([key]) => !keys.includes(key)));
}

/**
 * 管理类接口的业务失败转成 {ok: false, error_code, error, detail}：换绑确认、保存前连通性分诊
 * （SOURCE_ALREADY_BOUND / DB_NOT_FOUND / TEST_FAILED）都按 error_code 分支。网络错误原样抛出。
 */
function mutationFailure(error: unknown): SourceMutationResult {
  if (!(error instanceof EngineApiError)) throw error;
  const detail = error.details.detail;
  return {
    ok: false,
    error_code: error.code,
    error: error.message,
    ...(typeof detail === 'object' && detail !== null ? { detail: detail as SourceMutationResult['detail'] } : {}),
  };
}

export const dataSourceApi = {
  /** 列表是游标分页（data = {items, yaml_workspace}），这里取完所有页拼回 datasources。 */
  list: async (workspaceId?: string): Promise<DataSourceListResult> => {
    const { items, pages } = await fetchAllPages<DataSourceEntry>(`${BASE}/data-sources`, {
      pageSize: 1000,
      path: { workspace_id: workspaceId },
    });
    return { ok: true, datasources: items, yaml_workspace: pages[0]?.yaml_workspace === true };
  },
  /** 管理类接口的 data 不再带 ok，这里补回，调用方仍按 payload.ok 判断。 */
  listSourceTypes: async (): Promise<SourceTypeCatalogResult> => {
    const data = await engineRequest<{ types?: SourceTypeCatalogEntry[] }>('/v1/data-source-types');
    return { ok: true, types: data.types ?? [] };
  },
  /** 只探测已登记的数据源（路径里的 source_id）；失败是 400 TEST_FAILED 等，错误码在 details.error_code。 */
  probe: async (dbRef: string, workspaceId?: string, sourceId?: string): Promise<ProbeResult> => {
    if (!sourceId) throw new Error('该数据源没有登记编号，无法测试连接');
    const data = await engineRequest<{ db_ref?: string }>(`${SOURCE}:probe`, {
      path: { workspace_id: workspaceId, source_id: sourceId },
    });
    return { ok: true, db_ref: data.db_ref || dbRef };
  },
  /** 取数层接口（目录、表结构、预览、SQL）的 data 原样保留 ok 等字段，直接透传。 */
  catalog: (sourceId: string, workspaceId?: string): Promise<CatalogResult> =>
    engineRequest<CatalogResult>(`${SOURCE}/catalog`, {
      path: { workspace_id: workspaceId, source_id: sourceId },
    }),
  schema: (sourceId: string, dataset: string, schemaName?: string, workspaceId?: string): Promise<SourceSchemaResult> =>
    engineRequest<SourceSchemaResult>(`${SOURCE}/catalog/tables/{table}/columns`, {
      path: { workspace_id: workspaceId, source_id: sourceId, table: dataset },
      query: { schema: schemaName },
    }),
  preview: (sourceId: string, dataset: string, limit = 100, workspaceId?: string): Promise<SourceQueryResult> =>
    engineRequest<SourceQueryResult>(`${SOURCE}/catalog/tables/{table}/preview`, {
      path: { workspace_id: workspaceId, source_id: sourceId, table: dataset },
      query: { limit },
    }),
  query: (sourceId: string, sql: string, params?: unknown, limit = 100, workspaceId?: string): Promise<SourceQueryResult> =>
    engineRequest<SourceQueryResult>(`${SOURCE}/sql:execute`, {
      method: 'POST',
      path: { workspace_id: workspaceId, source_id: sourceId },
      body: { sql, params, limit },
    }),
  /** 表单里的 workspace_id 只用来定位空间（进路径），不进请求体。 */
  testConnection: async (params: SourceFormParams): Promise<TestConnectionResult> => {
    const body = omit(params, ['workspace_id', 'description', 'auto_enrich', 'auto_publish', 'derive_entities', 'rebind']);
    try {
      const data = await engineRequest<{ message?: string }>(`${BASE}/data-sources:test-connection`, {
        method: 'POST',
        path: { workspace_id: params.workspace_id },
        body,
      });
      return { ok: true, message: data.message };
    } catch (error) {
      if (!(error instanceof EngineApiError)) throw error;
      const code = error.details.error_code;
      return { ok: false, error: error.message, error_code: typeof code === 'string' ? code : error.code };
    }
  },
  /** 请求体去掉 workspace_id（进路径）；rebind 是合法字段，原样保留。 */
  createSource: async (params: SourceFormParams, contextWorkspaceId?: string): Promise<SourceMutationResult> => {
    const workspaceId = contextWorkspaceId || (typeof params.workspace_id === 'string' ? params.workspace_id : undefined);
    try {
      const data = await engineRequest<MutationData>(`${BASE}/data-sources`, {
        method: 'POST',
        path: { workspace_id: workspaceId },
        body: omit(params, ['workspace_id']),
      });
      return { ok: true, ...data };
    } catch (error) {
      return mutationFailure(error);
    }
  },
  updateSource: async (params: SourceFormParams): Promise<SourceMutationResult> => {
    const sourceId = params.source_id;
    if (!sourceId) throw new Error('source_id is required');
    try {
      const data = await engineRequest<MutationData>(SOURCE, {
        method: 'PATCH',
        path: { workspace_id: params.workspace_id, source_id: sourceId },
        body: omit(params, ['source_id', 'workspace_id']),
      });
      return { ok: true, ...data };
    } catch (error) {
      return mutationFailure(error);
    }
  },
  /** /v1 的删除没有 force：数据源对指标和知识的影响由服务端在同一个事务里处理。 */
  deleteSource: async (sourceId: string, _force = false, workspaceId?: string): Promise<SourceMutationResult> => {
    try {
      const data = await engineRequest<MutationData>(SOURCE, {
        method: 'DELETE',
        path: { workspace_id: workspaceId, source_id: sourceId },
      });
      return { ok: true, ...data };
    } catch (error) {
      return mutationFailure(error);
    }
  },
  inferCsv: async (path: string, sampleRows = 100): Promise<CsvInferenceResult> => {
    const data = await engineRequest<InferenceData>(`${BASE}/data-sources:infer-schema`, {
      method: 'POST',
      body: { path, sample_rows: sampleRows },
    });
    return { ok: true, ...data };
  },
  /** 手动触发/重试知识派生任务（L1 schema 正则 + L2 深化）；进度看数据源列表。 */
  runKnowledgeDerivation: async (
    workspaceId: string,
    sourceId: string,
  ): Promise<{ status: string; reason?: string; message?: string; knowledge_derivation?: KnowledgeDerivationStatus }> => {
    const data = await engineRequest<{
      status: string;
      reason?: string;
      message?: string;
      knowledge_derivation?: KnowledgeDerivationStatus;
    }>(`${BASE}/knowledge/schema-enrichment:run`, {
      method: 'POST',
      path: { workspace_id: workspaceId },
      body: { source_id: sourceId },
    });
    return data;
  },
  /** 取消运行中的知识派生任务（当前表完成后停止，已完成部分保留，可重试续跑）。 */
  cancelKnowledgeDerivation: async (
    workspaceId: string,
    sourceId: string,
  ): Promise<{ status: string; knowledge_derivation?: KnowledgeDerivationStatus }> => {
    const data = await engineRequest<{ status: string; knowledge_derivation?: KnowledgeDerivationStatus }>(
      `${BASE}/knowledge/schema-enrichment:cancel`,
      {
        method: 'POST',
        path: { workspace_id: workspaceId },
        body: { source_id: sourceId },
      },
    );
    return data;
  },
  /** 手动触发语义采集（元数据快照 → 知识图发布）；与绑定数据源时后端自动触发的是同一入口。 */
  startSemanticRun: (sourceId: string, workspaceId?: string): Promise<SemanticRun> =>
    engineRequest<SemanticRun>(`${BASE}/semantic/runs`, {
      method: 'POST',
      path: { workspace_id: workspaceId },
      body: { source_id: sourceId, trigger_type: 'manual' },
    }),
  /** 查询语义采集 run（按 source_id 过滤，取回轮询最新状态）；列表 items 拼回 runs。 */
  listSemanticRuns: async (sourceId: string, workspaceId?: string): Promise<SemanticRunListResult> => {
    const { items } = await fetchAllPages<SemanticRun>(`${BASE}/semantic/runs`, {
      pageSize: 200,
      path: { workspace_id: workspaceId },
      query: { source_id: sourceId },
    });
    return { runs: items };
  },
};
