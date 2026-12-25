// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
/** 指标语义层 REST API（`/v1/workspaces/{workspace_id}/metrics/*`）。
 *
 * 请求经 utils/engineApi 发出：工作空间取自路径，成功信封里的 data 直接交给调用方。
 */

import { dataSourceApi } from '../datasource/api/dataSourceApi';
import { engineRequest, fetchAllPages, pickDeclared } from '../../utils/engineApi';

const BASE = '/v1/workspaces/{workspace_id}/metrics';
const METRIC = `${BASE}/{metric_key}`;
/** 列表接口每页的上限（服务端对指标、发布批次和查询追溯的声明） */
const PAGE_SIZE = 200;

// ---- 响应类型（与知识引擎 /v1 指标接口的 data 对齐） ----

export interface V2Health {
  enabled: boolean;
  semantic: { available: boolean; mode: string; detail: string; error_code: string | null };
  capabilities: {
    named_graphs: boolean; sparql: boolean; rdf_import: boolean;
    shacl: boolean; provenance: boolean; multi_instance: boolean;
  };
  /** 深集成（语义层数据面）：已采集语义快照的源锚点与当前发布投影状态 */
  semantic_refs?: { source_id: string; snapshot_id: string }[];
  projection_status?: string | null;
}

export interface V2BindingSummary {
  binding_id: string;
  datasource_alias?: string;
  datasource_ref: string;
  source_table: string;
  column_map: Record<string, string>;
  verify_status: string;
  verify_detail?: string;
}

export interface V2RevisionSummary {
  revision_id: string;
  revision_no: number;
  metric_type: string;
  unit: string;
  display_name: string;
  status: string;
  definition_ref: string;
  definition_hash: string;
  synonyms: string[];
  time_dimension: string;
  allowed_dimensions: string[];
  time_grains: string[];
  dependencies: string[];
  zero_denominator?: string;
  unparsed_reason: string | null;
  outdated_details?: Array<{ event_id: string; source_id: string; reason: string; created_at: string }>;
  candidate_maps?: V2CandidateMap[];
  /** 详情端点额外返回（列表摘要没有）：新建修订表单据此预填 */
  expression_sql?: string;
  expression_dialect?: string;
  bindings?: V2BindingSummary[];
}

export interface V2CandidateMap {
  mapping_id: string;
  relation_type: string;
  target_ref: string;
  evidence: string;
}

/** 术语库候选项（绑定下拉） */
export interface GlossaryTermOption {
  term_id: string;
  name: string;
  definition?: string;
  synonyms_list?: string[];
  status?: string;
}

/** 指标已绑定术语 */
export interface V2MetricTerms {
  metric_key: string;
  revision_id: string;
  terms: Array<{
    mapping_id: string;
    target_ref: string;
    status: string;
    evidence: string;
    /** false = 自由文本引用解析不到术语，图上连不出 Term 边 */
    resolved: boolean;
    term_id: string;
    name: string;
    definition: string;
  }>;
}

export interface V2BindTermResult {
  mapping: { mapping_id: string; status: string; target_ref: string };
  created: boolean;
  term: { term_id: string; name: string };
  /** 该修订已发布——图边要等下次发布或重投影（分析链路不受影响） */
  reproject_required: boolean;
  warnings: string[];
}

export interface V2MetricListItem {
  metric_id: string;
  metric_key: string;
  name: string;
  description: string;
  owner: string;
  status: string;
  current_revision: {
    status?: string;
    display_name: string;
    unit: string;
    metric_type: string;
    time_dimension?: string;
  } | null;
  /** 最新修订（可能是未发布的 candidate）；表格类型/时间维度列用它兜底 */
  latest_revision: {
    display_name: string;
    unit: string;
    metric_type: string;
    time_dimension?: string;
    revision_no?: number;
    status?: string;
  } | null;
  revision_count: number;
  has_published: boolean;
  updated_at: string;
}

/** 物理绑定载荷（列表/详情/手动建修订共用）。 */
export interface V2BindingInfo {
  binding_id: string;
  datasource_alias: string;
  datasource_ref: string;
  source_table: string;
  column_map: Record<string, string>;
  verify_status: string;
  verify_detail: string;
}

/** 表单提交的绑定草稿（未填字段由后端按恒等映射补齐）。 */
export interface V2BindingDraft {
  datasource_alias: string;
  source_table: string;
  column_map?: Record<string, string>;
}

