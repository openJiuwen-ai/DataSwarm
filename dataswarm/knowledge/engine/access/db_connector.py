#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""公共数据库连接、元数据读取和 SQL 执行入口。

调用方通过 db-ref 指定数据源，可使用 Python API 或本模块 CLI。
RefCodec 负责解析、连接及元数据差异；uses_pool 区分关系库连接池和自管 I/O。
SQL 方言由 dialect_registry 提供，只读查询与显式写入使用各自的校验路径。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
import threading
import time
from contextvars import ContextVar
from pathlib import Path
from urllib.parse import quote, unquote

from dataswarm.knowledge.engine.access.ref_codec import RefCodec, codec_for, quoted_table_identifier, register_ref_codec
from dataswarm.knowledge.engine.access.ref_codec import is_registered as ref_codec_is_registered
from dataswarm.knowledge.engine.common.paths import get_user_workspace_dir

try:
    import pymysql
except ImportError:
    pymysql = None  # Doris/MySQL 功能在用到时报错

try:
    from sqlalchemy import create_engine, text
    from sqlalchemy.engine import Engine
except ImportError:
    create_engine = None  # 没装 SQLAlchemy 时降级到直连（每次建连）
    text = None

DEFAULT_LIMIT = 1000
# limit<=0 时的服务端硬上限（方案 §3.1 G2）：fetch 阶段截断，不拼进 SQL 文本
# （避免 Doris 聚合查询加 LIMIT 报 parse 错），防无限 fetchall 导致 OOM。
MAX_QUERY_ROWS = 100_000


# ==========================================================================
# 默认数据源（没传 db_ref 时读 config）
# ==========================================================================
# 兼容两个位置：config/ 子目录（规范位）与数据目录根（历史位）。
# config/ 存在时优先（本地开发可用 sqlite 覆盖 doris）。
# 根目录经 get_user_workspace_dir 解析：JIUWENSWARM_DATA_DIR 优先
# （dataswarm_boot / 桌面隔离 / 多实例跟随数据目录），无 env 时回退 ~/.dataswarm。
def _datasource_config_path() -> Path:
    home = get_user_workspace_dir()
    for cand in (home / "config" / "datasource.yaml", home / "datasource.yaml"):
        if cand.is_file():
            return cand
    return home / "config" / "datasource.yaml"


_DATASOURCE_CONFIG = _datasource_config_path()


def env_orch_db_ref() -> str | None:
    """读环境变量 JIUWENSWARM_ORCH_DB（编排元数据库 legacy sqlite 覆盖）。

    供 workspace_context.current_workspace() 的 legacy 优先级使用：
    env 指向本地 sqlite 文件时，整个编排后端走 sqlite，不参与多工作空间解析。
    """
    env = os.environ.get("JIUWENSWARM_ORCH_DB", "").strip()
    if not env:
        return None
    return env if "://" in env else f"sqlite://{env}"


def default_db_ref() -> str | None:
    """读 ~/.jiuwenswarm/config/datasource.yaml 的 default_db 字段。返回 db-ref 或 None。"""
    if not _DATASOURCE_CONFIG.is_file():
        return None
    try:
        for line in _DATASOURCE_CONFIG.read_text(encoding="utf-8").splitlines():
            line = line.split("#", 1)[0].rstrip()
            m = re.match(r"^default_db\s*:\s*(.+)$", line.strip())
            if m:
                return m.group(1).strip().strip('"').strip("'")
    except OSError:
        pass
    return None


def metadata_db_ref(workspace_id: str | None = None) -> str | None:
    """读 config 的 metadata_db 字段（系统元数据库）。返回 db-ref 或 None。

    与 default_db_ref() 对称：default_db 指业务库，metadata_db 指系统元数据库
    （唯一一套 dw_* 表）。上层 skill 读它后传给底层 skill。
    """
    if workspace_id:
        from ..common import workspace_context

        return workspace_context.metadata_db_ref(workspace_id)
    if not _DATASOURCE_CONFIG.is_file():
        return None
    try:
        for line in _DATASOURCE_CONFIG.read_text(encoding="utf-8").splitlines():
            line = line.split("#", 1)[0].rstrip()
            m = re.match(r"^metadata_db\s*:\s*(.+)$", line.strip())
            if m:
                return m.group(1).strip().strip('"').strip("'")
    except OSError:
        pass
    return None


def business_db_ref(workspace_id: str | None = None) -> str | None:
    """Return the business database ref for a workspace.

    The no-argument form is the legacy ``default_db`` lookup.  Supplying a
    workspace id routes through the single workspace-context parser.
    """
    if workspace_id:
        from ..common import workspace_context

        return workspace_context.business_db_ref(workspace_id)
    return default_db_ref()


def _read_config_section(section: str) -> dict:
    """读 config 的 doris:/mysql: 段，返回 {host,port,user,password,database}。

    简单 YAML 解析（缩进 key: value），不引 PyYAML。section 缺失返回 {}。
    """
    if not _DATASOURCE_CONFIG.is_file():
        return {}
    out: dict = {}
    in_section = False
    try:
        for line in _DATASOURCE_CONFIG.read_text(encoding="utf-8").splitlines():
            raw = line.split("#", 1)[0].rstrip()
            if not raw.strip():
                continue
            stripped = raw.lstrip()
            indent = len(raw) - len(stripped)
            # 顶层 key（无缩进）：section 开始/结束标记
            if indent == 0:
                in_section = stripped.startswith(f"{section}:")
                continue
            if not in_section:
                continue
            m = re.match(r"^(\w+)\s*:\s*(.*)$", stripped)
            if m:
                k, v = m.group(1), m.group(2).strip()
                if v:
                    out[k] = v.strip("'").strip('"')
    except OSError:
        pass
    # 类型转换
    if "port" in out:
        try:
            out["port"] = int(out["port"])
        except ValueError:
            pass
    return out


def _resolve_db_ref(db_ref: str | None) -> str:
    """db_ref 为空时读 config 默认，再没有报错。"""
    if db_ref:
        return db_ref
    configured = default_db_ref()
    if configured:
        return configured
    raise ValueError(
        "db_ref 为空且 ~/.jiuwenswarm/config/datasource.yaml 未配置 default_db"
    )


# ==========================================================================
# db-ref 解析
# ==========================================================================
_SOURCE_CREDS_CACHE: dict[tuple[str, str, str, int, str], dict] = {}
_SOURCE_CREDENTIAL_LOOKUP: ContextVar[bool] = ContextVar("source_credential_lookup", default=True)


def _credential_scope() -> str:
    """Return the workspace identity that owns credential lookup/cache entries."""
    try:
        from ..common import workspace_context

        return workspace_context.current_workspace().workspace_id
    except Exception:
        return ""


def _lookup_source_credentials(db_type: str, host: str, port: int, database: str) -> dict:
    """工作空间元库 dw_datasources 表按连接四元组查 UI 源的独立凭据。

    UI 建的源（工作空间元库 dw_datasources 表）各带一套 user/password，与全局
    doris: 段无关；完整 db-ref（doris://host:port/db）原本凭据为空，这里补齐后
    Engine URL 才能带认证。正/负结果均入进程内缓存（CRUD 后失效），避免每次
    parse 都遍历空间元库查库。
    """
    if not _SOURCE_CREDENTIAL_LOOKUP.get():
        return {}
    scope = _credential_scope()
    key = (scope, db_type, host, port, database)
    if key in _SOURCE_CREDS_CACHE:
        return _SOURCE_CREDS_CACHE[key]
    # 懒导入避免环：db_connector ← datasource.store ← orchestration.db ← workspace_context ← db_connector
    from dataswarm.knowledge.engine.datasource import store as _ds_store

    creds = _ds_store.find_credentials(
        db_type, host, port, database, workspace_id=scope or None
    )
    _SOURCE_CREDS_CACHE[key] = creds
    return creds


def invalidate_source_credentials_cache() -> None:
    """UI 数据源 CRUD 后清缓存（datasource service 调用，保证凭据立即生效）。

    同时 dispose 全部池化关系库 Engine：完整形态 ref 的 Engine URL 在建池时
    已固化了凭据，只清凭据缓存不改池，旧连接会继续用旧凭据直至被 recycle。
    """
    _SOURCE_CREDS_CACHE.clear()
    for key, eng in list(_ENGINES.items()):
        if "|rw" not in key and "|ro" not in key:
            continue
        try:
            ref = key.rsplit("|", 1)[0]
            if codec_for(parse_db_ref(ref)["type"]).uses_pool:
                _ENGINES.pop(key, None)
                eng.dispose()
        except Exception:
            pass


# ==========================================================================
# duckdb:// 文件源 ref（CSV/Excel 等文件数据源，DuckDB 引擎）
# ==========================================================================
def _duckdb_table_name(source_type: str, location: str) -> str:
    """location → 合法 VIEW 名（与 DuckDBConnector._prepare 校验一致）。

    单文件取 stem（orders.csv → orders）；目录/S3 取 data。
    非法标识符（数字开头/特殊字符）回退 data，保证 ref 稳定可比较。
    目录场景此值仅作 ref 兼容字段——csv 目录的实际视图集由
    DuckDBConnector._datasets() 实时 glob 决定（每文件一视图）。
    """
    name = ""
    if "://" not in location:
        name = Path(location).stem
    name = re.sub(r"[^A-Za-z0-9_]", "", name or "")
    if not name or not name[0].isalpha():
        return "data"
    return name


def build_file_source_ref(source_type: str, location: str, table_name: str | None = None,
                          sheet: str | None = None) -> str:
    """构造 duckdb:// 文件源 ref。

    格式：duckdb://<quoted-location>?source_type=csv&table_name=x
    location 编码用 quote(safe=":/\\")——Windows 盘符、目录、s3:// 嵌套、
    中文/空格均安全往返。解析见 _parse_duckdb_ref（不用 urlparse，防 D: 被当 netloc）。
    ``sheet``（Excel 工作表）进入 ref：同一工作簿按不同工作表注册的两个源必须是两个 ref，
    否则按 ref 回查注册配置时会互相串用；未指定工作表时 ref 与原格式一致。
    """
    source_type = str(source_type or "").strip().lower()
    location = str(location or "").strip()
    if not source_type:
        raise ValueError("source_type is required for file source ref")
    if not location:
        raise ValueError("location is required for file source ref")
    table = str(table_name or "").strip() or _duckdb_table_name(source_type, location)
    safe = ":/\\"
    ref = (
        f"duckdb://{quote(location, safe=safe)}"
        f"?source_type={quote(source_type)}&table_name={quote(table)}"
    )
    sheet = str(sheet or "").strip()
    return f"{ref}&sheet={quote(sheet, safe='')}" if sheet else ref


def _parse_duckdb_ref(rest: str) -> dict:
    """duckdb ref 的 rest → spec。rest 形如 <quoted-location>?source_type=csv&table_name=x。

    query 用首个 '?' 切分（location 内 '?' 已被 quote 转义成 %3F，不会误切）。
    database 字段 = location 文件/目录名，供 _dao_db_name /
    validate_business_database_name / 前端 /databases/{db_name} 对齐。
    """
    raw_location, _, query_part = rest.partition("?")
    params: dict[str, str] = {}
    if query_part:
        for pair in query_part.split("&"):
            key, _, value = pair.partition("=")
            if key:
                params[key] = unquote(value)
    location = unquote(raw_location)
    source_type = params.get("source_type") or "csv"
    table_name = params.get("table_name") or _duckdb_table_name(source_type, location)
    if not location:
        raise ValueError("duckdb:// ref 缺少 location")
    spec = {
        "type": "duckdb",
        "location": location,
        "source_type": source_type,
        "table_name": table_name,
        "database": Path(location).name,
    }
    if params.get("sheet"):
        spec["sheet"] = params["sheet"]
    return spec


# ==========================================================================
# db-ref codec
# ==========================================================================
# 解析、连接及元数据接口统一委托 codec，避免新增类型在不同治理入口被误路由。


