# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""SQLAlchemy 关系型数据库连接器。"""

from __future__ import annotations

import time
import hashlib
import json
import os
from threading import RLock
from typing import Any

from .base import (
    Connector,
    SourceDefinition,
    build_catalog,
    build_schema,
    register_engine,
)
from .errors import ConnectorDependencyError, ConnectorError
from .database_scope import declared_database, validate_database_sql
from .sql_guard import validate_read_only_sql

try:
    from sqlalchemy import create_engine, inspect, text
    from sqlalchemy.engine import URL, Engine
except ImportError:  # pragma: no cover - exercised in minimal installations
    create_engine = inspect = text = None
    URL = Engine = Any


_ENGINE_CACHE: dict[tuple[str, int, str, str], Any] = {}
_ENGINE_LOCK = RLock()


def _require_sqlalchemy() -> None:
    if create_engine is None:
        raise ConnectorDependencyError("SQLAlchemy is not installed")


def _url_for(source: SourceDefinition) -> Any:
    _require_sqlalchemy()
    config = source.config
    source_type = source.source_type
    port: int | None
    if source_type in {"postgresql", "postgres", "hologres"}:
        # Hologres 复用 PG 驱动，但默认端口为 80。
        # URL 参数需与 db_connector 的 PostgreSQL codec 保持一致。
        driver = "postgresql+psycopg"
        port = int(config.get("port") or (80 if source_type == "hologres" else 5432))
    elif source_type in {"mysql", "mariadb", "doris", "starrocks"}:
        driver = "mysql+pymysql"
        port = int(config.get("port") or (9030 if source_type == "doris" else 3306))
    elif source_type == "sqlserver":
        driver = "mssql+pyodbc"
        port = int(config.get("port") or 1433)
    elif source_type == "oracle":
        driver = "oracle+oracledb"
        port = int(config.get("port") or 1521)
    elif source_type == "sqlite":
        from pathlib import Path
        from .paths import resolve_local_path

        sqlite_path = resolve_local_path(str(config.get("path") or config.get("database") or ""))
        return URL.create("sqlite", database=Path(sqlite_path).as_uri(), query={"mode": "ro", "uri": "true"})
    else:
        raise ConnectorError(f"unsupported SQLAlchemy source type: {source_type}")
    query = {"charset": "utf8mb4"} if driver == "mysql+pymysql" else {}
    database = str(config.get("database") or "")
    username: str | None = str(config.get("user") or "")
    password: str | None = str(config.get("password") or "")
    if source_type == "sqlserver":
        query["driver"] = str(config.get("driver") or "ODBC Driver 18 for SQL Server")
        if "\\" in str(config.get("host") or ""):
            # A named instance resolves its own endpoint; appending a TCP port
            # breaks LocalDB and SQL Browser instance discovery.
            port = None
        if str(config.get("trusted_connection", "")).strip().lower() in {"true", "1", "yes"}:
            username = password = None
            query["Trusted_Connection"] = "yes"
        from dataswarm.knowledge.engine.access.connection_options import sqlserver_tls_options

        try:
            query.update(sqlserver_tls_options(config))
        except ValueError as exc:
            raise ConnectorError(str(exc)) from exc
    if source_type in {"postgresql", "postgres", "hologres"}:
        from dataswarm.knowledge.engine.access.connection_options import pg_search_path_options

        try:
            options = pg_search_path_options(config.get("schema"))
        except ValueError as exc:
            raise ConnectorError(str(exc)) from exc
        if options:
            query["options"] = options
    if config.get("ssl_mode"):
        query["sslmode"] = str(config["ssl_mode"])
    return URL.create(
        driver,
        username=username,
        password=password,
        host=str(config.get("host") or ""),
        port=port,
        database=database,
        query=query,
    )