/** 手动建指标/建修订的请求体。 */
export interface V2RevisionWritePayload {
  metric_type: string;
  expression?: string;
  expression_dialect?: string;
  unit?: string;
  display_name?: string;
  synonyms?: string[];
  time_dimension?: string;
  allowed_dimensions?: string[];
  time_grains?: string[];
  dependencies?: string[];
  zero_denominator?: string;
}

export interface V2MetricCreatePayload {
  metric_key: string;
  name: string;
  description?: string;
  owner?: string;
  revision: V2RevisionWritePayload;
  binding?: V2BindingDraft;
}

/** 手动建修订的响应：修订摘要 + 表达式解析结果 + 绑定。 */
export interface V2ManualRevisionResult extends V2RevisionSummary {
  expression_sql: string;
  expression_dialect: string;
  parsed_operator: string;
  parsed_fields: string[];
  binding: V2BindingInfo | null;
}

export interface V2CreateMetricResult {
  metric: V2MetricListItem;
  revision: V2ManualRevisionResult;
  candidate_mappings: string[];
}

export interface V2CreateRevisionResult {
  revision: V2ManualRevisionResult;
  carried_term_maps: string[];
  candidate_mappings: string[];
}

export interface V2DeleteMetricResult {
  deleted: boolean;
  metric_key: string;
  revisions: number;
  bindings: number;
  mappings: number;
  projection: { status: string; detail: string };
}

/** 数据源下拉项（`GET …/data-sources` 的列表项）。 */
export interface V2DatasourceOption {
  source_id?: string;
  ref: string;
  type: string;
  database?: string;
  workspace_name?: string;
  role?: string;
  managed?: boolean;
}

/** 数据源目录（`GET …/data-sources/{source_id}/catalog`）：表下拉的候选来源。 */
export interface V2SourceCatalog {
  source_id: string;
  schemas?: Array<{ name: string; tables: Array<{ name: string; type: string }> }>;
  datasets?: Array<{ name: string; type: string; format: string }>;
}

/** 表结构（`GET …/catalog/tables/{table}/columns`）：维度列下拉的候选来源。 */
export interface V2SourceSchema {
  source_id: string;
  dataset: string;
  columns: Array<{ name: string; type: string }>;
}

/** 指标列表查询：不分页时 page/pageSize 传 0 或不传（兼容全量调用方）。 */
export interface V2MetricListQuery {
  keyword?: string;
  /** 'published' | 'draft'；'all'/空 表示不过滤 */
  status?: string;
  /** metric_key | name | updated_at | revision_count（服务端白名单） */
  sort?: string;
  order?: 'asc' | 'desc';
  page?: number;
  pageSize?: number;
}

export interface V2MetricListResult {
  metrics: V2MetricListItem[];
  total: number;
  page: number;
  page_size: number;
  /** 全空间状态计数（不受服务端筛选影响），供 KPI 与筛选徽章 */
  status_counts: Record<string, number>;
}

export interface V2MetricDetail {
  metric: {
    metric_id: string; metric_key: string; name: string;
    description: string; status: string;
    owner?: string; created_at?: string; updated_at?: string; current_revision_id?: string;
  };
  revisions: V2RevisionSummary[];
  pending_concept_maps: number;
}

export interface V2SemanticContext {
  context: {
    metric_key: string; revision: string | null; label: string; comment: string; unit: string;
    operator: string; formula_summary: string; synonyms: string[];
    concept: string | null; numerator: string | null; denominator: string | null;
    time_field: string | null; group_by_fields: string[];
    definition_ref: string | null;
    dependencies: { metric_key: string; roles: string[]; fields: string[] }[];
    schema: V2SchemaSubgraph | null;
    schema_snapshot_id: string | null;
    drift: boolean;
  };
  release_id: string;
  context_digest: string;
}

export interface V2Release {
  effective_member_count?: number;
  outdated_member_count?: number;
  availability_status?: string;
  release_id: string;
  label: string;
  status: string;
  projection_status: string;
  error_code: string;
  error_message: string;
  published_at: string;
  created_at: string;
}

export interface V2QueryResult {
  rows: Record<string, unknown>[];
  columns: string[];
  row_count: number;
  elapsed_ms: number;
  query_id: string;
  path: string;
  authoritative: boolean;
  degraded_reason: string;
  stale: boolean;
  sql: string;
  dialect: string;
  release_id: string;
  metric_keys: string[];
  warnings: string[];
}