@register_ref_codec
class SqliteRefCodec(RefCodec):
    """sqlite：单文件库，无凭据。"""

    scheme = "sqlite"
    dialect = "sqlite"

    def decode(self, rest: str, db_ref: str) -> dict:
        # sqlite://path/to/x.db → rest 是路径。
        # Windows 绝对路径形如 sqlite:///D:/job/... 时 rest='/D:/...'，
        # Path('/D:/...') 在 Windows 解析为相对路径 D:job（吞斜杠）→ 规整成 D:/...。
        if len(rest) >= 3 and rest[0] == "/" and rest[2] == ":":
            rest = rest[1:]
        # 保留子类 scheme，供下游按真实类型路由。
        return {"type": self.scheme, "path": rest}

    def engine_url(self, spec: dict, read_only: bool) -> str:
        p = Path(spec["path"]).expanduser().resolve()
        # SQLAlchemy sqlite URL：三斜杠 + 绝对路径（Windows 盘符 D:/... 也合法）。
        # 用 str(p).replace('\\','/') 规整，避免 as_posix() 在 Windows 绝对盘符路径上吞斜杠。
        path_str = str(p).replace("\\", "/")
        url = f"sqlite:///{path_str}"
        if read_only:
            # SQLite readonly via query param（SQLAlchemy sqlite dialect 支持 mode=ro）
            url = f"{url}?mode=ro"
        return url

    def connect_direct(self, spec: dict, read_only: bool):
        p = Path(spec["path"]).expanduser().resolve()
        if read_only:
            uri = f"file:{p.as_posix()}?mode=ro"
            conn = sqlite3.connect(uri, uri=True, timeout=30)
        else:
            conn = sqlite3.connect(str(p), timeout=30)
        conn.row_factory = sqlite3.Row
        return conn, {"type": "sqlite", "path": str(p), "read_only": read_only}

    def tables_sql(self) -> str:
        return (
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name NOT LIKE 'sqlite_%' ORDER BY name"
        )

    def describe_sql(self, table: str) -> str:
        return f'PRAGMA table_info("{table}")'

    def map_columns(self, rows) -> list[dict]:
        # PRAGMA table_info: cid, name, type, notnull, dflt_value, pk
        return [
            {"name": r[1], "type": r[2], "null": r[3] == 1, "pk": bool(r[5])}
            for r in rows
        ]

    def read_indexes(self, cur, table: str) -> list[dict]:
        indexes: list[dict] = []
        cur.execute(f'PRAGMA index_list("{table}")')
        for idx in cur.fetchall():
            idx_name = idx[1]
            unique = idx[2] == 1
            cur.execute(f'PRAGMA index_info("{idx_name}")')
            # PRAGMA index_info: (seqno, cid, name) — name 在 index 2
            cols = [r[2] for r in cur.fetchall()]
            indexes.append({"name": idx_name, "columns": cols, "unique": unique})
        return indexes

    def read_create_sql(self, cur, table: str) -> str:
        cur.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (table,)
        )
        row = cur.fetchone()
        return row[0] if row else ""

    def post_connect(self, conn, read_only: bool) -> None:
        conn.row_factory = sqlite3.Row


class _MySQLProtocolRefCodec(RefCodec):
    """MySQL 线协议族基类。

    族成员只需声明 scheme / dialect / 默认端口 / 环境变量前缀——
    同族引擎通过 scheme、默认端口和环境变量前缀复用连接逻辑。
    """

    dialect = "mysql"
    default_port = 3306
    env_prefix = "MYSQL"
    #: config 段名；缺省与 scheme 同名。
    config_section = ""

    @property
    def section(self) -> str:
        return self.config_section or self.scheme

    def decode(self, rest: str, db_ref: str) -> dict:
        # <scheme>://host:port/db 或 <scheme>://（空 rest 用 config 段补全，没有再读环境变量）
        # <scheme>://dbname（无 / 无 :）：指针自带库名，凭据仍从 config 段读
        # <scheme>://meta 特殊标记：用 config 的 metadata_database 而非 database（同集群不同 schema）
        scheme = self.scheme
        meta_flag = rest.strip() == "meta"
        body = "" if meta_flag else rest
        if not body or "/" not in body:
            # 1. config 的对应段（固定配置，优先）
            cfg = _read_config_section(self.section)
            # 2. 环境变量补全
            prefix = self.env_prefix
            host = cfg.get("host") or os.environ.get(f"{prefix}_HOST", "")
            port = (
                cfg.get("port")
                or int(os.environ.get(f"{prefix}_PORT", "0") or 0)
                or self.default_port
            )
            user = cfg.get("user") or os.environ.get(f"{prefix}_USER", "")
            password = cfg.get("password") or os.environ.get(f"{prefix}_PASSWORD", "")
            # meta 标记用 metadata_database；指针自带库名（body 非空）用 body；
            # 空指针 <scheme>:// 用 config database
            if meta_flag:
                database = cfg.get("metadata_database") or os.environ.get(
                    f"{prefix}_METADATA_DATABASE", ""
                )
                if not database:
                    raise ValueError(
                        f"{scheme}://meta 需 config {self.section}.metadata_database 配置元数据库 schema"
                    )
            elif body:
                database = body
            else:
                database = cfg.get("database") or os.environ.get(
                    f"{prefix}_DATABASE", ""
                )
            if not host:
                raise ValueError(
                    f"{scheme}:// 需 config {self.section}: 段 或环境变量 {prefix}_HOST，或完整 db-ref"
                )
            return {
                "type": scheme,
                "host": host,
                "port": int(port) if port else self.default_port,
                "user": user,
                "password": password,
                "database": database,
                "is_metadata": meta_flag,
            }
        # host:port/db
        host_port, _, db = body.partition("/")
        host, _, port = host_port.partition(":")
        resolved_port = int(port) if port else self.default_port
        spec = {
            "type": scheme,
            "host": host,
            "port": resolved_port,
            "user": "",
            "password": "",
            "database": db,
        }
        # UI 管理的源（sources: 段）：完整 ref 凭据为空，按连接四元组匹配补齐
        creds = _lookup_source_credentials(scheme, host, resolved_port, db)
        if creds:
            spec.update(creds)
        return spec

    def engine_url(self, spec: dict, read_only: bool) -> str:
        from urllib.parse import quote_plus

        user = spec.get("user") or ""
        pwd = spec.get("password") or ""
        if not user:
            # 与 connect_direct 的 pymysql 直连路径同源兜底：spec 未带凭据时从
            # config 段 + env（DORIS_USER/MYSQL_USER 等）补齐。否则 URL 无 auth
            # 段，pymysql 回退当前系统用户名 → Access denied（2026-10-10 MySQL
            # 元库 e2e 实测：user='ZhuanZ1' 被拒）。
            resolved = _resolve_mysql_env(spec, default_prefix=self.env_prefix)
            user = resolved.get("user") or ""
            pwd = resolved.get("password") or ""
        auth = f"{quote_plus(user, safe='')}:{quote_plus(pwd, safe='')}@" if user else ""
        host = spec.get("host", "")
        port = spec.get("port") or self.default_port
        db = spec.get("database") or ""
        return f"mysql+pymysql://{auth}{host}:{port}/{db}?charset=utf8mb4"

    def connect_direct(self, spec: dict, read_only: bool):
        if pymysql is None:
            raise ImportError("pymysql 未安装，请 uv pip install pymysql")
        a = _resolve_mysql_env(spec, default_prefix=self.env_prefix)
        conn = pymysql.connect(**a)
        return conn, {"type": spec["type"], **{k: v for k, v in a.items() if k != "password"}}

    def tables_sql(self) -> str:
        return "SHOW TABLES"

    def describe_sql(self, table: str) -> str:
        return f"DESCRIBE `{table}`"

    def map_columns(self, rows) -> list[dict]:
        # Doris/MySQL DESCRIBE: Field/Type/Null/Key/Default/Extra
        #
        # ``pk`` 必须显式给出：下游 knowledge/schema_candidates._is_pk 读的是
        # ``pk``，只回 ``key`` 的话 MySQL/Doris 源的主键列恒判为非主键，会漏进
        # 术语候选（Doris 是已放开类型，这是实打实的线上行为）。``key`` 保留，
        # 既有读它的调用点不受影响。
        return [
            {
                "name": r[0],
                "type": r[1],
                "null": r[2] == "YES",
                "key": r[3],
                "pk": str(r[3] or "").upper() == "PRI",
            }
            for r in rows
        ]

    def read_indexes(self, cur, table: str) -> list[dict]:
        cur.execute(f"SHOW INDEX FROM {quoted_table_identifier(table, self.dialect)}")
        seen: dict[str, dict] = {}
        for r in cur.fetchall():
            idx_name = r[2]  # Key_name
            col = r[4]  # Column_name
            non_unique = r[1]  # Non_unique
            if idx_name not in seen:
                seen[idx_name] = {
                    "name": idx_name,
                    "columns": [],
                    "unique": not non_unique,
                }
            seen[idx_name]["columns"].append(col)
        return list(seen.values())

    def read_create_sql(self, cur, table: str) -> str:
        cur.execute(f"SHOW CREATE TABLE {quoted_table_identifier(table, self.dialect)}")
        row = cur.fetchone()
        # SHOW CREATE TABLE: (Table, Create Table)；单列返回时退回 row[0]
        # （保留原实现的兜底，Doris 某些版本只回一列）
        if not row:
            return ""
        return row[1] if len(row) > 1 else row[0]


@register_ref_codec
class MySQLRefCodec(_MySQLProtocolRefCodec):
    scheme = "mysql"


@register_ref_codec
class DorisRefCodec(_MySQLProtocolRefCodec):
    scheme = "doris"
    dialect = "doris"
    default_port = 9030
    env_prefix = "DORIS"

    def session_setup(self, cur, read_only: bool) -> None:
        if read_only:
            return
        # Doris 严格插入模式下单行类型不匹配会整批失败；编排写入放宽为非严格。
        cur.execute("SET enable_insert_strict = false")


#: 数据源 Schema 字段只接受单个标识符；含空白、逗号、引号或反斜杠的值会破坏 libpq options。
from dataswarm.knowledge.engine.access.connection_options import pg_search_path_options  # noqa: E402,F401


class _PostgresProtocolRefCodec(RefCodec):
    """PostgreSQL 协议族的连接和元数据实现。

    子类声明 scheme、默认端口和环境变量前缀；Hologres 复用该协议路径，
    其原厂目录与认证差异仍需独立验收。
    """

    dialect = "postgres"
    default_port = 5432
    env_prefix = "POSTGRES"
    config_section = ""

    @property
    def section(self) -> str:
        return self.config_section or self.scheme

    def decode(self, rest: str, db_ref: str) -> dict:
        # 与 MySQL 族同构：host:port/db ｜ 空 rest 走 config/env 补全 ｜
        # 自带库名 ｜ meta 标记取 metadata_database。
        scheme = self.scheme
        meta_flag = rest.strip() == "meta"
        body = "" if meta_flag else rest
        if not body or "/" not in body:
            cfg = _read_config_section(self.section)
            prefix = self.env_prefix
            host = cfg.get("host") or os.environ.get(f"{prefix}_HOST", "")
            port = (
                cfg.get("port")
                or int(os.environ.get(f"{prefix}_PORT", "0") or 0)
                or self.default_port
            )
            user = cfg.get("user") or os.environ.get(f"{prefix}_USER", "")
            password = cfg.get("password") or os.environ.get(f"{prefix}_PASSWORD", "")
            if meta_flag:
                database = cfg.get("metadata_database") or os.environ.get(
                    f"{prefix}_METADATA_DATABASE", ""
                )
                if not database:
                    raise ValueError(
                        f"{scheme}://meta 需 config {self.section}.metadata_database "
                        f"配置元数据库 schema"
                    )
            elif body:
                database = body
            else:
                database = cfg.get("database") or os.environ.get(f"{prefix}_DATABASE", "")
            if not host:
                raise ValueError(
                    f"{scheme}:// 需 config {self.section}: 段 或环境变量 "
                    f"{prefix}_HOST，或完整 db-ref"
                )
            spec = {
                "type": scheme,
                "host": host,
                "port": int(port) if port else self.default_port,
                "user": user,
                "password": password,
                "database": database,
                "is_metadata": meta_flag,
            }
            if cfg.get("schema"):
                spec["schema"] = cfg["schema"]
            return spec
        host_port, _, db = body.partition("/")
        host, _, port = host_port.partition(":")
        resolved_port = int(port) if port else self.default_port
        spec = {
            "type": scheme,
            "host": host,
            "port": resolved_port,
            "user": "",
            "password": "",
            "database": db,
        }
        creds = _lookup_source_credentials(scheme, host, resolved_port, db)
        if creds:
            spec.update(creds)
        return spec

    def engine_url(self, spec: dict, read_only: bool) -> str:
        from urllib.parse import quote_plus

        user = spec.get("user") or ""
        pwd = spec.get("password") or ""
        if not user:
            cfg = _read_config_section(self.section)
            prefix = self.env_prefix
            user = cfg.get("user") or os.environ.get(f"{prefix}_USER", "")
            pwd = cfg.get("password") or os.environ.get(f"{prefix}_PASSWORD", "")
        auth = f"{quote_plus(user, safe='')}:{quote_plus(pwd, safe='')}@" if user else ""
        host = spec.get("host", "")
        port = spec.get("port") or self.default_port
        db = spec.get("database") or ""
        options = pg_search_path_options(spec.get("schema"))
        query = f"?options={quote_plus(options, safe='')}" if options else ""
        return f"postgresql+psycopg://{auth}{host}:{port}/{db}{query}"

    def connect_direct(self, spec: dict, read_only: bool):
        try:
            import psycopg
        except ImportError as exc:
            raise ImportError(
                "psycopg 未安装，请 pip install 'jiuwenswarm[ds-postgres]'"
            ) from exc
        user = spec.get("user") or ""
        pwd = spec.get("password") or ""
        if not user:
            # 与 engine_url 同源兜底：spec 未带凭据时从 config 段 + env 补齐。
            # 否则 user 为空，libpq 回退当前系统用户名，可能报 role 不存在。
            # does not exist（2026-10-22 实测）。MySQL 族早有这个护栏，PG 族
            # 当初漏了同一条。
            cfg = _read_config_section(self.section)
            prefix = self.env_prefix
            user = cfg.get("user") or os.environ.get(f"{prefix}_USER", "")
            pwd = cfg.get("password") or os.environ.get(f"{prefix}_PASSWORD", "")
        kwargs = {
            "host": spec.get("host") or "",
            "port": int(spec.get("port") or self.default_port),
            "user": user,
            "password": pwd,
            "dbname": spec.get("database") or "",
            "connect_timeout": 10,
        }
        options = []
        if read_only:
            # 服务端只读事务：比依赖 SQL 护栏多一层兜底（护栏在应用层，这条在库层）
            options.append("-c default_transaction_read_only=on")
        search_path = pg_search_path_options(spec.get("schema"))
        if search_path:
            options.append(search_path)
        if options:
            kwargs["options"] = " ".join(options)
        conn = psycopg.connect(**kwargs)
        return conn, {"type": spec["type"], **{k: v for k, v in kwargs.items()
                                               if k != "password"}}

    def session_setup(self, cur, read_only: bool) -> None:
        # 保留公共会话初始化钩子；当前不覆盖服务器 search_path。
        return None

    def tables_sql(self) -> str:
        # Preserve schema and case: a database may contain identically named
        # tables outside search_path as well as quoted mixed-case tables.
        return (
            "SELECT format('%I.%I', table_schema, table_name) FROM information_schema.tables "
            "WHERE table_schema NOT IN ('pg_catalog', 'information_schema') "
            "AND table_type = 'BASE TABLE' ORDER BY table_schema, table_name"
        )

    def describe_sql(self, table: str) -> str:
        # 列、类型、可空、注释、是否主键一次取齐（主键与注释是 0 批尾项补的字段）。
        safe = quoted_table_identifier(table, self.dialect).replace("'", "''")
        return (
            "SELECT c.column_name, c.data_type, c.is_nullable, c.column_default, "
            "       COALESCE(d.description, ''), "
            "       COALESCE(k.is_pk, false) "
            "FROM information_schema.columns c "
            "JOIN pg_class t ON t.relname = c.table_name "
            "JOIN pg_namespace n ON n.oid = t.relnamespace "
            "     AND n.nspname = c.table_schema "
            "LEFT JOIN pg_description d ON d.objoid = t.oid "
            "     AND d.objsubid = c.ordinal_position "
            "LEFT JOIN ( "
            "  SELECT a.attname, true AS is_pk "
            "  FROM pg_index i "
            "  JOIN pg_attribute a ON a.attrelid = i.indrelid "
            "       AND a.attnum = ANY(i.indkey) "
            f"  WHERE i.indrelid = '{safe}'::regclass AND i.indisprimary "
            ") k ON k.attname = c.column_name "
            f"WHERE t.oid = '{safe}'::regclass "
            "ORDER BY c.ordinal_position"
        )

    def map_columns(self, rows) -> list[dict]:
        return [
            {
                "name": r[0],
                "type": r[1],
                "null": str(r[2]).upper() == "YES",
                "default": r[3],
                "comment": r[4] or "",
                "pk": bool(r[5]),
            }
            for r in rows
        ]

    def read_indexes(self, cur, table: str) -> list[dict]:
        safe = quoted_table_identifier(table, self.dialect).replace("'", "''")
        cur.execute(
            "SELECT i.relname, ix.indisunique, a.attname "
            "FROM pg_index ix "
            "JOIN pg_class i ON i.oid = ix.indexrelid "
            "JOIN pg_attribute a ON a.attrelid = ix.indrelid "
            "     AND a.attnum = ANY(ix.indkey) "
            f"WHERE ix.indrelid = '{safe}'::regclass "
            "ORDER BY i.relname, a.attnum"
        )
        seen: dict[str, dict] = {}
        for name, unique, col in cur.fetchall():
            entry = seen.setdefault(
                name, {"name": name, "columns": [], "unique": bool(unique)}
            )
            entry["columns"].append(col)
        return list(seen.values())

    def read_create_sql(self, cur, table: str) -> str:
        # PG 没有 SHOW CREATE TABLE；按列定义合成——有 DDL 才能喂给建模/NL2SQL。
        cur.execute(self.describe_sql(table))
        cols = self.map_columns(cur.fetchall())
        if not cols:
            return ""
        from dataswarm.knowledge.engine.access.dialect_registry import quote_ident

        lines = [f'CREATE TABLE {quoted_table_identifier(table, self.dialect)} (']
        for i, c in enumerate(cols):
            tail = "," if i < len(cols) - 1 else ""
            nn = "" if c["null"] else " NOT NULL"
            pk = " PRIMARY KEY" if c["pk"] else ""
            lines.append(f'  {quote_ident(self.dialect, c["name"])} {c["type"]}{nn}{pk}{tail}')
        lines.append(");")
        return "\n".join(lines)


