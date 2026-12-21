// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
import { Database } from 'lucide-react';
import doris from '../../../assets/data-source/Doris.svg';
import mysql from '../../../assets/data-source/MysSQL.svg';
import postgresql from '../../../assets/data-source/PostgreSQL.svg';
import csv from '../../../assets/data-source/CSV.svg';
import excel from '../../../assets/data-source/Excel.svg';
import oracle from '../../../assets/data-source/Oracle.svg';
import sqlserver from '../../../assets/data-source/SQL Server.svg';
import mongodb from '../../../assets/data-source/MongoDB.svg';
import redis from '../../../assets/data-source/Redis.svg';
import parquet from '../../../assets/data-source/Parquet.svg';
import json from '../../../assets/data-source/JSON.svg';
import s3 from '../../../assets/data-source/S3.svg';
import oss from '../../../assets/data-source/OSS.svg';
import hdfs from '../../../assets/data-source/HDFS.svg';
import hbase from '../../../assets/data-source/HBase.svg';
import sftp from '../../../assets/data-source/SFTP.svg';

const brands: Record<string, string> = {
  doris,
  mysql,
  postgresql,
  csv,
  excel,
  oracle,
  sqlserver,
  sql_server: sqlserver,
  mongodb,
  redis,
  parquet,
  json,
  s3,
  oss,
  hdfs,
  hbase,
  ftp: sftp,
};

export function SourceBrand({ type }: { type: string }) {
  // Separate image documents isolate IDs in the exported SVG assets.
  return brands[type] ? (
    <img className="ds-brand" src={brands[type]} alt="" width={32} height={32} />
  ) : (
    <Database className="ds-brand" size={32} aria-hidden />
  );
}
