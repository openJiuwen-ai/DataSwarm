# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""数据域元库访问层。

每个工作空间有一个元数据库，数据域的各个模块（指标、语义、知识、术语、分析执行等）
都通过本模块连接它、执行语句、取回结果。

- 连接层走 db_connector._acquire（SQLAlchemy Engine 池），不自建连接。
- 占位符跨库：SQLite 用 ?，MySQL 用 %s（_exec 按连接的实际类型适配）。
- 建表以 deploy/schema/ddl/ 为唯一真相源，由 web.schema.ensure 应用（init_db）。
"""

from __future__ import annotations

import logging
import os
import threading
import uuid
from pathlib import Path

from dataswarm.knowledge.engine.common import timeutil
from dataswarm.knowledge.engine.common.paths import get_user_workspace_dir

# 公共连接器：唯一连接层（SQLAlchemy Engine 池）。
from dataswarm.knowledge.engine.access import db_connector  # type: ignore  # noqa: E402
from dataswarm.knowledge.engine.common import workspace_context

logger = logging.getLogger(__name__)


# --------------------------------------------------------------------------
# 系统元数据库引用
# --------------------------------------------------------------------------
def _resolve_metadata_db_ref() -> str:
    """解析默认的系统元数据库 db-ref。

    优先级：环境变量 JIUWENSWARM_ORCH_DB > 配置里的 metadata_db > 本地 SQLite 回退。
    多工作空间下每个请求用各自工作空间的元库（见 workspace_context），这里只是
    没有工作空间上下文时的默认值。
    """
    env = os.environ.get("JIUWENSWARM_ORCH_DB", "").strip()
    if env:
        return env if "://" in env else f"sqlite://{env}"
    configured = db_connector.metadata_db_ref()
    if configured:
        return configured
    # 没有配置元库时回退到本地 SQLite，方便开箱即用
    fallback = Path(get_user_workspace_dir()) / "metadata.db"
    fallback.parent.mkdir(parents=True, exist_ok=True)
    return f"sqlite://{fallback}"


META_DB_REF = _resolve_metadata_db_ref()
_is_sqlite = META_DB_REF.startswith("sqlite://")

_write_lock = threading.Lock()

# 已随数据开发一起退役的表。它们只建在存量元库里，新元库不再创建；
# init_db 启动时把残留的删掉，避免留着没人读写的表。
_RETIRED_TABLES = (
    "dw_tasks",
    "dw_task_runs",
    "dw_task_instances",
    "dw_workflows",
    "dw_workflow_nodes",
    "dw_layer_registry",
    "table_lineage",
    "column_lineage",
    "plan",
    "plan_table",
)


def _now() -> str:
    return timeutil.now_iso()


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


def _connect(db_path: Path | str | None = None):
    """可写连接（走 db_connector 的 SQLAlchemy Engine 池）。

    db_path=None 时连当前工作空间的元数据库；传 db_path 时连指定的库
    （sqlite 路径或带 :// 的 db-ref）。返回的连接暴露 DBAPI 接口。
    """
    if db_path is None:
        # 每次调用都按当前工作空间解析，工作空间隔离的请求不会复用进程级的默认元库。
        meta_ref = workspace_context.current_workspace().metadata_db_ref
        conn, meta = db_connector._acquire(meta_ref, read_only=False)
        return conn
    ref = str(db_path) if "://" in str(db_path) else f"sqlite://{db_path}"
    conn, _meta = db_connector._acquire(ref, read_only=False)
    return conn


def _is_sqlite_conn(conn) -> bool:
    """探测连接是否 sqlite（取底层 dbapi_connection 的模块名判断）。"""
    underlying = getattr(conn, "dbapi_connection", conn)
    return "sqlite" in type(underlying).__module__.lower()


def _exec(conn, sql: str, params: tuple = ()):
    """跨库执行：占位符 ?→%s 适配（sqlite 留 ?，MySQL 用 %s）。"""
    if _is_sqlite_conn(conn):
        return conn.execute(sql, params) if params else conn.execute(sql)
    sql_t = sql.replace("?", "%s")
    cur = conn.cursor()
    cur.execute(sql_t, list(params)) if params else cur.execute(sql_t)
    return cur


def _fetch_dicts(conn, sql: str, params: tuple = ()) -> list[dict]:
    """执行查询并返回 list[dict]（列名→值），跨库通用。"""
    cur = _exec(conn, sql, params)
    rows = cur.fetchall()
    if not rows:
        return []
    if hasattr(rows[0], "keys"):  # sqlite3.Row
        return [dict(r) for r in rows]
    cols = [d[0] for d in cur.description] if cur.description else []
    return [dict(zip(cols, r)) for r in rows]


def _fetch_one_dict(conn, sql: str, params: tuple = ()) -> dict | None:
    cur = _exec(conn, sql, params)
    row = cur.fetchone()
    if row is None:
        return None
    if hasattr(row, "keys"):
        return dict(row)
    cols = [d[0] for d in cur.description] if cur.description else []
    return dict(zip(cols, row))


def _drop_retired_tables(meta_ref: str) -> None:
    """删除已随数据开发退役的表（幂等，SQLite 和 MySQL 都适用）。

    只动数据域自己的元库，不涉及用户的业务库。失败只记日志：残留的旧表不影响
    其余功能，下次启动会再试。
    """
    try:
        conn = _connect(meta_ref)
        try:
            for table in _RETIRED_TABLES:
                _exec(conn, f"DROP TABLE IF EXISTS {table}")
            conn.commit()
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001 —— 清理旧表失败不应阻断启动
        logger.warning("[meta-db] 清理已退役的表失败（下次启动会再试）: %s", exc)


def init_db() -> dict:
    """初始化当前工作空间的元数据库：幂等地建好全部元表，并清理已退役的表。

    目标元库取当前工作空间上下文；没有设置上下文时回退到模块级的默认元库。
    多工作空间下由启动流程逐个工作空间设置上下文后再调用。

    先建表、后清理：存量环境的运行时建表脚本目录里可能还留着已退役表的旧脚本，
    如果先清理，这些表会被随后的建表重新建出来。

    Returns:
        ensure_system_schema 的结果，包含方言和本次确保存在的表。
    """
    from dataswarm.knowledge.engine.common.schema.ensure import ensure_system_schema

    try:
        meta_ref = workspace_context.current_workspace().metadata_db_ref
    except Exception:  # noqa: BLE001 —— 没有工作空间上下文时用默认元库
        meta_ref = META_DB_REF
    with _write_lock:
        result = ensure_system_schema(meta_ref)
        _drop_retired_tables(meta_ref)
    logger.info("[meta-db] schema ensured dialect=%s tables=%d", result["dialect"], len(result["ensured_tables"]))
    return result
