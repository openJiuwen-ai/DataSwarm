# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""tests/unit/channel 分层测试共用的环境。

多数据源改造之后，读取业务库必须带已登记的 ``source_id``，并且要有所属的工作空间。
这里登记一个指向真实 sqlite 文件的数据源，把工作空间上下文固定下来，
测试不再依赖开发机上真实的工作空间登记。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any, Iterator

import pytest

from dataswarm.knowledge.engine.access.connectors import sqlalchemy_connector
from dataswarm.knowledge.engine.common import workspace_context
from dataswarm.knowledge.engine.datasource import store

SOURCE_ID = "orders"


def authorize_source(monkeypatch: pytest.MonkeyPatch, db_ref: str, source_id: str = SOURCE_ID) -> None:
    """让数据源 ``source_id`` 通过业务访问前的授权检查，并指向 ``db_ref``。

    授权检查原本要读工作空间的数据源登记。这里把它换成固定的结果，
    测试不必往元库里登记数据源；其他数据源仍然算作未登记。
    """
    from dataswarm.knowledge.engine.access.connectors.errors import QueryValidationError
    from dataswarm.knowledge.engine.datasource import access

    row = {
        "source_id": source_id,
        "workspace_id": "test",
        "source_type": "sqlite",
        "db_ref": db_ref,
        "enabled": True,
        "config_version": 1,
        "config": {},
    }

    def resolve(requested_id: str = "", requested_ref: str = "", workspace_id=None):
        if requested_id != source_id:
            raise QueryValidationError("source_id is required for business access")
        return access.ResolvedSource("test", dict(row))

    monkeypatch.setattr(access, "resolve_source", resolve)


def use_connector_for_source(monkeypatch: pytest.MonkeyPatch, connector, source_id: str, config: dict) -> None:
    """业务读取数据源 ``source_id`` 时，直接使用给定的连接器对象，不按数据源类型去创建。

    适用于连接器本身已经在测试里搭好的情形（例如带着假客户端的采样存储连接器）。
    """
    from dataswarm.knowledge.engine.datasource import access
    from dataswarm.knowledge.engine.access.connectors.manager import ConnectorManager

    row = {
        "source_id": source_id,
        "workspace_id": "test",
        "source_type": connector.source.source_type,
        "db_ref": f"{connector.source.source_type}://unused",
        "enabled": True,
        "config_version": 1,
        "config": config,
    }
    monkeypatch.setattr(access, "resolve_source", lambda *args, **kwargs: access.ResolvedSource("test", dict(row)))
    monkeypatch.setattr(ConnectorManager, "source", lambda self, requested: connector.source)
    monkeypatch.setattr(ConnectorManager, "get", lambda self, requested: connector)


@pytest.fixture
def registered_source(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, Any]]:
    """登记数据源 ``orders``：一个 sqlite 文件，里面有一张表 ``t``，两行数据 ``(1, 'x')``、``(2, 'y')``。"""
    path = tmp_path / "orders.db"
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE t (a INTEGER, b TEXT)")
        conn.executemany("INSERT INTO t VALUES (?, ?)", [(1, "x"), (2, "y")])
    row = {
        "source_id": SOURCE_ID,
        "workspace_id": "test",
        "source_type": "sqlite",
        "db_ref": f"sqlite://{path}",
        "enabled": True,
        "config_version": 1,
        "config": {"path": str(path)},
    }
    context = workspace_context.WorkspaceContext("test", "test", row["db_ref"], f"sqlite://{tmp_path / 'meta.db'}")
    monkeypatch.setenv("JIUWENSWARM_DATA_ROOTS", str(tmp_path))
    monkeypatch.setattr(workspace_context, "current_workspace", lambda: context)
    monkeypatch.setattr(workspace_context, "resolve", lambda workspace_id=None: context)
    monkeypatch.setattr(workspace_context, "list_workspaces", lambda: [context])
    monkeypatch.setattr(workspace_context, "selected_workspace_id", lambda: "test")
    monkeypatch.setattr(store, "list_sources_readonly", lambda workspace_id=None: [row])
    yield row
    sqlalchemy_connector.clear_engine_cache(SOURCE_ID)


class RecordingConnector:
    """替换连接器上的查询和预检：记录调用参数，返回指定的结果。

    ``query_result`` / ``preflight_result`` 是返回的内容；设成异常时抛出这个异常。
    """

    def __init__(self) -> None:
        self.query_calls: list[tuple[str, int | None]] = []
        self.query_result: Any = None
        self.preflight_calls: list[str] = []
        self.preflight_result: Any = None

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def query(_connector, sql: str, params=None, limit: int = 100) -> dict:
            self.query_calls.append((sql, limit))
            if isinstance(self.query_result, Exception):
                raise self.query_result
            return self.query_result

        def preflight(_connector, sql: str) -> dict:
            self.preflight_calls.append(sql)
            if isinstance(self.preflight_result, Exception):
                raise self.preflight_result
            return self.preflight_result

        monkeypatch.setattr(sqlalchemy_connector.SQLAlchemyConnector, "query", query)
        monkeypatch.setattr(sqlalchemy_connector.SQLAlchemyConnector, "preflight", preflight)


@pytest.fixture
def recording_connector(monkeypatch: pytest.MonkeyPatch, registered_source: dict) -> Iterator[RecordingConnector]:
    """登记数据源，并把连接器的查询和预检换成可记录、可控的替身。"""
    recorder = RecordingConnector()
    recorder.install(monkeypatch)
    return recorder
