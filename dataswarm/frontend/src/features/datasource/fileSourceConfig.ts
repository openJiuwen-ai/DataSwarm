// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
export type LocalFileSourceType = 'csv' | 'excel' | 'duckdb' | 'sqlite' | 'parquet' | 'json';

const FILE_SOURCE_CONFIG = {
  csv: {
    field: 'path',
    label: 'CSV',
    database: false,
    extensions: ['.csv'],
    supportsDirectory: true,
    example: 'D:/data/orders.csv',
  },
  excel: {
    field: 'path',
    label: 'Excel',
    database: false,
    extensions: ['.xlsx', '.xlsm', '.xls'],
    supportsDirectory: true,
    example: 'D:/data/orders.xlsx',
  },
  duckdb: {
    field: 'location',
    label: 'DuckDB',
    database: true,
    extensions: ['.duckdb', '.db'],
    supportsDirectory: false,
    example: 'D:/data/analytics.duckdb',
  },
  sqlite: {
    field: 'path',
    label: 'SQLite',
    database: true,
    extensions: ['.db', '.sqlite', '.sqlite3'],
    supportsDirectory: false,
    example: 'D:/data/chinook.db',
  },
  parquet: {
    field: 'location',
    label: 'Parquet',
    database: false,
    extensions: ['.parquet'],
    supportsDirectory: false,
    example: 'D:/data/orders.parquet',
  },
  json: {
    field: 'location',
    label: 'JSON',
    database: false,
    extensions: ['.json', '.jsonl', '.ndjson'],
    supportsDirectory: false,
    example: 'D:/data/orders.json',
  },
} satisfies Record<
  LocalFileSourceType,
  { field: string; label: string; database: boolean; extensions: string[]; supportsDirectory: boolean; example: string }
>;

export function getFileSourceConfig(type: string) {
  return Object.hasOwn(FILE_SOURCE_CONFIG, type) ? FILE_SOURCE_CONFIG[type as LocalFileSourceType] : undefined;
}

export function getSourceFormats(type: string): string | undefined {
  const local = getFileSourceConfig(type);
  if (local) return local.extensions.join(' / ');
  if (['s3', 'oss', 'ftp', 'hdfs'].includes(type)) return 'CSV / Parquet / JSON';
  return undefined;
}

export function getRemoteFileConfig(type: string) {
  if (type === 's3') return { field: 'location', example: 's3://bucket/orders/*.parquet' };
  if (type === 'oss') return { field: 'location', example: 'oss://bucket/orders/*.parquet' };
  if (type === 'ftp') return { field: 'path', example: '/data/orders/*.csv' };
  if (type === 'hdfs') return { field: 'path', example: '/warehouse/orders/*.parquet' };
  return undefined;
}

export const REMOTE_FILE_FORMATS = ['csv', 'parquet', 'json'] as const;