@register_ref_codec
class PostgresRefCodec(_PostgresProtocolRefCodec):
    scheme = "postgresql"


@register_ref_codec
class PostgresShortRefCodec(_PostgresProtocolRefCodec):
    """``postgres://`` 短 scheme 别名（libpq / SQLAlchemy 通用写法）。"""

    scheme = "postgres"
    config_section = "postgresql"


@register_ref_codec
class HologresRefCodec(_PostgresProtocolRefCodec):
    """阿里云 Hologres：PG 线协议，默认端口 80。"""

    scheme = "hologres"
    default_port = 80
    env_prefix = "HOLOGRES"


class _ServerCredentialRefCodec(RefCodec):
    """服务器 ref 解码和凭据解析，供 SQL Server codec 使用。

    统一处理配置与环境补全、meta 标记及完整连接四元组的凭据查找。
    MySQL/PostgreSQL 保留各自 codec 的解码实现。
    """

    default_port = 0
    env_prefix = ""
    config_section = ""

    @property
    def section(self) -> str:
        return self.config_section or self.scheme

    def _extra_spec(self, cfg: dict) -> dict:
        """子类补充的 spec 字段，例如驱动和认证模式。"""
        return {}

    def decode(self, rest: str, db_ref: str) -> dict:
        scheme = self.scheme
        meta_flag = rest.strip() == "meta"
        body = "" if meta_flag else rest
        if not body or "/" not in body:
            cfg = _read_config_section(self.section)
            prefix = self.env_prefix
            host = cfg.get("host") or os.environ.get(f"{prefix}_HOST", "")
            port = (
                cfg.get("port")
                or int(os.environ.get(f"{prefix}_PORT", "0") or 0)
                or self.default_port
            )
            user = cfg.get("user") or os.environ.get(f"{prefix}_USER", "")
            password = cfg.get("password") or os.environ.get(f"{prefix}_PASSWORD", "")
            if meta_flag:
                database = cfg.get("metadata_database") or os.environ.get(
                    f"{prefix}_METADATA_DATABASE", ""
                )
                if not database:
                    raise ValueError(
                        f"{scheme}://meta 需 config {self.section}.metadata_database "
                        f"配置元数据库 schema"
                    )
            elif body:
                database = body
            else:
                database = cfg.get("database") or os.environ.get(f"{prefix}_DATABASE", "")
            if not host:
                raise ValueError(
                    f"{scheme}:// 需 config {self.section}: 段 或环境变量 "
                    f"{prefix}_HOST，或完整 db-ref"
                )
            return {
                "type": scheme,
                "host": host,
                "port": int(port) if port else self.default_port,
                "user": user,
                "password": password,
                "database": database,
                "is_metadata": meta_flag,
                **self._extra_spec(cfg),
            }
        host_port, _, db = body.partition("/")
        host, _, port = host_port.partition(":")
        resolved_port = int(port) if port else self.default_port
        spec = {
            "type": scheme,
            "host": host,
            "port": resolved_port,
            "user": "",
            "password": "",
            "database": db,
            **self._extra_spec(_read_config_section(self.section)),
        }
        creds = _lookup_source_credentials(scheme, host, resolved_port, db)
        if creds:
            spec.update(creds)
        return spec

    def _credentials(self, spec: dict) -> tuple[str, str]:
        """为池化 URL 和直接连接提供一致的凭据补全结果。

        两条连接路径必须使用同一来源，避免直连缺失用户时回退到系统身份。
        """
        user = spec.get("user") or ""
        pwd = spec.get("password") or ""
        if not user:
            cfg = _read_config_section(self.section)
            prefix = self.env_prefix
            user = cfg.get("user") or os.environ.get(f"{prefix}_USER", "")
            pwd = cfg.get("password") or os.environ.get(f"{prefix}_PASSWORD", "")
        return user, pwd


from dataswarm.knowledge.engine.access.connection_options import sqlserver_tls_options  # noqa: E402,F401


@register_ref_codec
class SqlServerRefCodec(_ServerCredentialRefCodec):
    """SQL Server 连接与 sys 目录元数据实现。

    pyodbc 依赖系统 ODBC Driver 17/18；标识符使用方括号，注释读取
    sys.extended_properties，分页使用 OFFSET/FETCH。验收覆盖 LocalDB/ODBC 17，
    以及 Linux 上 SQL Server 2022 远端 TCP + SQL 认证 + ODBC 18 TLS（自签证书经
    TrustServerCertificate 连通）。
    """

    scheme = "sqlserver"
    dialect = "tsql"
    default_port = 1433
    env_prefix = "MSSQL"
    #: 裸名在 T-SQL 里落到用户的默认 schema（默认为 dbo）；跨 schema 同名时按它优先。
    default_schema = "dbo"

    #: ODBC 驱动名；容器镜像里装的是哪个版本就改这里（也可由 config 覆盖）。
    default_odbc_driver = "ODBC Driver 18 for SQL Server"

    def _extra_spec(self, cfg: dict) -> dict:
        driver = cfg.get("driver") or os.environ.get("MSSQL_ODBC_DRIVER", "")
        return {
            "driver": driver,
            "trusted_connection": cfg.get("trusted_connection", os.environ.get("MSSQL_TRUSTED_CONNECTION", "")),
            "encrypt": cfg.get("encrypt", os.environ.get("MSSQL_ENCRYPT", "")),
            "trust_server_certificate": cfg.get(
                "trust_server_certificate", os.environ.get("MSSQL_TRUST_SERVER_CERTIFICATE", "")),
        }

    def engine_url(self, spec: dict, read_only: bool) -> str:
        from sqlalchemy.engine import URL

        trusted = str(spec.get("trusted_connection", "")).strip().lower() in {"true", "1", "yes"}
        user, pwd = (None, None) if trusted else self._credentials(spec)
        host = spec.get("host", "")
        port = None if "\\" in host else int(spec.get("port") or self.default_port)
        db = spec.get("database") or ""
        driver = spec.get("driver") or self.default_odbc_driver
        url_query = {"driver": driver}
        if trusted:
            url_query["Trusted_Connection"] = "yes"
        if read_only:
            url_query["ApplicationIntent"] = "ReadOnly"
        url_query.update(sqlserver_tls_options(spec))
        return URL.create(
            "mssql+pyodbc", username=user, password=pwd, host=host,
            port=port, database=db, query=url_query,
        ).render_as_string(hide_password=False)

    def connect_direct(self, spec: dict, read_only: bool):
        try:
            import pyodbc
        except ImportError as exc:
            raise ImportError(
                "pyodbc 未安装，请 pip install 'jiuwenswarm[ds-sqlserver]'；"
                "另需系统安装 Microsoft ODBC Driver 18"
            ) from exc
        trusted = str(spec.get("trusted_connection", "")).strip().lower() in {"true", "1", "yes"}
        user, pwd = ("", "") if trusted else self._credentials(spec)
        driver = spec.get("driver") or self.default_odbc_driver
        host = spec.get("host", "")
        server = host if "\\" in host else f"{host},{int(spec.get('port') or self.default_port)}"

        def odbc_value(value):
            return "{" + str(value).replace("}", "}}") + "}"

        conn_str = (
            f"DRIVER={odbc_value(driver)};"
            f"SERVER={odbc_value(server)};"
            f"DATABASE={odbc_value(spec.get('database') or '')};"
        )
        conn_str += "Trusted_Connection=yes;" if trusted else f"UID={odbc_value(user)};PWD={odbc_value(pwd)};"
        if read_only:
            conn_str += "ApplicationIntent=ReadOnly;"
        conn_str += "".join(f"{key}={value};" for key, value in sqlserver_tls_options(spec).items())
        conn = pyodbc.connect(conn_str, timeout=10)
        return conn, {"type": spec["type"], "host": spec.get("host", ""),
                      "port": int(spec.get("port") or self.default_port),
                      "user": user, "database": spec.get("database") or "",
                      "driver": driver}

    def tables_sql(self) -> str:
        return (
            "SELECT QUOTENAME(s.name) + '.' + QUOTENAME(t.name) "
            "FROM sys.tables t JOIN sys.schemas s ON s.schema_id = t.schema_id "
            "WHERE t.is_ms_shipped = 0 ORDER BY s.name, t.name"
        )

    def describe_sql(self, table: str) -> str:
        safe = quoted_table_identifier(table, self.dialect).replace("'", "''")
        # 注释取 sys.extended_properties 的 MS_Description（T-SQL 无列内 COMMENT）。
        return (
            "SELECT c.name, ty.name, c.is_nullable, d.definition, "
            "COALESCE(CONVERT(nvarchar(max), ep.value), '') AS col_comment, "
            "CASE WHEN EXISTS (SELECT 1 FROM sys.indexes i "
            "  JOIN sys.index_columns ic ON ic.object_id = i.object_id AND ic.index_id = i.index_id "
            "  WHERE i.object_id = c.object_id AND i.is_primary_key = 1 AND ic.column_id = c.column_id) "
            "THEN 1 ELSE 0 END AS is_pk, c.max_length, c.precision, c.scale "
            "FROM sys.columns c JOIN sys.types ty ON ty.user_type_id = c.user_type_id "
            "LEFT JOIN sys.default_constraints d ON d.object_id = c.default_object_id "
            "LEFT JOIN sys.extended_properties ep "
            "  ON ep.class = 1 AND ep.major_id = c.object_id AND ep.minor_id = c.column_id "
            "  AND ep.name = 'MS_Description' "
            f"WHERE c.object_id = OBJECT_ID(N'{safe}') "
            "ORDER BY c.column_id"
        )

    def map_columns(self, rows) -> list[dict]:
        return [
            {
                "name": r[0],
                "type": self._column_type(r),
                "null": r[2] is True or r[2] == 1 or str(r[2]).upper() == "YES",
                "default": r[3],
                "comment": (r[4] or "").strip(),
                "pk": bool(r[5]),
            }
            for r in rows
        ]

    @staticmethod
    def _column_type(row) -> str:
        data_type = str(row[1])
        if len(row) < 9:
            return data_type
        max_length, precision, scale = row[6:9]
        if data_type.lower() in {"varchar", "char", "varbinary", "binary", "nvarchar", "nchar"}:
            if max_length == -1:
                length = "max"
            elif data_type.lower() in {"nvarchar", "nchar"}:
                length = max_length // 2
            else:
                length = max_length
            return f"{data_type}({length})"
        if data_type.lower() in {"decimal", "numeric"}:
            return f"{data_type}({precision},{scale})"
        if data_type.lower() in {"time", "datetime2", "datetimeoffset"}:
            return f"{data_type}({scale})"
        return data_type

    def read_indexes(self, cur, table: str) -> list[dict]:
        safe = quoted_table_identifier(table, self.dialect).replace("'", "''")
        cur.execute(
            "SELECT i.name, i.is_unique, c.name "
            "FROM sys.indexes i "
            "JOIN sys.index_columns ic "
            "  ON ic.object_id = i.object_id AND ic.index_id = i.index_id "
            "JOIN sys.columns c "
            "  ON c.object_id = ic.object_id AND c.column_id = ic.column_id "
            f"WHERE i.object_id = OBJECT_ID(N'{safe}') AND i.name IS NOT NULL "
            "AND ic.is_included_column = 0 AND ic.key_ordinal > 0 "
            "ORDER BY i.name, ic.key_ordinal"
        )
        seen: dict[str, dict] = {}
        for name, unique, col in cur.fetchall():
            entry = seen.setdefault(
                name, {"name": name, "columns": [], "unique": bool(unique)}
            )
            entry["columns"].append(col)
        return list(seen.values())

    def read_create_sql(self, cur, table: str) -> str:
        # T-SQL 没有 SHOW CREATE TABLE，按列定义合成。
        cur.execute(self.describe_sql(table))
        cols = self.map_columns(cur.fetchall())
        if not cols:
            return ""
        from dataswarm.knowledge.engine.access.dialect_registry import quote_ident as _quote

        lines = []
        for c in cols:
            nn = "" if c["null"] else " NOT NULL"
            lines.append(f'  {_quote(self.dialect, c["name"])} {c["type"]}{nn}')
        primary_key = [_quote(self.dialect, c["name"]) for c in cols if c["pk"]]
        if primary_key:
            lines.append(f"  PRIMARY KEY ({', '.join(primary_key)})")
        return f"CREATE TABLE {quoted_table_identifier(table, self.dialect)} (\n" + ",\n".join(lines) + "\n);"