export interface V2SchemaSubgraph {
  tables: { id: string; type: string; label: string; logical: string }[];
  columns: { id: string; type: string; label: string; logical: string }[];
  joins: { left: string; right: string; kind: string; evidence: string; verified: boolean }[];
  lineage: { left: string; right: string; kind: string; level: string;
             evidence: string; verified: boolean; transformation?: string }[];
}

export interface V2RecallEntry {
  metric_key: string;
  display_name: string;
  confidence: number;
  score: number;
  channels: Record<string, number>;
  matched_on: string[];
  emb_via: string;
}

export interface V2RecallSchemaHit {
  logical: string;
  node_type: string;
  score: number;
  matched_on: string[];
  emb_via: string;
}

export interface V2Recall {
  entries: V2RecallEntry[];
  schema_hits: V2RecallSchemaHit[];
  schema_confidence: number;
  query_vectors: string[];
  clarify_threshold?: number;
  weights?: Record<string, number>;
  emb_calibration?: { floor: number; ceil: number };
}

export interface V2QueryLogRow {
  query_id: string;
  question: string | null;
  path: string | null;
  authoritative: number;
  executed: number;
  row_count: number | null;
  error_code: string | null;
  error_message: string | null;
  degraded_reason: string | null;
  feedback: string;
  created_at: string;
  generated_sql: string | null;
  release_id: string | null;
}

export interface V2ImportResult {
  revisions: string[];
  bindings: string[];
  candidate_mappings: string[];
  created: boolean;
}

export interface V2PublishResult {
  release: V2Release;
  projection: { projection_status: string };
}

// ---- API ----

export interface V2QuerySpec {
  metrics: string[];
  group_by?: string[];
  time?: {
    dimension: string;
    start: string;
    end_exclusive: string;
    grain?: string;
  };
  filters?: { field: string; op: string; value: string }[];
  limit?: number;
}