@register_engine("sqlalchemy")
class SQLAlchemyConnector(Connector):
    engine = "sqlalchemy"

    def __init__(self, source: SourceDefinition):
        self.source = source

    def _engine(self) -> Any:
        _require_sqlalchemy()
        fingerprint = hashlib.sha256(
            json.dumps([self.source.source_type, self.source.config], sort_keys=True, default=str).encode("utf-8")
        ).hexdigest()
        key = (self.source.source_id, self.source.config_version, self.source.credential_version, fingerprint)
        with _ENGINE_LOCK:
            cached = _ENGINE_CACHE.get(key)
            if cached is None:
                # 新代次/新凭据建立新池；旧池立即停止分配新请求，已借出的连接在归还后排空。
                for old_key in [item for item in _ENGINE_CACHE if item[0] == self.source.source_id and item != key]:
                    old = _ENGINE_CACHE.pop(old_key)
                    old.dispose()
                kwargs: dict[str, Any] = {"pool_pre_ping": True, "pool_recycle": 1800}
                for name, option in (("JIUWENSWARM_DB_POOL_SIZE", "pool_size"),
                                     ("JIUWENSWARM_DB_MAX_OVERFLOW", "max_overflow")):
                    value = os.environ.get(name, "")
                    if value.isdigit():
                        kwargs[option] = int(value)
                if self.source.source_type == "sqlite":
                    kwargs = {"connect_args": {"timeout": 60, "check_same_thread": False}}
                kwargs["hide_parameters"] = True
                cached = create_engine(_url_for(self.source), **kwargs)
                _ENGINE_CACHE[key] = cached
            return cached

    def test_connection(self) -> dict:
        try:
            with self._engine().connect() as connection:
                connection.execute(text("SELECT 1"))
            return {"ok": True, "message": "connection successful", "engine": self.engine}
        except Exception as exc:
            return {"ok": False, "error": str(exc), "engine": self.engine}

    def catalog(self) -> dict:
        from dataswarm.knowledge.engine.access.dialect_registry import is_system_schema

        database = declared_database(self.source.source_type, self.source.config)
        inspector = inspect(self._engine())
        datasets: list[dict] = []
        schemas = [database] if database is not None else inspector.get_schema_names()
        for schema_name in schemas:
            # 系统 schema 不作为业务数据集返回，排除名单由方言档维护。
            if is_system_schema(self.source.source_type, schema_name):
                continue
            for name in inspector.get_table_names(schema=schema_name):
                datasets.append(
                    {"name": name, "schema": schema_name, "type": "table"}
                )
            for name in inspector.get_view_names(schema=schema_name):
                datasets.append({"name": name, "schema": schema_name, "type": "view"})
        # 同时提供扁平 datasets 和按 schema 分组的视图。
        return build_catalog(
            source_id=self.source.source_id, engine=self.engine, datasets=datasets
        )

    def schema(self, dataset: str, schema_name: str | None = None) -> dict:
        database = declared_database(self.source.source_type, self.source.config)
        if database is not None:
            if schema_name is not None and schema_name != database:
                raise ConnectorError("database is outside the declared source scope")
            from dataswarm.knowledge.engine.access.ref_codec import table_identifier_parts
            from dataswarm.knowledge.engine.access.dialect_registry import sqlglot_dialect

            try:
                # With a separate schema selector, dataset is a literal table
                # name from the catalog and can legitimately contain dots.
                parts = (
                    [dataset]
                    if schema_name is not None
                    else table_identifier_parts(
                        dataset, sqlglot_dialect(self.source.source_type), max_parts=3
                    )
                )
            except ValueError as exc:
                raise ConnectorError("invalid dataset name") from exc
            # A leading catalog does not change the scope: the database must still be the declared one.
            if len(parts) > 1 and parts[-2] != database:
                raise ConnectorError("database is outside the declared source scope")
            dataset, schema_name = parts[-1], database
        if schema_name is None and ("." in dataset or dataset.startswith(("[", '"', "`"))):
            from dataswarm.knowledge.engine.access.ref_codec import table_identifier_parts
            from dataswarm.knowledge.engine.access.dialect_registry import sqlglot_dialect

            parts = table_identifier_parts(dataset, sqlglot_dialect(self.source.source_type), max_parts=3)
            dataset = parts[-1]
            # A leading database does not change the schema: the connection already sees its schemas.
            schema_name = parts[-2] if len(parts) > 1 else None
        inspector = inspect(self._engine())
        columns = inspector.get_columns(dataset, schema=schema_name)
        # 主键与注释从 inspector 另取：get_columns 不含主键信息，注释则按方言
        # 可能缺失（dialect_registry 的 has_column_comment 记录了这点）。
        try:
            pk_info = inspector.get_pk_constraint(dataset, schema=schema_name) or {}
            pk_cols = {str(c) for c in (pk_info.get("constrained_columns") or [])}
        except Exception:  # noqa: BLE001 —— 部分方言不支持主键反射，退化为空
            pk_cols = set()
        return build_schema(
            source_id=self.source.source_id,
            dataset=dataset,
            schema_name=schema_name,
            columns=[
                {
                    "name": column.get("name"),
                    "type": str(column.get("type")),
                    "nullable": column.get("nullable"),
                    "default": column.get("default"),
                    "pk": str(column.get("name")) in pk_cols,
                    "comment": column.get("comment") or "",
                }
                for column in columns
            ],
        )

    def preview(self, dataset: str, limit: int = 100) -> dict:
        safe_limit = max(1, min(int(limit), 10_000))
        return self.query(f"SELECT * FROM {self._quote_dataset(dataset)}", limit=safe_limit)

    def query(self, sql: str, params=None, limit: int = 100) -> dict:
        query = validate_read_only_sql(sql, source_type=self.source.source_type)
        database = declared_database(self.source.source_type, self.source.config)
        if database is not None:
            validate_database_sql(sql, self.source.source_type, database)
        safe_limit = max(1, min(int(limit), 10_000))
        started = time.monotonic()
        with self._engine().connect() as connection:
            if params is not None and not isinstance(params, dict):
                from dataswarm.knowledge.engine.access.sql_parameters import positional_bindings

                query, params = positional_bindings(query, params, self.source.source_type)
            result = connection.execute(text(query), params or {})
            rows = result.fetchmany(safe_limit + 1)
            columns = list(result.keys())
        truncated = len(rows) > safe_limit
        rows = rows[:safe_limit]
        return {
            "ok": True,
            "source_id": self.source.source_id,
            "engine": self.engine,
            "columns": columns,
            "rows": [list(row) for row in rows],
            "row_count": len(rows),
            "truncated": truncated,
            "elapsed_ms": int((time.monotonic() - started) * 1000),
        }

    def preflight(self, sql: str) -> dict:
        """Explain a verified query on the same source pool, without executing it."""
        from dataswarm.knowledge.engine.access.dialect_registry import sqlglot_dialect
        import sqlglot
        from sqlglot import exp

        dialect = sqlglot_dialect(self.source.source_type)
        verified = validate_read_only_sql(sql, source_type=self.source.source_type)
        statement = sqlglot.parse_one(verified, read=dialect)
        if not isinstance(statement, exp.Query):
            raise ConnectorError("preflight requires a read-only query")
        database = declared_database(self.source.source_type, self.source.config)
        if database is not None:
            validate_database_sql(verified, self.source.source_type, database)
        if dialect == "tsql":
            return {"ok": True, "status": "SKIPPED", "reason": "SQL Server execution plan unavailable"}
        prefix = "EXPLAIN QUERY PLAN " if dialect == "sqlite" else "EXPLAIN "
        with self._engine().connect() as connection:
            result = connection.execute(text(prefix + verified))
            rows = [list(row) for row in result.fetchmany(1000)]
        return {"ok": True, "status": "CHECKED", "explain": rows, "method": prefix.strip()}

    def _quote_dataset(self, dataset: str) -> str:
        """按注册方言引用表名，支持 schema.table。

        MySQL 使用反引号，PostgreSQL 使用双引号，T-SQL 使用成对方括号。
        """
        from dataswarm.knowledge.engine.access.ref_codec import quoted_table_identifier
        from dataswarm.knowledge.engine.access.dialect_registry import sqlglot_dialect

        try:
            return quoted_table_identifier(dataset, sqlglot_dialect(self.source.source_type))
        except ValueError as exc:
            raise ConnectorError("invalid dataset name") from exc


def clear_engine_cache(source_id: str | None = None) -> None:
    with _ENGINE_LOCK:
        keys = list(_ENGINE_CACHE)
        for key in keys:
            if source_id is None or key[0] == source_id:
                engine = _ENGINE_CACHE.pop(key)
                engine.dispose()