@register_ref_codec
class MongoDbRefCodec(RefCodec):
    """MongoDB 自管 I/O codec，将集合和采样结构适配为 tables/schema。

    schema 保留 presence 和类型漂移信息，列集可能因采样而不完整。
    凭据不进入 ref，由保存的配置、mongodb 配置段或环境变量补齐。
    """

    scheme = "mongodb"
    dialect = "duckdb"  # 查询跑在物化后的 DuckDB 表上
    uses_pool = False
    target_engine = "sampled"  # scan 通道能力声明（sample_rows 分流依据）
    default_port = 27017

    def decode(self, rest: str, db_ref: str) -> dict:
        host_port, _, database = rest.partition("/")
        host, _, port = host_port.partition(":")
        cfg = _read_config_section(self.scheme)
        if not database:
            database = cfg.get("database") or os.environ.get("MONGODB_DATABASE", "")
        if not database:
            raise ValueError(
                "mongodb:// ref 缺少库名，且 config mongodb: 段与 "
                "MONGODB_DATABASE 均未配置"
            )
        return {
            "type": self.scheme,
            "host": host or cfg.get("host") or "127.0.0.1",
            "port": int(port) if port else (cfg.get("port") or self.default_port),
            "database": database,
            "user": cfg.get("user") or os.environ.get("MONGODB_USER", ""),
            "password": cfg.get("password") or os.environ.get("MONGODB_PASSWORD", ""),
        }

    def _connector(self, spec: dict):
        from dataswarm.knowledge.engine.access.connectors.base import SourceDefinition, get_engine

        source = SourceDefinition(
            source_id=f"ref:mongodb://{spec.get('host')}/{spec.get('database')}",
            source_type=self.scheme,
            name=spec.get("database") or "mongodb",
            engine="sampled",
            config=spec.get("_source_config") if spec.get("_source_config") is not None else {
                "host": spec.get("host"),
                "port": spec.get("port"),
                "database": spec.get("database"),
                "user": spec.get("user") or "",
                "password": spec.get("password") or "",
            },
        )
        return get_engine("sampled")(source)

    def query(self, spec: dict, sql: str, params=None, limit: int = 100) -> dict:
        connector = self._connector(spec)
        try:
            return connector.query(sql, params=params, limit=limit)
        finally:
            connector.close()

    def meta(self, spec: dict) -> dict:
        return {
            "type": self.scheme,
            "host": spec.get("host"),
            "port": spec.get("port"),
            "database": spec.get("database"),
        }

    def list_tables(self, spec: dict) -> dict:
        connector = self._connector(spec)
        try:
            names = [d["name"] for d in connector.catalog()["datasets"]]
            return {"tables": names, "table_count": len(names), "db": self.meta(spec)}
        finally:
            connector.close()

    def describe(self, spec: dict, table: str) -> dict:
        connector = self._connector(spec)
        try:
            result = connector.schema(table)
            return {
                "table": table,
                "columns": [
                    {
                        "name": c["name"],
                        "type": c["type"],
                        "null": c.get("nullable", True),
                        "pk": bool(c.get("pk")),
                        "comment": c.get("comment") or "",
                    }
                    for c in result["columns"]
                ],
                "db": self.meta(spec),
            }
        finally:
            connector.close()

    def scan_rows(self, spec: dict, table: str, limit: int = 100) -> dict:
        """scan 通道取样——逻辑表名可含非 SQL 标识符字符（如 redis hash:pattern）。"""
        connector = self._connector(spec)
        try:
            return connector.scan(table, None, None, limit)
        finally:
            connector.close()


class _DelegatingRefCodec(RefCodec):
    """将治理端口委托给指定执行引擎的自管 I/O codec。

    子类声明 scheme、dialect、目标引擎和默认端口，并实现 decode。
    """

    uses_pool = False
    #: 委托给哪个执行引擎（base.register_engine 注册的名字）。
    target_engine = ""
    default_port = 0

    def _config_from_spec(self, spec: dict) -> dict:
        """spec → 执行引擎的 config。子类按各自字段覆写。"""
        if spec.get("_source_config") is not None:
            return dict(spec["_source_config"])
        return {k: v for k, v in spec.items() if k != "type" and not k.startswith("_")}

    def _connector(self, spec: dict):
        from dataswarm.knowledge.engine.access.connectors.base import SourceDefinition, get_engine

        source = SourceDefinition(
            source_id=f"ref:{self.scheme}:{spec.get('database') or spec.get('host') or ''}",
            source_type=self.scheme,
            name=self.scheme,
            engine=self.target_engine,
            config=self._config_from_spec(spec),
        )
        return get_engine(self.target_engine)(source)

    def meta(self, spec: dict) -> dict:
        values = {**spec, **(spec.get("_source_config") or {})}
        safe_keys = ("host", "port", "db", "database", "location", "fingerprint")
        return {"type": spec["type"], **{k: values[k] for k in safe_keys if k in values}}

    def query(self, spec: dict, sql: str, params=None, limit: int = 100) -> dict:
        connector = self._connector(spec)
        try:
            return connector.query(sql, params=params, limit=limit)
        finally:
            connector.close()

    def list_tables(self, spec: dict) -> dict:
        connector = self._connector(spec)
        try:
            names = [d["name"] for d in connector.catalog()["datasets"]]
            return {"tables": names, "table_count": len(names), "db": self.meta(spec)}
        finally:
            connector.close()

    def describe(self, spec: dict, table: str) -> dict:
        connector = self._connector(spec)
        try:
            result = connector.schema(table)
            return {
                "table": table,
                "columns": [
                    {
                        "name": c["name"],
                        "type": c["type"],
                        "null": c.get("nullable", True),
                        "pk": bool(c.get("pk")),
                        "comment": c.get("comment") or "",
                    }
                    for c in result["columns"]
                ],
                "db": self.meta(spec),
            }
        finally:
            connector.close()

    def scan_rows(self, spec: dict, table: str, limit: int = 100) -> dict:
        """sampled 引擎 scan 通道取样——逻辑表名可含非 SQL 标识符字符。"""
        connector = self._connector(spec)
        try:
            return connector.scan(table, None, None, limit)
        finally:
            connector.close()


@register_ref_codec
class RedisRefCodec(_DelegatingRefCodec):
    """Redis：``redis://host:port/db``。逻辑表声明从 config 段 / env 补。"""

    scheme = "redis"
    dialect = "duckdb"      # 取数后物化进 DuckDB
    target_engine = "sampled"
    default_port = 6379

    def decode(self, rest: str, db_ref: str) -> dict:
        host_port, _, db_index = rest.partition("/")
        host, _, port = host_port.partition(":")
        cfg = _read_config_section(self.scheme)
        return {
            "type": self.scheme,
            "host": host or cfg.get("host") or "127.0.0.1",
            "port": int(port) if port else (cfg.get("port") or self.default_port),
            "db": int(db_index) if str(db_index).isdigit() else 0,
            "password": cfg.get("password") or os.environ.get("REDIS_PASSWORD", ""),
            # Redis 没有「表」，逻辑表必须显式声明；ref 里放不下，从配置取。
            "datasets": cfg.get("datasets") or os.environ.get("REDIS_DATASETS", ""),
        }


@register_ref_codec
class HBaseRefCodec(_DelegatingRefCodec):
    """HBase：``hbase://thrift_host:port``。"""

    scheme = "hbase"
    dialect = "duckdb"
    target_engine = "sampled"
    default_port = 9090

    def decode(self, rest: str, db_ref: str) -> dict:
        host, _, port = rest.partition(":")
        cfg = _read_config_section(self.scheme)
        return {
            "type": self.scheme,
            "host": host or cfg.get("host") or "127.0.0.1",
            "port": int(port) if port else (cfg.get("port") or self.default_port),
        }


@register_ref_codec
class DuckDBRefCodec(RefCodec):
    """文件 / 对象存储源：不走 Engine 池，由 DuckDBConnector 桥接自管 I/O。"""

    scheme = "duckdb"
    dialect = "duckdb"
    uses_pool = False
    default_schema = "main"

    def decode(self, rest: str, db_ref: str) -> dict:
        # 同 SqliteRefCodec：type 以 self.scheme 为准，便于子类复用本族逻辑。
        return {**_parse_duckdb_ref(rest), "type": self.scheme}

    def list_tables(self, spec: dict) -> dict:
        connector = _duckdb_connector(spec)
        try:
            catalog = connector.catalog()
        finally:
            connector.close()
        if spec["source_type"] == "duckdb":
            # 原生库可有多个 schema 和同名表；完整引用避免治理、预览串表。
            from dataswarm.knowledge.engine.access.dialect_registry import quote_ident as _quote

            names = [
                ".".join(_quote("duckdb", part) for part in (d["schema"], d["name"]))
                for d in catalog.get("datasets", [])
            ]
        else:
            names = [d["name"] for d in catalog.get("datasets", [])]
        return {"tables": names, "table_count": len(names), "db": _duckdb_meta(spec)}

    def describe(self, spec: dict, table: str) -> dict:
        connector = _duckdb_connector(spec)
        try:
            result = connector.schema(table)
        finally:
            connector.close()
        metadata = {
            key: result[key] for key in ("comment", "ddl", "indexes", "foreign_keys")
            if key in result
        }
        return {
            **metadata,
            "table": table,
            "columns": [
                {
                    "name": c["name"],
                    "type": c["type"],
                    "null": c.get("nullable", True),
                    # 与 SqliteRefCodec / MySQL 族对齐：下游按 pk 排除技术列。
                    "pk": bool(c.get("pk")),
                    "comment": c.get("comment") or "",
                    "default": c.get("default"),
                }
                for c in result["columns"]
            ],
            "db": _duckdb_meta(spec),
        }

    def meta(self, spec: dict) -> dict:
        return _duckdb_meta(spec)

    def query(self, spec: dict, sql: str, params=None, limit: int = 100) -> dict:
        connector = _duckdb_connector(spec)
        try:
            return connector.query(sql, params=params, limit=limit)
        finally:
            connector.close()