export const metricsV2Api = {
  health: () => engineRequest<V2Health>(`${BASE}/health`),

  /** 指标列表：筛选和排序下推服务端；列表是游标分页的，这里取完所有页，再按 page/pageSize 切出要的那一页 */
  listMetrics: async (query: V2MetricListQuery = {}): Promise<V2MetricListResult> => {
    const filters = pickDeclared(
      { keyword: query.keyword, status: query.status === 'all' ? '' : query.status, sort: query.sort, order: query.order },
      ['keyword', 'status', 'sort', 'order'],
    );
    const { items, pages } = await fetchAllPages<V2MetricListItem>(BASE, { pageSize: PAGE_SIZE, query: filters });
    const page = query.page && query.page > 0 ? query.page : 0;
    const pageSize = query.pageSize && query.pageSize > 0 ? query.pageSize : 0;
    return {
      metrics: page && pageSize ? items.slice((page - 1) * pageSize, page * pageSize) : items,
      total: pages[0]?.total ?? items.length,
      page,
      page_size: pageSize || items.length,
      status_counts: (pages[0]?.status_counts as Record<string, number> | undefined) ?? {},
    };
  },

  getMetric: (key: string) => engineRequest<V2MetricDetail>(METRIC, { path: { metric_key: key } }),

  /** 手动新建指标（身份 + 第一个修订 + 可选的物理绑定） */
  createMetric: (payload: V2MetricCreatePayload) =>
    engineRequest<V2CreateMetricResult>(BASE, { method: 'POST', body: payload }),

  /** 改指标身份（名称/说明/负责人）；口径变更走 createRevision */
  updateMetric: (key: string, payload: { name?: string; description?: string; owner?: string }) =>
    engineRequest<{ metric: V2MetricListItem }>(METRIC, { method: 'PATCH', path: { metric_key: key }, body: payload }),

  /** 新建 candidate 修订（口径不可变，改口径即新修订） */
  createRevision: (key: string, payload: V2RevisionWritePayload & { binding?: V2BindingDraft }) =>
    engineRequest<V2CreateRevisionResult>(`${METRIC}/revisions`, {
      method: 'POST',
      path: { metric_key: key },
      body: payload,
    }),

  /** 删除指标；已发布指标需 force=true（删除后服务端尽力重投影） */
  deleteMetric: (key: string, force = false) =>
    engineRequest<V2DeleteMetricResult>(METRIC, {
      method: 'DELETE',
      path: { metric_key: key },
      query: { force },
    }),

  /** 数据源下拉（手动建指标的绑定区） */
  datasources: () => dataSourceApi.list(),

  /** 数据源下的库/表目录（源表下拉） */
  sourceCatalog: (sourceId: string) => dataSourceApi.catalog(sourceId),

  /** 表列结构（时间维度/允许维度下拉）；schema 用于同实例多库的表 */
  sourceSchema: (sourceId: string, dataset: string, schemaName = '') =>
    dataSourceApi.schema(sourceId, dataset, schemaName),

  context: (key: string) => engineRequest<V2SemanticContext>(`${METRIC}/context`, { path: { metric_key: key } }),

  /** 指标发布批次（当前实现里的 releases；Ontology Release 是后续阶段的另一个概念） */
  releases: async (): Promise<{ releases: V2Release[] }> => {
    const { items } = await fetchAllPages<V2Release>(`${BASE}/releases`, { pageSize: PAGE_SIZE });
    return { releases: items };
  },

  importOssie: (content: string) =>
    engineRequest<V2ImportResult>(`${BASE}:import-ossie`, { method: 'POST', body: { content } }),

  publish: (revisionIds: string[], label: string, publishedBy: string) =>
    engineRequest<V2PublishResult>(`${BASE}/releases:publish`, {
      method: 'POST',
      body: { revision_ids: revisionIds, label, published_by: publishedBy },
    }),

  confirmMapping: (mappingId: string, confirmedBy: string, reject = false) =>
    engineRequest<{ mapping?: V2CandidateMap; mapping_id?: string; status?: string }>(
      `${BASE}/concept-maps/{mapping_id}:confirm`,
      {
        method: 'POST',
        path: { mapping_id: mappingId },
        body: reject ? { action: 'reject', confirmed_by: confirmedBy } : { confirmed_by: confirmedBy },
      }),

  /** 指标已绑定的业务术语（resolved=false 是解析不到术语的历史自由文本引用） */
  listTerms: (metricKey: string) =>
    engineRequest<V2MetricTerms>(`${METRIC}/terms`, { path: { metric_key: metricKey } }),

  /** 绑定术语（界面链路：target_ref 存 term_id，状态直接 confirmed） */
  bindTerm: (metricKey: string, termId: string, boundBy = '') =>
    engineRequest<V2BindTermResult>(`${METRIC}/terms:bind`, {
      method: 'POST',
      path: { metric_key: metricKey },
      body: { term_id: termId, bound_by: boundBy },
    }),

  unbindTerm: (metricKey: string, termId: string) =>
    engineRequest<{ removed: boolean; reproject_required: boolean }>(`${METRIC}/terms:unbind`, {
      method: 'POST',
      path: { metric_key: metricKey },
      body: { term_id: termId },
    }),

  /** 术语库候选（绑定下拉用；术语库是独立模块，直接读它的列表接口） */
  glossaryTerms: async (keyword = ''): Promise<{ terms: GlossaryTermOption[] }> => {
    const { items } = await fetchAllPages<GlossaryTermOption>(
      '/v1/workspaces/{workspace_id}/glossary/terms',
      { pageSize: PAGE_SIZE, query: pickDeclared({ keyword }, ['keyword']) },
    );
    return { terms: items };
  },

  query: (spec: V2QuerySpec) =>
    engineRequest<V2QueryResult>(`${BASE}:query`, { method: 'POST', body: spec }),

  feedback: (queryId: string, feedback: 'verified' | 'rejected' | 'none', confirmedBy: string) =>
    engineRequest<{ query_id: string; feedback: string; verified_id: string | null }>(
      `${BASE}/query-log/{query_id}:feedback`,
      { method: 'POST', path: { query_id: queryId }, body: { feedback, confirmed_by: confirmedBy } }),

  /** 最近的查询追溯记录：limit 是读取范围（最近多少条），不是分页大小 */
  queries: async (limit = 50): Promise<{ queries: V2QueryLogRow[] }> => {
    const { items } = await fetchAllPages<V2QueryLogRow>(`${BASE}/query-log`, { pageSize: PAGE_SIZE, query: { limit } });
    return { queries: items };
  },
};
