// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
export interface Database {
  name: string;
  path: string;
  size_bytes: number | null;
  table_count: number;
}

export type Layer = 'ODS' | 'DWD' | 'DWS' | 'ADS' | 'OTHER';

export interface TableInfo {
  name: string;
  /** null = 列表层未统计（SQLite 等无廉价行数来源的库）；真实行数见表详情。 */
  row_count: number | null;
  column_count: number;
  layer: Layer;
  last_modified: string;
}

export interface TableColumn {
  name: string;
  type: string;
  nullable: boolean;
  primary_key: boolean;
  default_value: string | null;
}

export interface TableIndex {
  name: string;
  columns: string[];
  sql: string;
  unique: boolean;
}

export interface ForeignKey {
  column: string;
  references_table: string;
  references_column: string;
}

export interface TableDetail {
  name: string;
  ddl: string;
  columns: TableColumn[];
  indexes: TableIndex[];
  foreign_keys: ForeignKey[];
  row_count: number | null;
  comment?: string;
  preview_supported?: boolean;
  indexes_supported?: boolean;
  foreign_keys_supported?: boolean;
  ddl_supported?: boolean;
}

export interface PreviewResult {
  columns: string[];
  rows: unknown[][];
  total: number | null;
  has_more?: boolean;
  window_truncated?: boolean;
  sampled?: boolean;
  truncated?: boolean;
  materialize_truncated?: string[];
  materialize_limit?: number;
}