@register_ref_codec
class DdlRefCodec(_DelegatingRefCodec):
    """DDL references recover their source text from the owning workspace."""

    scheme = "ddl"
    dialect = "duckdb"  # No SQL execution; DDL parsing uses its saved dialect.
    target_engine = "schema_only"

    def decode(self, rest: str, db_ref: str) -> dict:
        if not re.fullmatch(r"[0-9a-f]{16}", rest):
            raise ValueError("invalid ddl source fingerprint")
        return {"type": self.scheme, "fingerprint": rest}

    def _config_from_spec(self, spec: dict) -> dict:
        config = spec.get("_source_config")
        if not config or not config.get("ddl_text"):
            raise ValueError("DDL source configuration not found in current workspace")
        return dict(config)

    def query(self, spec: dict, sql: str, params=None, limit: int = 100) -> dict:
        return RefCodec.query(self, spec, sql, params=params, limit=limit)


def parse_db_ref(db_ref: str, *, resolve_credentials: bool = True) -> dict:
    """解析 db-ref 成统一结构 {type, host, port, user, password, database, path}。

    - sqlite://path/to/x.db  或 裸路径 → sqlite
    - doris://host:port/db   或 doris://（环境变量补全）→ doris
    - doris://dbname         指针自带库名（无 / 无 :）→ 库名取自指针，凭据仍走 config 段
    - doris://meta 特殊标记：用 config 的 metadata_database 而非 database
    - duckdb://<location>?source_type=csv&table_name=x → 文件/对象存储源（DuckDB 引擎）

    resolve_credentials=False 仅解析身份，跳过依赖工作空间的源凭据查询。
    scheme 的具体解析逻辑由各自的 :class:`RefCodec` 提供，本函数负责分发。
    """
    if not db_ref:
        raise ValueError("db_ref 为空")
    # 裸路径（无 scheme）默认 sqlite
    if "://" not in db_ref:
        return {"type": "sqlite", "path": db_ref}
    scheme, rest = db_ref.split("://", 1)
    codec = codec_for(scheme)
    token = _SOURCE_CREDENTIAL_LOOKUP.set(resolve_credentials and _SOURCE_CREDENTIAL_LOOKUP.get())
    try:
        return codec.decode(rest, db_ref)
    finally:
        _SOURCE_CREDENTIAL_LOOKUP.reset(token)


def _saved_source_spec(db_ref: str, spec: dict | None = None) -> dict:
    """Enrich only an I/O operation, leaving standalone ref decoding pure."""
    from dataswarm.knowledge.engine.datasource import store as source_store

    spec = dict(spec if spec is not None else parse_db_ref(db_ref))
    saved = source_store.find_config_by_ref(db_ref, spec.get("source_type") or spec["type"])
    if saved is not None:
        spec["_source_config"] = saved
    return spec


def lineage_db_name(db_ref: str | None) -> str:
    """Return the logical database name used by lineage edges."""
    if not db_ref:
        return ""
    try:
        spec = parse_db_ref(db_ref)
    except (TypeError, ValueError):
        return ""
    if spec.get("type") == "duckdb":
        return str(spec.get("table_name") or spec.get("database") or "")
    if spec.get("type") == "sqlite":
        return ""
    return str(spec.get("database") or "")


def quote_ident(db_ref: str, name: str) -> str:
    """按注册方言引用标识符，支持双引号、反引号和成对方括号。"""
    from dataswarm.knowledge.engine.access.dialect_registry import quote_ident as _quote

    db_type = parse_db_ref(db_ref).get("type", "sqlite")
    return _quote(db_type, name)


# ==========================================================================
# 连接
# ==========================================================================
def _connect_direct(db_ref: str, read_only: bool = True):
    """直连（不经池）。迁移脚本/一次性探活用；_acquire 不走这里。

    返回 (conn, meta)。conn 是原生 sqlite3.Connection / pymysql.Connection，
    暴露完整 DBAPI 接口（execute/cursor/commit/rollback/close）。
    """
    spec = parse_db_ref(db_ref)
    return codec_for(spec["type"]).connect_direct(spec, read_only)


def connect(db_ref: str, read_only: bool = True):
    """连接数据库，返回 (conn, meta)。

    迁移脚本/一次性探活调本函数（直连，用完自己 close）；
    query/tables/schema/execute 等巡检函数走 _acquire（SQLAlchemy Engine 池复用）。
    两者返回的 conn 都暴露 DBAPI 接口（.execute/.cursor/.commit/.close/.fetchall）。
    """
    return _connect_direct(db_ref, read_only=read_only)


# ==========================================================================
# 进程级连接池：SQLAlchemy Engine（QueuePool + pool_pre_ping）
# ==========================================================================
# 不再手写探活/ping/重建/close_atexit——池化交给 SQLAlchemy。
# db-ref 是运行时字符串（连不同库），按 db-ref 缓存 Engine：Engine 内部的
# QueuePool 才是真正的池（连接复用、pool_pre_ping 自动探活、pool_recycle 防空闲踢）。
# Doris 公网单次建连 ~0.12s，40 表 × 4 函数复用一条连接后 schema 仅 ~1.5s。
_ENGINES: dict[str, "Engine"] = {}  # pool_key -> Engine（Engine 内自带 QueuePool）
# 首次创建锁：_engine_for 是 check-then-act，多线程同时首用会各自 create_engine
# （重复对象 + 多余物理连接）。double-checked 锁保证每 key 只建一次（线程化巡检规约）。
_ENGINE_LOCK = threading.Lock()


def _pool_engine_kwargs() -> dict:
    """Engine 构造参数。池容量可用环境变量收紧，支撑 E3 连接预算（默认沿用 SQLAlchemy）。"""
    kwargs: dict = {"pool_pre_ping": True, "pool_recycle": 1800}
    ps = os.environ.get("JIUWENSWARM_DB_POOL_SIZE", "").strip()
    mo = os.environ.get("JIUWENSWARM_DB_MAX_OVERFLOW", "").strip()
    if ps.isdigit():
        kwargs["pool_size"] = int(ps)
    if mo.isdigit():
        kwargs["max_overflow"] = int(mo)
    return kwargs


def _pool_key(db_ref: str, read_only: bool) -> str:
    """Engine 缓存 key：db-ref 规范化 + 读写模式。只读与读写隔离（sqlite ro 用 uri）。

    doris:// 与 doris://olist 都映射到同一个 doris 库（database 在 meta 里），
    但 db-ref 不同就分开缓存，尊重调用方意图。
    """
    return f"{db_ref}|{'ro' if read_only else 'rw'}"


def _engine_url(spec: dict, read_only: bool) -> str:
    """通过 RefCodec 将连接 spec 转为 SQLAlchemy URL。"""
    return codec_for(spec["type"]).engine_url(spec, read_only)


def _engine_for(db_ref: str, read_only: bool):
    """取（或首次建）Engine。double-checked：并发首用只建一次（E1 并行前置条件）。"""
    key = _pool_key(db_ref, read_only)
    eng = _ENGINES.get(key)
    if eng is not None:
        return eng
    with _ENGINE_LOCK:
        eng = _ENGINES.get(key)
        if eng is not None:
            return eng
        spec = parse_db_ref(db_ref)
        url = _engine_url(spec, read_only)
        # pool_pre_ping：借出前自动探活，踢掉服务端已断的连接（取代手写 ping）。
        # pool_recycle：防 Doris 空闲超时踢连（比服务端 idle timeout 短，主动 recycle）。
        kwargs = _pool_engine_kwargs()
        if spec["type"] == "sqlite":
            # 并发写：busy_timeout 等待锁（默认 5s 太短，工作流并行节点会撞锁）。
            kwargs["connect_args"] = {"timeout": 60, "check_same_thread": False}
        if create_engine is None:
            raise ImportError("SQLAlchemy 未安装，请 uv pip install sqlalchemy")
        eng = create_engine(url, **kwargs)
        if spec["type"] == "sqlite" and not read_only:
            from sqlalchemy import event

            @event.listens_for(eng, "connect")
            def _sqlite_pragmas(dbapi_conn, _record):  # noqa: ANN001
                cur = dbapi_conn.cursor()
                try:
                    cur.execute("PRAGMA journal_mode=WAL")
                    cur.fetchone()
                    cur.execute("PRAGMA busy_timeout=60000")
                finally:
                    cur.close()

        _ENGINES[key] = eng
        return eng


def _meta_for(spec: dict, read_only: bool) -> dict:
    """从 spec 构造 meta（与 connect 的 meta 结构一致，供调用方判断库类型）。"""
    if spec["type"] == "sqlite":
        return {"type": "sqlite", "path": spec["path"], "read_only": read_only}
    return {
        "type": spec["type"],
        "host": spec.get("host"),
        "port": spec.get("port"),
        "user": spec.get("user"),
        "database": spec.get("database"),
        "is_metadata": spec.get("is_metadata", False),
        "read_only": read_only,
    }


def _acquire(db_ref: str, read_only: bool = True):
    """从 Engine 池借一条连接。返回 (conn, meta)。调用方用完 .close() 归还池（非真关）。

    conn 是 SQLAlchemy _ConnectionFairy，代理底层 DBAPI 连接，暴露完整 DBAPI 接口
    （.execute/.cursor/.commit/.rollback/.close/.fetchall/.row_factory）——与直连一致，
    调用方零改动。出错时 dispose 该 Engine（下次重建）。
    """
    spec = parse_db_ref(db_ref)
    if create_engine is None:
        # SQLAlchemy 不可用：退化为直连（不池化，每次建连）
        return _connect_direct(db_ref, read_only=read_only)
    eng = _engine_for(db_ref, read_only)
    try:
        conn = eng.raw_connection()
    except Exception:
        _invalidate(db_ref, read_only)
        raise
    meta = _meta_for(spec, read_only)
    # 驱动级初始化交给 codec，例如 SQLite 的 row_factory。
    codec_for(spec["type"]).post_connect(conn, read_only)
    return conn, meta


def _invalidate(db_ref: str, read_only: bool = True):
    """查询出错时 dispose 该 Engine，下次 _acquire 重建。避免复用坏连接。"""
    key = _pool_key(db_ref, read_only)
    eng = _ENGINES.pop(key, None)
    if eng is not None:
        try:
            eng.dispose()
        except Exception:
            pass


def close_all():
    """显式收尾：dispose 全部 Engine（归真关闭池中连接）。长驻进程需要时手动调。"""
    for eng in list(_ENGINES.values()):
        try:
            eng.dispose()
        except Exception:
            pass
    _ENGINES.clear()


def _resolve_mysql_env(spec: dict, default_prefix: str) -> dict:
    """补全 doris/mysql 的 host/user/password 等缺失项。

    优先级：spec（db-ref 里给的）> config 的 doris:/mysql: 段 > 环境变量。
    """
    section = spec["type"]  # doris / mysql
    cfg = _read_config_section(section)

    def pick(key: str, env_prefix: str = default_prefix):
        v = spec.get(key)
        if v:
            return v
        v = cfg.get(key)
        if v:
            return v
        return os.environ.get(f"{env_prefix}_{key.upper()}", "")

    host = pick("host")
    port = (
        spec.get("port")
        or cfg.get("port")
        or int(os.environ.get(f"{default_prefix}_PORT", "0") or 0)
        or (9030 if spec["type"] == "doris" else 3306)
    )
    user = pick("user")
    password = pick("password")
    database = pick("database")
    return {
        "host": host,
        "port": int(port) if port else (9030 if spec["type"] == "doris" else 3306),
        "user": user,
        "password": password,
        "database": database,
        "connect_timeout": 10,
        "read_timeout": 30,
        "write_timeout": 30,
        "charset": "utf8mb4",
    }


# ==========================================================================
# 结果集 LIMIT 防护（只读判定统一在 access/connectors/sql_guard.py）
# ==========================================================================
def _is_select_like(sql: str) -> bool:
    """判定 SQL 是否为可安全追加 LIMIT 的结果集查询（方案 §3.1 G1）。

    只对 SELECT / WITH 生效——SHOW CREATE TABLE / DESCRIBE / PRAGMA / SHOW INDEX 等
    元数据内省语句不接受 LIMIT，一律追加会拼坏（errCode 1105 / syntax error）。
    """
    s = sql.strip().rstrip(";").strip()
    s = re.sub(r"--.*?$", "", s, flags=re.M)
    s = re.sub(r"/\*.*?\*/", "", s, flags=re.S)
    s = s.strip()
    if not s:
        return False
    first = re.split(r"[\s(]+", s, 1)[0].lower()
    return first in ("select", "with")


def add_limit_guard(sql: str, limit: int = DEFAULT_LIMIT) -> str:
    """对结果集查询追加 LIMIT 防护；非结果集语句原样返回（方案 §3.1 G1）。

    旧行为：无 LIMIT 一律追加 → 拼坏 SHOW CREATE TABLE / DESCRIBE / SHOW INDEX / PRAGMA。
    新行为：只对 SELECT/WITH 追加；其余元数据内省语句原样返回。
    """
    s = sql.strip().rstrip(";").strip()
    if not _is_select_like(s):
        return sql
    if re.search(r"\blimit\s+\d+", s, flags=re.I):
        return sql
    return f"{s} LIMIT {limit}"


