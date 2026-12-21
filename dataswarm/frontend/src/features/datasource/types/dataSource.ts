// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
export interface SourceTypeField {
  key: string;
  label: string;
  required: boolean;
  secret: boolean;
  placeholder: string;
  input_type: 'text' | 'number' | 'password' | string;
}

export interface SourceTypeCatalogEntry {
  type_id: string;
  label: string;
  /** 分组 id：relational / nosql / file / api / message / other */
  category?: string;
  engine?: 'sqlalchemy' | 'duckdb' | string;
  capabilities?: string[];
  /** false = 规划中（目录可见，不可创建） */
  available?: boolean;
  fields: SourceTypeField[];
}

export interface SourceTypeCatalogResult {
  ok: boolean;
  types: SourceTypeCatalogEntry[];
  error?: string;
}

export interface KnowledgeDerivationStatus {
  status: 'idle' | 'queued' | 'running' | 'complete' | 'failed' | 'timeout' | 'cancelled' | string;
  phase?: string;
  tables_done?: number;
  tables_total?: number;
  failed_tables?: string[];
  error?: string;
  candidates?: number;
  enriched?: number;
  started_at?: string;
  finished_at?: string;
  /** 已请求取消、等待当前表跑完（cooperative 取消） */
  cancel_requested?: boolean;
}

export interface DataSourceEntry {
  ref: string;
  /** UI 管理的源（元数据库 dw_datasources 表）才有，workspaces 注册的源没有 */
  source_id?: string;
  managed?: boolean;
  bound?: boolean;
  read_only?: boolean;
  config_source?: string;
  workspace_id: string;
  workspace_name: string;
  /** 数据源用途备注（dw_datasources.description） */
  description?: string;
  /** LLM 自动深化知识开关（config.auto_enrich，缺省 true） */
  auto_enrich?: boolean;
  /** 自动发布无歧义知识开关（config.auto_publish，缺省 true） */
  auto_publish?: boolean;
  role: 'business' | 'metadata' | 'source' | string;
  type: string;
  database?: string;
  host?: string;
  port?: number;
  user?: string;
  path?: string;
  location?: string;
  table_name?: string;
  format?: string;
  endpoint?: string;
  region?: string;
  bucket?: string;
  prefix?: string;
  created_at?: string;
  updated_at?: string;
  error?: string;
  /** 绑定源附带的知识派生任务状态（L1 正则 + L2 LLM 深化） */
  knowledge_derivation?: KnowledgeDerivationStatus;
}

export interface DataSourceListResult {
  ok: boolean;
  datasources: DataSourceEntry[];
  yaml_workspace?: boolean;
  error?: string;
}

export interface SourceFormParams {
  source_id?: string;
  type: string;
  /** 创建时携带：UI 工作空间自动绑定为业务数据源 */
  workspace_id?: string;
  /** 已绑定其他源且用户确认换绑时携带 */
  rebind?: boolean;
  [key: string]: unknown;
}

export interface SourceMutationResult {
  ok: boolean;
  source_id?: string;
  db_ref?: string;
  bound?: boolean;
  workspace_id?: string;
  error_code?: string;
  error?: string;
  previous_db_ref?: string;
  /** 绑定触发知识派生任务时的提交回执 */
  schema_derivation?: { status: string };
  /** 编辑数据源换库导致的工作空间重绑列表（同样触发派生） */
  rebound_workspaces?: string[];
  detail?: {
    workspace_id?: string;
    current_ref?: string;
    new_ref?: string;
    workspaces?: string[];
    source_id?: string;
  };
}

export interface TestConnectionResult {
  ok: boolean;
  message?: string;
  error?: string;
  /** 后端分类错误码：DB_NOT_FOUND（库不存在）/ TEST_FAILED（其他连接失败） */
  error_code?: string;
}

export interface ProbeResult {
  ok: boolean;
  db_ref: string;
  error_code?: string;
  error?: string;
}

export interface CatalogResult {
  ok?: boolean;
  source_id: string;
  engine: string;
  schemas?: Array<{ name: string; tables: Array<{ name: string; type: string }> }>;
  datasets?: Array<{ name: string; type: string; format: string }>;
  error?: string;
}

export interface SourceSchemaResult {
  ok?: boolean;
  source_id: string;
  dataset: string;
  columns: Array<{ name: string; type: string; nullable?: boolean; default?: unknown }>;
  error?: string;
}

export interface SourceQueryResult {
  ok: boolean;
  source_id: string;
  engine: string;
  columns?: string[];
  rows?: unknown[][];
  row_count?: number;
  truncated?: boolean;
  elapsed_ms?: number;
  error?: string;
}

export interface CsvColumn {
  name: string;
  type: string;
}

export interface CsvInferenceResult {
  ok: boolean;
  file?: string;
  path?: string;
  columns?: CsvColumn[];
  row_count?: number;
  preview?: string[][];
  error?: string;
  files?: CsvInferenceResult[];
}

export interface SemanticRun {
  run_id: string;
  source_id: string;
  trigger_type: string;
  status: string;
  error_json: string | null;
  started_at: string;
  finished_at: string | null;
}

export interface SemanticRunListResult {
  runs: SemanticRun[];
}