# ==========================================================================
# 操作函数（模块 import 用）
# ==========================================================================
def _sql_chunks(sql: str, db_type: str):
    """Yield code and protected literals/comments without rewriting their text.

    Only executable question marks are bind placeholders. PostgreSQL dollar
    strings may contain ordinary quote characters.
    """
    start = index = 0
    length = len(sql)
    while index < length:
        end = None
        kind = "protected"
        if sql.startswith("--", index):
            newline = sql.find("\n", index + 2)
            end = length if newline < 0 else newline + 1
        elif sql.startswith("/*", index):
            depth, pos = 1, index + 2
            while pos < length and depth:
                if sql.startswith("/*", pos):
                    depth += 1
                    pos += 2
                elif sql.startswith("*/", pos):
                    depth -= 1
                    pos += 2
                else:
                    pos += 1
            end = pos
        elif db_type in {"mysql", "doris", "mariadb", "starrocks"} and sql[index] == "#":
            newline = sql.find("\n", index + 1)
            end = length if newline < 0 else newline + 1
        elif db_type in {"postgres", "postgresql", "hologres"} and sql[index] == "$":
            match = re.match(r"\$(?:[A-Za-z_]\w*)?\$", sql[index:])
            if match:
                tag = match.group(0)
                found = sql.find(tag, index + len(tag))
                end = length if found < 0 else found + len(tag)
        if end is None and (sql[index] in "'\"`" or (db_type == "sqlserver" and sql[index] == "[")):
            opening = sql[index]
            closing = "]" if opening == "[" else opening
            kind = "double_quote" if opening == '"' else "protected"
            pos = index + 1
            while pos < length:
                if sql[pos] == closing:
                    if pos + 1 < length and sql[pos + 1] == closing:
                        pos += 2
                        continue
                    pos += 1
                    break
                escapes = db_type in {"mysql", "doris", "mariadb", "starrocks"} or (
                    db_type in {"postgres", "postgresql", "hologres"}
                    and opening == "'" and index > 0 and sql[index - 1].lower() == "e"
                    and (index == 1 or not (sql[index - 2].isalnum() or sql[index - 2] == "_"))
                )
                if sql[pos] == "\\" and escapes:
                    pos += 2
                else:
                    pos += 1
            end = min(pos, length)
        if end is None:
            index += 1
            continue
        if start < index:
            yield "code", sql[start:index]
        yield kind, sql[index:end]
        start = index = end
    if start < length:
        yield "code", sql[start:]


def _translate_sql(sql: str, db_type: str) -> str:
    """跨库 SQL 翻译：Doris/MySQL 时把双引号标识符换成反引号。

    SQL 里单引号是字符串字面量（'value'），双引号是标识符（"table"）。
    Doris/MySQL 标识符用反引号，字符串也用单引号——所以双引号→反引号是安全的。
    SQLite 保持不变（SQLite 双引号也是标识符）。

    例外：Doris 的属性子句 PROPERTIES(...) / ALTER TABLE ... SET(...) 里，
    双引号是**属性键/字符串值**（"dynamic_partition.enable" = "true"），不是标识符。
    整体转反引号会被 Doris 解析器拒绝（errCode 1105，Encountered: IDENTIFIER）。
    因此先保护这些子句，再对剩余双引号做标识符转换。
    """
    if db_type not in {"mysql", "doris", "mariadb", "starrocks"}:
        return sql
    # 保护属性子句（支持一层嵌套括号），再转换其余双引号
    protected: list[str] = []

    def _protect(m: "re.Match") -> str:
        protected.append(m.group(0))
        return f"\x00{len(protected) - 1}\x00"

    sql = re.sub(
        r"\b(?:PROPERTIES|SET)\s*\([^()]*(?:\([^()]*\)[^()]*)*\)",
        _protect,
        sql,
        flags=re.IGNORECASE,
    )
    sql = "".join(chunk.replace('"', "`") if kind == "double_quote" else chunk
                  for kind, chunk in _sql_chunks(sql, db_type))
    for i, original in enumerate(protected):
        sql = sql.replace(f"\x00{i}\x00", original)
    return sql


def _format_sql(sql: str, params, db_type: str):
    """跨库占位符适配 + SQL 翻译。返回 (sql, params) 适配后给 cursor.execute。

    SQLite/ODBC 保留 ?，pymysql/psycopg 转为 %s。
    字符串、标识符与注释中的问号不参与转换；无参数时仅翻译标识符。
    """
    sql_t = _translate_sql(sql, db_type)
    if not params:
        return sql_t, params
    if db_type in ("sqlite", "duckdb", "sqlserver"):
        return sql_t, params
    chunks = list(_sql_chunks(sql_t, db_type))
    # pymysql/psycopg interpolate with %, including inside literals/comments.
    # Preserve native %s / %(name)s binds, while escaping literal percentages.

    def percent_bind(match):
        token = match.group(0)
        return "%s" if token == "?" else "%%" if token == "%" else token
    formatted = "".join(
        re.sub(r"%\([A-Za-z_]\w*\)s|%s|%|\?", percent_bind, chunk)
        if kind == "code" else chunk.replace("%", "%%")
        for kind, chunk in chunks
    )
    return formatted, params if isinstance(params, dict) else list(params)


def _guard_dialect(db_type: str) -> str:
    """只读校验用的方言：已登记方言按类型；只登记了 codec 的 scheme（如 ddl）用 codec 声明的方言。"""
    from dataswarm.knowledge.engine.access.dialect_registry import is_registered

    if not is_registered(db_type) and ref_codec_is_registered(db_type):
        return codec_for(db_type).dialect
    return db_type


def _validate_query_sql(db_ref: str, sql: str) -> str:
    """连库之前过统一的只读校验（connectors/sql_guard.validate_read_only_sql）。

    Args:
        db_ref: 目标库引用；空值按 datasource.yaml 的默认库解析。
        sql: 待执行的 SQL。

    Returns:
        SQL Server 返回去掉开头注释和结尾分号的 SQL；其余类型原样返回，
        保持 LIMIT 防护与占位符改写看到的文本不变。

    Raises:
        ReadOnlyQueryError: 不是单条只读语句。它同时是 ValueError 和
            QueryValidationError，按任一类型捕获的调用方都不受影响。
    """
    from dataswarm.knowledge.engine.access.connectors.errors import QueryValidationError, ReadOnlyQueryError
    from dataswarm.knowledge.engine.access.connectors.sql_guard import validate_read_only_sql
    from dataswarm.knowledge.engine.access.dialect_registry import db_type_of_ref

    db_type = db_type_of_ref(_resolve_db_ref(db_ref))
    try:
        checked = validate_read_only_sql(sql, source_type=_guard_dialect(db_type))
    except ReadOnlyQueryError:
        raise
    except QueryValidationError as exc:
        raise ReadOnlyQueryError(str(exc)) from exc
    return checked if db_type == "sqlserver" else sql


# ==========================================================================
# duckdb:// 桥接：转发到 dataagent/connectors 的 DuckDBConnector
# ==========================================================================
def _duckdb_connector(spec: dict):
    """按 source_type 声明的引擎，将文件 ref 转为连接器。

    延迟导入避免 common 模块在加载时依赖 Web 层。注册本地文件源不扩大路径权限，
    文件仍须位于 JIUWENSWARM_DATA_ROOTS 中；staged 源由其引擎处理远端缓存。
    """
    from dataswarm.knowledge.engine.access.connectors.base import SourceDefinition, get_engine

    source_type = spec["source_type"]
    engine = _declared_engine_for(source_type)
    if engine == "staged":
        config = _staged_config_from_location(spec)
    else:
        config = {
            "location": spec["location"],
            "path": spec["location"],
            "table_name": spec["table_name"],
            "sandbox": True,
        }
    if spec.get("_source_config") is not None:
        config = dict(spec["_source_config"])
        if engine != "staged":
            config.update(location=spec["location"], path=spec["location"],
                          sandbox=True)
            # table_name 优先保留注册 config 里的名字：ref 侧名字是文件 stem
            # 的 ASCII 清洗产物（中文文件名清空后回退 "data"），直接覆盖会抹掉
            # 注册时的真实表名——describe/preview 走 db_ref 通道时语义层真名
            # 反而「未注册」（2026-11-07 中文表名 excel 源 describe 失败根因）。
            # 仅当注册侧名字缺失/非法时才回落 ref 派生名。
            if not _usable_table_name(config.get("table_name")):
                config["table_name"] = spec["table_name"]
    if engine != "staged":
        # The worksheet is part of the ref; a saved config never overrides it.
        config["sheet"] = spec.get("sheet", "")
    source = SourceDefinition(
        source_id=f"ref:{spec['location']}",
        source_type=source_type,
        name=((str(config.get("table_name")) if engine != "staged" else "")
              or spec.get("table_name") or "data"),
        engine=engine,
        config=config,
    )
    return get_engine(engine)(source)


def _usable_table_name(name: object) -> bool:
    """与 connectors/duckdb_connector._table_name 同款校验：名字缺失或非法
    （非字母开头、含非法字符）返回 False，调用方须回落 ref 派生名。"""
    name = str(name or "")
    return bool(name) and name.replace("_", "a").isalnum() and name[0].isalpha()


def _declared_engine_for(source_type: str) -> str:
    """从数据源类型注册表读取执行引擎。"""
    try:
        from dataswarm.knowledge.engine.datasource.registry import get_source_type

        return str(get_source_type(source_type).engine or "duckdb")
    except ValueError:
        return "duckdb"


def _staged_default_port(protocol: str) -> int:
    """从 staged_connector.DEFAULT_PORTS 读取协议默认端口。

        未显式配置端口的 ref 必须与适配器使用同一默认值，尤其不能将 WebHDFS
        按 FTP 端口处理。
    """
    try:
        from dataswarm.knowledge.engine.access.connectors.staged_connector import DEFAULT_PORTS
    except Exception:  # noqa: BLE001  —— 连接器层不可用时不能把治理通路带崩
        return 22 if protocol == "sftp" else 21
    return int(DEFAULT_PORTS.get(protocol, 21))


def _staged_config_from_location(spec: dict) -> dict:
    """``ftp://host:port/remote/path`` → StagedFileConnector 的 config。

    凭据不在 ref 里（与 MySQL/PG 族同纪律：完整 ref 凭据为空），按
    ``<PROTOCOL>_USER`` / ``<PROTOCOL>_PASSWORD`` 环境变量或 config 的同名段补齐。
    """
    location = str(spec.get("location") or "")
    protocol, _, rest = location.partition("://")
    protocol = protocol.strip().lower() or "sftp"
    host_port, _, remote_path = rest.partition("/")
    host, _, port = host_port.partition(":")
    cfg = _read_config_section(protocol)
    prefix = protocol.upper()
    default_port = _staged_default_port(protocol)
    return {
        "protocol": protocol,
        "host": host,
        "port": int(port) if port else (cfg.get("port") or default_port),
        "user": cfg.get("user") or os.environ.get(f"{prefix}_USER", ""),
        "password": cfg.get("password") or os.environ.get(f"{prefix}_PASSWORD", ""),
        "known_hosts": cfg.get("known_hosts") or os.environ.get(f"{prefix}_KNOWN_HOSTS", ""),
        "host_key_sha256": cfg.get("host_key_sha256") or os.environ.get(f"{prefix}_HOST_KEY_SHA256", ""),
        "path": f"/{remote_path}" if remote_path else "/",
        "format": spec.get("format") or _format_from_remote(remote_path),
        "table_name": spec.get("table_name") or "data",
    }


def _format_from_remote(remote_path: str) -> str:
    """从远端 glob 的扩展名推格式（``/data/*.parquet`` → parquet）。"""
    suffix = Path(str(remote_path)).suffix.lstrip(".").lower()
    return suffix if suffix in ("csv", "parquet", "json") else "csv"


def _duckdb_meta(spec: dict, read_only: bool = True) -> dict:
    return {
        "type": "duckdb",
        "location": spec["location"],
        "source_type": spec["source_type"],
        "table_name": spec["table_name"],
        "read_only": read_only,
    }


def _is_duckdb(db_ref: str) -> bool:
    """判断 ref 对应的 codec 是否自管 I/O，而不经过 Engine 池。

    历史函数名保留供现有调用方和测试使用；判断依据为 uses_pool。
    """
    if not isinstance(db_ref, str):
        return False
    if "://" not in db_ref:
        return False  # 裸路径 = sqlite，走池
    scheme = db_ref.split("://", 1)[0].strip().lower()
    if not ref_codec_is_registered(scheme):
        return False
    return not codec_for(scheme).uses_pool


def _query_duckdb(db_ref: str, sql: str, params=None, limit: int | None = DEFAULT_LIMIT) -> dict:
    """duckdb ref 的只读查询：桥接 DuckDBConnector，映射回 query 协议。

    limit 语义对齐 query()：None → 不截断（fetchall 上限交给 connector 的
    10000 硬顶）；<=0 → MAX_QUERY_ROWS；正数 → 精确 limit。
    DuckDBConnector.query 内部有自己的 limit guard（fetchmany limit+1），
    这里把 limit 传下去即可，无需 add_limit_guard。
    """
    spec = _saved_source_spec(db_ref)
    codec = codec_for(spec["type"])
    if limit is None:
        effective_limit = MAX_QUERY_ROWS
    elif limit <= 0:
        effective_limit = MAX_QUERY_ROWS
    else:
        effective_limit = limit
    result = codec.query(spec, sql, params=params, limit=effective_limit)
    return {
        **result,  # Preserve metering IDs/bytes and sampling completeness flags.
        "row_count": result["row_count"],
        "truncated": result["truncated"],
        "columns": result["columns"],
        "rows": result["rows"],
        "elapsed_ms": result["elapsed_ms"],
        "db": codec.meta(spec),
    }


def query(
    db_ref: str, sql: str, params=None, limit: int | None = DEFAULT_LIMIT
) -> dict:
    """只读查询。返回 {row_count, columns, rows, elapsed_ms}。连接复用（Engine 池）。

    params 支持跨库占位符：sqlite ? / doris %s（内部 _format_sql 适配）。
    limit=None 表示不加 LIMIT 并 fetchall —— 供聚合批量查询使用
    （Doris 聚合查询 + LIMIT 会报 parse 错误，已实测；此时 truncated 恒 False）。
    limit<=0 用服务端 MAX_QUERY_ROWS 硬上限 fetch + 截断（方案 §3.1 G2）：
    不拼 LIMIT 进 SQL（避免聚合 parse 错），但在 fetch 阶段截断防 OOM，
    truncated 反映是否超限。需要真正全量聚合结果用 limit=None。
    """
    sql = _validate_query_sql(db_ref, sql)
    if _is_duckdb(db_ref):
        return _query_duckdb(db_ref, sql, params, limit)
    # limit<=0 → 用 MAX_QUERY_ROWS 截断（不等于 limit=None 的 fetchall）
    capped = False
    if limit is not None and limit <= 0:
        limit = MAX_QUERY_ROWS
        capped = True
    conn, meta = _acquire(db_ref, read_only=True)
    try:
        sql_f, params_f = _format_sql(sql, params, meta["type"])
        # capped 时不拼 LIMIT 进 SQL（避免 Doris 聚合报错），靠 fetch 截断
        guarded = (
            sql_f
            if limit is None or meta["type"] == "sqlserver"
            else (sql_f if capped else add_limit_guard(sql_f, limit))
        )
        cur = _cursor(conn)
        t0 = time.time()
        cur.execute(guarded, params_f) if params_f is not None else cur.execute(guarded)
        if limit is None:
            rows = cur.fetchall()
            truncated = False
        else:
            # fetch limit+1 行判断是否截断（capped 时也走此分支）
            rows = cur.fetchmany(limit + 1)
            truncated = len(rows) > limit
            rows = rows[:limit]
        columns = _columns(cur)
        return {
            "row_count": len(rows),
            "truncated": truncated,
            "columns": columns,
            "rows": [_row_to_list(r) for r in rows],
            "elapsed_ms": int((time.time() - t0) * 1000),
            "db": meta,
        }
    except Exception:
        _invalidate(db_ref, read_only=True)
        raise
    finally:
        _release(conn)


def query_dict(
    db_ref: str, sql: str, params=None, limit: int | None = DEFAULT_LIMIT
) -> list[dict]:
    """只读查询，返回 list[dict]（列名: 值）。供巡检脚本消费。连接复用（Engine 池）。

    params 支持跨库占位符：sqlite ? / doris %s（内部 _format_sql 适配）。
    limit=None 不加 LIMIT 且 fetchall（聚合查询场景，见 query 注释）。
    limit<=0 用 MAX_QUERY_ROWS 截断（§3.1 G2，防 OOM，不拼 LIMIT 进 SQL）。
    """
    sql = _validate_query_sql(db_ref, sql)
    if _is_duckdb(db_ref):
        result = _query_duckdb(db_ref, sql, params, limit)
        columns = result["columns"]
        return [dict(zip(columns, row)) for row in result["rows"]]
    capped = False
    if limit is not None and limit <= 0:
        limit = MAX_QUERY_ROWS
        capped = True
    conn, meta = _acquire(db_ref, read_only=True)
    try:
        sql_f, params_f = _format_sql(sql, params, meta["type"])
        guarded = (
            sql_f
            if limit is None or meta["type"] == "sqlserver"
            else (sql_f if capped else add_limit_guard(sql_f, limit))
        )
        cur = _cursor(conn)
        cur.execute(guarded, params_f) if params_f is not None else cur.execute(guarded)
        rows = cur.fetchall() if limit is None else cur.fetchmany(limit)
        columns = _columns(cur)
        return [dict(zip(columns, _row_to_list(r))) for r in rows]
    except Exception:
        _invalidate(db_ref, read_only=True)
        raise
    finally:
        _release(conn)


# dry-run 预检（方案 docs/archive/delivered/dialect-convergence-plan.md 批次 1a）
_DRY_RUN_EXPLAIN_PREFIX = "EXPLAIN "
_DRY_RUN_SKIP_STATEMENTS = ("DROP", "TRUNCATE", "ALTER", "DELETE", "UPDATE")


def _dry_run_wrapped_sql(sql: str, db_type: str) -> tuple[str, str]:
    """按方言构造 dry-run 校验语句。返回 (校验 SQL, 状态)。

    状态：CHECKED（真实预检）/ SKIPPED（无安全预检手段，明示跳过）。

    - doris/mysql：EXPLAIN <sql>（Doris EXPLAIN INSERT INTO ... SELECT 可用）
    - sqlite：EXPLAIN QUERY PLAN <sql>
    - duckdb：SELECT/WITH 用 EXPLAIN；DML（INSERT/CTAS）提取源 SELECT 部分
      预检（DuckDB EXPLAIN 不支持 DML）；DROP/TRUNCATE/ALTER 无源可验则跳过
    """
    s = sql.strip().rstrip(";").strip()
    first = re.split(r"[\s(]+", s, 1)[0].upper() if s else ""
    if db_type in ("doris", "mysql"):
        return f"{_DRY_RUN_EXPLAIN_PREFIX}{s}", "CHECKED"
    if db_type == "sqlite":
        return f"EXPLAIN QUERY PLAN {s}", "CHECKED"
    # duckdb
    if first in ("SELECT", "WITH", "SHOW", "DESCRIBE", "DESC"):
        return f"{_DRY_RUN_EXPLAIN_PREFIX}{s}", "CHECKED"
    if first in ("INSERT", "CREATE", "COPY"):
        source = _extract_read_side_select(s)
        if source:
            return f"{_DRY_RUN_EXPLAIN_PREFIX}{source}", "CHECKED"
        return s, "SKIPPED"
    return s, "SKIPPED"


def _extract_read_side_select(sql: str) -> str:
    """从 INSERT INTO ... SELECT / CREATE TABLE ... AS SELECT 提取源 SELECT。

    提取失败（嵌套怪形/无 SELECT 部分）返回空串，调用方按 SKIPPED 处理。
    预检目的是拦截「表/列不存在、方言函数不存在」，源 SELECT 通过即可覆盖
    绝大多数失败模式；目标表存在性由写路径自身报错兜底。
    """
    m = re.search(r"\b(SELECT|WITH)\b", sql, flags=re.IGNORECASE)
    if not m:
        return ""
    return sql[m.start():].strip()


def _file_capability_spec(db_ref: str, operation: str, *, staged: bool = False) -> dict:
    """Reject unsupported self-managed capabilities before config lookup or I/O."""
    from dataswarm.knowledge.engine.access.dialect_registry import db_type_of_ref

    kind = db_type_of_ref(db_ref)
    if kind != "duckdb":
        raise ValueError(f"{kind} source does not support {operation}")
    spec = parse_db_ref(db_ref)
    engine = _declared_engine_for(spec["source_type"])
    if engine != "duckdb" and not (staged and engine == "staged"):
        raise ValueError(f"{spec['source_type']} source does not support {operation}")
    return spec


def dry_run(db_ref: str, sql: str) -> dict:
    """执行前轻量预检（方言感知）。

    在目标库上验证 SQL 可解析、表/列存在、函数可用——拦截「生成期方言错误」，
    避免落到任务执行才发现。只读通道执行校验语句，不产生业务数据变更。

    Returns:
        dict: {ok, status: CHECKED|SKIPPED|FAILED, dialect, sql?, error?}
        - CHECKED：预检通过（校验语句已真实执行）
        - SKIPPED：该方言对此语句类型无安全预检手段（如 DuckDB DROP），
          明示跳过而非静默通过；调用方据此决定是否放行
        - FAILED：预检执行报错，error 携带底层异常文本（含表/列/函数诊断）

    Raises:
        ValueError: SQL 为空。
    """
    s = sql.strip()
    if not s:
        raise ValueError("SQL 为空")
    if _is_duckdb(db_ref):
        try:
            _file_capability_spec(db_ref, "dry_run", staged=True)
        except ValueError as exc:
            from dataswarm.knowledge.engine.access.dialect_registry import db_type_of_ref

            return {"ok": False, "status": "FAILED", "dialect": db_type_of_ref(db_ref),
                    "error": str(exc), "code": "unsupported_capability"}
        dialect = "duckdb"
        check_sql, status = _dry_run_wrapped_sql(s, "duckdb")
    else:
        meta_type = _meta_type_of(db_ref)
        dialect = meta_type
        check_sql, status = _dry_run_wrapped_sql(s, meta_type)
    if status == "SKIPPED":
        return {"ok": True, "status": "SKIPPED", "dialect": dialect}
    try:
        query(db_ref, check_sql, limit=None)
    except Exception as exc:
        return {"ok": False, "status": "FAILED", "dialect": dialect,
                "sql": check_sql, "error": str(exc)}
    return {"ok": True, "status": "CHECKED", "dialect": dialect, "sql": check_sql}


def _meta_type_of(db_ref: str) -> str:
    """从连接元数据取库类型（dry_run 用；不动池，仅解析 spec）。"""
    spec = parse_db_ref(db_ref)
    return str(spec.get("type") or "sqlite")


def tables(db_ref: str) -> dict:
    """列表。连接复用（Engine 池）。duckdb ref 走 catalog：csv 目录每文件
    一个视图（实时 glob，新增文件自动出现），其余场景单个注册 VIEW。"""
    spec = parse_db_ref(db_ref)
    codec = codec_for(spec["type"])
    if not codec.uses_pool:
        # 自管 I/O 的类型（duckdb 文件源）：csv 目录每文件一个视图（实时 glob，
        # 新增文件自动出现），其余场景单个注册 VIEW。
        return codec.list_tables(_saved_source_spec(db_ref, spec))
    conn, meta = _acquire(db_ref, read_only=True)
    try:
        cur = _cursor(conn)
        cur.execute(codec.tables_sql())
        t = codec.map_tables(cur.fetchall())
        return {"tables": t, "table_count": len(t), "db": meta}
    except Exception:
        _invalidate(db_ref, read_only=True)
        raise
    finally:
        _release(conn)


def schema(db_ref: str, table: str) -> dict:
    """表结构。返回 {table, columns: [{name, type, null, pk?}]}。连接复用（Engine 池）。

    sqlite 的 columns 含 pk 字段（PRAGMA table_info 第 6 列）；doris/mysql 用 key 字段。
    duckdb ref 走桥接 DESCRIBE VIEW（null 恒 True，VIEW 无约束语义）。
    """
    spec = parse_db_ref(db_ref)
    codec = codec_for(spec["type"])
    if not codec.uses_pool:
        return codec.describe(_saved_source_spec(db_ref, spec), table)
    conn, meta = _acquire(db_ref, read_only=True)
    try:
        cur = _cursor(conn)
        cur.execute(codec.describe_sql(table))
        return {
            "table": table,
            "columns": codec.map_columns(cur.fetchall()),
            "db": meta,
        }
    except Exception:
        _invalidate(db_ref, read_only=True)
        raise
    finally:
        _release(conn)


def sample_rows(db_ref: str, table: str, limit: int = 100) -> dict:
    """按源能力取样行（统一入口）。返回 {columns, rows, ...}，两种通道形状对齐。

    sampled 引擎源（redis/mongo/hbase）的逻辑表名不是合法 SQL 标识符
    （如 redis 的 ``hash:order:*``，sqlglot 解析裸拼表名直接报错），走
    codec.scan_rows 扫描通道；SQL 引擎维持 ``SELECT * FROM <table>``。
    """
    spec = parse_db_ref(db_ref)
    codec = codec_for(spec["type"])
    if getattr(codec, "target_engine", "") == "sampled":
        return codec.scan_rows(_saved_source_spec(db_ref, spec), table, limit)
    return query(db_ref, f"SELECT * FROM {table}", limit=limit)


def batch_stats(db_ref: str, *, include_counts: bool = True) -> dict[str, dict]:
    """批量表统计（duckdb 文件源专用）：单连接建全部视图后逐个 DESCRIBE + COUNT。

    返回 {table: {"columns": [{name, type, null}], "row_count": int}}。
    include_counts=False仅反射结构，row_count为None；保留列注释与约束元数据。
    csv 目录源表多，逐表调 schema() 会 N 次桥接、每次重建全部视图
    （O(N²)），此入口一次建齐。
    """
    if not _is_duckdb(db_ref):
        raise ValueError("batch_stats is only supported for duckdb:// refs")
    spec = _file_capability_spec(db_ref, "batch_stats")
    spec = _saved_source_spec(db_ref, spec)
    connector = _duckdb_connector(spec)
    try:
        raw = connector.batch_stats() if include_counts else connector.batch_stats(include_counts=False)
    finally:
        connector.close()
    return {
        table: {"error": stats["error"]} if stats.get("error") else {
            "columns": [
                {**c, "name": c["name"], "type": c["type"], "null": c.get("nullable", True)}
                for c in stats["columns"]
            ],
            "row_count": stats["row_count"],
        }
        for table, stats in raw.items()
    }


def list_indexes(db_ref: str, table: str) -> dict:
    """表的索引列表。返回 {indexes: [{name, columns, unique}]}。连接复用（Engine 池）。

    SQLite: PRAGMA index_list + index_info
    Doris/MySQL: SHOW INDEX FROM
    duckdb ref：文件源是 VIEW，无索引语义，返回空列表。
    """
    spec = parse_db_ref(db_ref)
    codec = codec_for(spec["type"])
    if not codec.uses_pool:
        if spec.get("source_type") == "duckdb":
            raise ValueError("native DuckDB source does not support list_indexes")
        if spec["type"] != "duckdb" and type(codec).indexes is RefCodec.indexes:
            raise ValueError(f"{spec['type']} source does not support list_indexes")
        return {"table": table, "indexes": codec.indexes(spec), "db": codec.meta(spec)}
    conn, meta = _acquire(db_ref, read_only=True)
    try:
        cur = _cursor(conn)
        return {"table": table, "indexes": codec.read_indexes(cur, table), "db": meta}
    except Exception:
        _invalidate(db_ref, read_only=True)
        raise
    finally:
        _release(conn)


def show_create_table(db_ref: str, table: str) -> dict:
    """表的 CREATE 语句。返回 {create_sql}。连接复用（Engine 池）。

    SQLite: SELECT sql FROM sqlite_master
    Doris/MySQL: SHOW CREATE TABLE
    duckdb ref：VIEW 由运行时注册，无持久 DDL，返回空串。
    """
    spec = parse_db_ref(db_ref)
    codec = codec_for(spec["type"])
    if not codec.uses_pool:
        if spec.get("source_type") == "duckdb":
            metadata = codec.describe(_saved_source_spec(db_ref, spec), table)
            return {"table": table, "create_sql": metadata["ddl"], "db": codec.meta(spec)}
        if spec["type"] != "duckdb" and type(codec).create_sql is RefCodec.create_sql:
            raise ValueError(f"{spec['type']} source does not support show_create_table")
        return {
            "table": table,
            "create_sql": codec.create_sql(spec),
            "db": codec.meta(spec),
        }
    conn, meta = _acquire(db_ref, read_only=True)
    try:
        cur = _cursor(conn)
        return {
            "table": table,
            "create_sql": codec.read_create_sql(cur, table),
            "db": meta,
        }
    except Exception:
        _invalidate(db_ref, read_only=True)
        raise
    finally:
        _release(conn)


def execute(db_ref: str, sql: str, params=None, commit: bool = True) -> dict:
    """DDL/DML（写操作）。返回 {affected_rows, elapsed_ms}。连接复用（读写 Engine 池）。

    params 支持跨库占位符：sqlite ? / doris %s（内部 _format_sql 适配）。

    Doris 写路径会话级关闭 enable_insert_strict（用户决策 B：ETL INSERT 的类型
    截断/越界不整批失败，坏数据变形落表由巡检兜底）——每次执行幂等 SET，覆盖
    池化连接残留的会话变量；SET 失败（老版本无此变量）保持默认严格。
    """
    if _is_duckdb(db_ref):
        # Local CSV/Excel warehouse writes retain their connector whitelist.
        # Remote, sampled and metadata-only sources must never reach it.
        spec = _file_capability_spec(db_ref, "execute")
        if spec["source_type"] not in ("csv", "excel") or "://" in spec["location"]:
            raise ValueError(f"{spec['source_type']} source does not support execute writes")
        if params is not None and not (isinstance(params, (dict, list, tuple)) and not params):
            raise ValueError("file warehouse execute does not support parameter binding")
        spec = _saved_source_spec(db_ref, spec)
        if (spec.get("_source_config") or {}).get("format"):
            raise ValueError("formatted file source does not support execute writes")
        connector = _duckdb_connector(spec)
        try:
            result = connector.execute_write(sql)
        finally:
            connector.close()
        return {
            "affected_rows": result.get("affected_rows"),
            "elapsed_ms": result.get("elapsed_ms"),
            "db": _duckdb_meta(spec, read_only=False),
        }
    conn, meta = _acquire(db_ref, read_only=False)
    try:
        cur = _cursor(conn)
        # 会话参数由 codec 初始化，例如 Doris 的插入严格模式。
        try:
            codec_for(meta["type"]).session_setup(cur, read_only=False)
        except Exception:  # noqa: BLE001 —— 无此变量的版本保持默认严格
            pass
        t0 = time.time()
        sql_f, params_f = _format_sql(sql, params, meta["type"])
        cur.execute(sql_f, params_f) if params_f is not None else cur.execute(sql_f)
        affected = cur.rowcount
        if commit:
            conn.commit()
        return {
            "affected_rows": affected,
            "elapsed_ms": int((time.time() - t0) * 1000),
            "db": meta,
        }
    except Exception:
        if meta["type"] != "sqlite":
            try:
                conn.rollback()
            except Exception:
                pass
        _invalidate(db_ref, read_only=False)
        raise
    finally:
        _release(conn)


# ==========================================================================
# 批量写
# ==========================================================================
def executemany(db_ref: str, sql: str, rows: list[tuple], commit: bool = True) -> dict:
    """批量写：单语句多行（游标 executemany）。落库批量 upsert 的底层入口。

    占位符适配同 execute：SQL 写 ? （sqlite）或 %s（doris/mysql），调用方任选，
    这里按 db 类型统一翻译；rows 是 tuple/list 序列。

    返回 {submitted_rows, affected_rows, elapsed_ms, db}。
      submitted_rows 提交行数（恒为 len(rows)）
      affected_rows  驱动报告的受影响行数（pymysql 批量 INSERT 通常=行数；
                     个别驱动返回 -1，消费方以 submitted_rows 为准做幂等对账）

    原子性说明（勿违背）：Doris 无跨语句事务——本函数是"批提交 + 失败抛出"，
    不宣称整批回滚。需要部分成功语义时由上层 inspection_persist 按行收集失败重试。
    """
    if _is_duckdb(db_ref):
        from dataswarm.knowledge.engine.access.dialect_registry import db_type_of_ref

        kind = db_type_of_ref(db_ref)
        if kind != "duckdb":
            raise ValueError(f"{kind} source does not support executemany")
        if rows:
            raise ValueError(
                "duckdb:// 文件数据源不支持 executemany 批量写入"
                "（csv/excel 物化写入请用 execute 单语句）"
            )
    if not rows:
        return {
            "submitted_rows": 0,
            "affected_rows": 0,
            "elapsed_ms": 0,
            "db": {"type": None},
        }
    conn, meta = _acquire(db_ref, read_only=False)
    try:
        cur = _cursor(conn)
        t0 = time.time()
        sql_f, _ = _format_sql(sql, None, meta["type"])
        if meta["type"] != "sqlite":
            sql_f = sql_f.replace("?", "%s")
        cur.executemany(sql_f, [tuple(r) for r in rows])
        affected = cur.rowcount if getattr(cur, "rowcount", -1) is not None else -1
        if commit:
            conn.commit()
        return {
            "submitted_rows": len(rows),
            "affected_rows": int(affected),
            "elapsed_ms": int((time.time() - t0) * 1000),
            "db": meta,
        }
    except Exception:
        if meta["type"] != "sqlite":
            try:
                conn.rollback()
            except Exception:
                pass
        _invalidate(db_ref, read_only=False)
        raise
    finally:
        _release(conn)


# ==========================================================================
# 跨库 cursor/columns/row 适配
# ==========================================================================
def _cursor(conn):
    """sqlite 的 conn 可直接 execute，但统一用 cursor 更一致。

    SQLAlchemy _ConnectionFairy 有 .cursor()（代理底层 DBAPI）；sqlite3/pymysql 原生连接也有。
    """
    if hasattr(conn, "cursor"):
        return conn.cursor()
    return conn  # sqlite Connection 也支持 execute


def _release(conn):
    """归还借出的连接到 Engine 池（fairy.close() 是归还非真关；直连则真关）。

    每个操作函数 finally 必须调它，否则 SQLAlchemy 池的连接不归还、fairy 泄漏。
    """
    try:
        conn.close()
    except Exception:
        pass


def ping(db_ref: str) -> dict:
    """探活：能建连/执行 SELECT 1 即 ok（workspace probe / datasource probe 用）。

    sqlite/doris/mysql 走 _acquire + close；duckdb 走桥接 test_connection。
    """
    if _is_duckdb(db_ref):
        spec = parse_db_ref(db_ref)
        codec = codec_for(spec["type"])
        factory = _duckdb_connector if spec["type"] == "duckdb" else getattr(codec, "_connector", None)
        if not callable(factory):
            raise ValueError(f"{spec['type']} source does not support ping")
        spec = _saved_source_spec(db_ref, spec)
        connector = factory(spec)
        try:
            result = connector.test_connection()
            return {"ok": bool(result.get("ok")), "meta": codec.meta(spec)}
        finally:
            connector.close()
    conn, meta = _acquire(db_ref, read_only=True)
    try:
        conn.close()
        return {"ok": True, "meta": meta}
    except Exception:
        _invalidate(db_ref, read_only=True)
        raise


def _columns(cur) -> list[str]:
    if cur.description:
        return [d[0] for d in cur.description]
    return []


def _row_to_list(row) -> list:
    """sqlite Row / pymysql tuple / fairy cursor tuple → list。"""
    if hasattr(row, "values"):
        return list(row.values())  # sqlite3.Row
    return list(row)


# ==========================================================================
# CLI（subprocess 调用形态）
# ==========================================================================
def _emit(payload: dict) -> None:
    print(json.dumps(payload, ensure_ascii=True, indent=2))


def _md_table(columns: list[str], rows: list) -> str:
    if not columns:
        return "(no result set)"
    header = "| " + " | ".join(columns) + " |"
    sep = "| " + " | ".join("---" for _ in columns) + " |"
    body = ["| " + " | ".join(str(c) for c in r) + " |" for r in rows]
    return "\n".join([header, sep, *body])


def action_probe(args):
    conn, meta = _acquire(args.db_ref, read_only=True)
    try:
        if meta["type"] == "sqlite":
            tables_list = tables(args.db_ref)["tables"]
            ver = sqlite3.sqlite_version
        else:
            # Doris/mysql：fairy 代理底层 pymysql 连接，get_server_info 透传
            ver = conn.get_server_info()
            tables_list = "（用 --action tables 列表）"
        _emit(
            {
                "status": "ok",
                "db": meta,
                "server_version": ver,
                "tables": tables_list if isinstance(tables_list, list) else None,
            }
        )
    finally:
        _release(conn)


def action_tables(args):
    _emit(tables(args.db_ref))


def action_schema(args):
    if not args.table:
        _emit({"error": "schema 需要 --table"})
        return
    _emit(schema(args.db_ref, args.table))


def action_query(args):
    if not args.sql:
        _emit({"error": "query 需要 --sql"})
        return
    try:
        r = query(args.db_ref, args.sql)
        r["md_table"] = _md_table(r["columns"], r["rows"])
        _emit(r)
    except Exception as exc:
        _emit({"error": f"{type(exc).__name__}: {exc}"})


def action_execute(args):
    if not args.sql:
        _emit({"error": "execute 需要 --sql"})
        return
    if not args.confirm:
        _emit({"error": "execute 是写操作，需 --confirm", "sql": args.sql})
        return
    try:
        _emit(execute(args.db_ref, args.sql))
    except Exception as exc:
        _emit({"error": f"{type(exc).__name__}: {exc}"})


def action_list_indexes(args):
    if not args.table:
        _emit({"error": "list-indexes 需要 --table"})
        return
    try:
        _emit(list_indexes(args.db_ref, args.table))
    except Exception as exc:
        _emit({"error": f"{type(exc).__name__}: {exc}"})


def action_show_create(args):
    if not args.table:
        _emit({"error": "show-create 需要 --table"})
        return
    try:
        _emit(show_create_table(args.db_ref, args.table))
    except Exception as exc:
        _emit({"error": f"{type(exc).__name__}: {exc}"})


def build_parser():
    p = argparse.ArgumentParser(
        description="公共数据库连接器（dataswarm.knowledge.engine.access.db_connector）"
    )
    p.add_argument(
        "--action",
        required=True,
        choices=[
            "probe",
            "tables",
            "schema",
            "query",
            "execute",
            "list-indexes",
            "show-create",
        ],
    )
    p.add_argument(
        "--db-ref",
        help="库引用：sqlite://path 或 doris://host:port/db 或 mysql://... 不传读 config 默认",
    )
    p.add_argument("--sql")
    p.add_argument("--table")
    p.add_argument("--confirm", action="store_true")
    return p


def _prompt_no_db() -> None:
    """无 db-ref 且无 config 默认时，提示用户先配置库地址。"""
    _emit(
        {
            "error": "未指定数据库",
            "hint": "请先配置默认数据库，或调用时传 --db-ref",
            "how_to": {
                "config_file": str(_DATASOURCE_CONFIG),
                "example": "echo 'default_db: doris://' > ~/.jiuwenswarm/config/datasource.yaml",
                "db_ref_formats": [
                    "sqlite://path/to/db.sqlite",
                    "doris://host:9030/database",
                    "doris://  (用 DORIS_* 环境变量补全)",
                    "mysql://host:3306/database",
                ],
            },
        }
    )


def main():
    args = build_parser().parse_args()
    # db_ref 为空时查 config 默认；都没有 → 提示用户先配置
    if not args.db_ref:
        configured = default_db_ref()
        if configured:
            args.db_ref = configured
        else:
            _prompt_no_db()
            return 1
    {
        "probe": action_probe,
        "tables": action_tables,
        "schema": action_schema,
        "query": action_query,
        "execute": action_execute,
        "list-indexes": action_list_indexes,
        "show-create": action_show_create,
    }[args.action](args)
    return 0


if __name__ == "__main__":
    sys.exit(main())
