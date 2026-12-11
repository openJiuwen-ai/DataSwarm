# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""sql 域统一协议单测（方案 §3.1：返回格式 / limit / 预检 / 失败时的返回）。

读取业务库必须带已登记的 source_id（多数据源改造之后）。这里登记一个真实的 sqlite 文件
作为数据源，连接器换成可记录、可控的替身。覆盖：
  - run_sql 返回 columns / rows / truncated / row_count / elapsed_ms，rows 是行列表
  - limit 传给连接器；limit<=0 按服务端上限处理
  - explain 是独立的预检路径，不拼 limit；连接器不提供预检时返回 SKIPPED
  - 没有数据源、或语句要写数据时，返回 ok:false（HTTP 状态码由 controller 负责）
"""

from __future__ import annotations

import pytest

from dataswarm.knowledge.engine.sql import service as svc

SOURCE_ID = "orders"


# --------------------------------------------------------------------------
# 返回格式：rows 是行列表，columns / truncated / row_count / elapsed_ms 齐全
# --------------------------------------------------------------------------
def test_run_sql_returns_full_envelope(registered_source):
    out = svc.run_sql(None, "SELECT a, b FROM t ORDER BY a", source_id=SOURCE_ID)
    assert out["ok"] is True
    assert out["rows"] == [[1, "x"], [2, "y"]]
    assert out["columns"] == ["a", "b"]
    assert out["truncated"] is False
    assert out["row_count"] == 2
    assert isinstance(out["elapsed_ms"], int)
    assert out["source_id"] == SOURCE_ID
    assert "db_ref" not in out  # 连接串不随接口返回


def test_run_sql_reports_truncation(registered_source):
    out = svc.run_sql(None, "SELECT a FROM t ORDER BY a", limit=1, source_id=SOURCE_ID)
    assert out["ok"] is True
    assert out["rows"] == [[1]]
    assert out["truncated"] is True
    assert out["row_count"] == 1


# --------------------------------------------------------------------------
# limit：传给连接器；<=0 时用服务端上限（10000），不是「只取 0 行」
# --------------------------------------------------------------------------
def test_run_sql_passes_limit_to_connector(recording_connector):
    recording_connector.query_result = {
        "ok": True,
        "columns": [],
        "rows": [],
        "row_count": 0,
        "truncated": False,
        "elapsed_ms": 0,
    }
    svc.run_sql(None, "SELECT 1", limit=200, source_id=SOURCE_ID)
    assert recording_connector.query_calls == [("SELECT 1", 200)]


@pytest.mark.parametrize("limit", [0, -1])
def test_run_sql_limit_not_positive_uses_server_maximum(recording_connector, limit):
    recording_connector.query_result = {
        "ok": True,
        "columns": [],
        "rows": [],
        "row_count": 0,
        "truncated": False,
        "elapsed_ms": 0,
    }
    svc.run_sql(None, "SELECT 1", limit=limit, source_id=SOURCE_ID)
    assert recording_connector.query_calls == [("SELECT 1", 10_000)]


# --------------------------------------------------------------------------
# 预检（explain）：独立的路径，不拼 limit
# --------------------------------------------------------------------------
def test_explain_sql_returns_execution_plan(registered_source):
    out = svc.explain_sql(None, "SELECT a FROM t", source_id=SOURCE_ID)
    assert out["ok"] is True
    assert out["status"] == "CHECKED"
    assert out["method"] == "EXPLAIN QUERY PLAN"
    assert isinstance(out["explain"], list) and out["explain"]


def test_explain_sql_sends_the_query_to_preflight_unchanged(recording_connector):
    recording_connector.preflight_result = {"ok": True, "status": "CHECKED", "explain": [[1, "detail", "t"]]}
    out = svc.explain_sql(None, "SELECT a FROM t", source_id=SOURCE_ID)
    assert out["ok"] is True
    assert out["explain"] == [[1, "detail", "t"]]
    assert recording_connector.preflight_calls == ["SELECT a FROM t"]
    assert recording_connector.query_calls == []  # 预检不走普通查询，也就不会被拼上 limit


def test_explain_sql_skipped_when_connector_has_no_preflight(registered_source, monkeypatch):
    from dataswarm.knowledge.engine.access.connectors import sqlalchemy_connector

    monkeypatch.setattr(sqlalchemy_connector.SQLAlchemyConnector, "preflight", None)
    out = svc.explain_sql(None, "SELECT a FROM t", source_id=SOURCE_ID)
    assert out["ok"] is True
    assert out["status"] == "SKIPPED"
    assert out.get("explain", []) == []


def test_explain_sql_rejects_writes(registered_source):
    """产品对用户的数据库只读：预检也只接受查询语句，写入语句直接拒绝。"""
    out = svc.explain_sql(None, 'INSERT INTO "t" SELECT a FROM "orders"', source_id=SOURCE_ID)
    assert out["ok"] is False


# --------------------------------------------------------------------------
# 没有数据源时：不连接数据库，返回 ok:false
# --------------------------------------------------------------------------
@pytest.mark.parametrize("db_ref", ["", None])
def test_run_sql_without_source_is_rejected(db_ref):
    out = svc.run_sql(db_ref, "SELECT 1")  # type: ignore[arg-type]
    assert out["ok"] is False
    assert "source_id is required" in out["error"]


def test_run_sql_rejects_connection_string_instead_of_source():
    out = svc.run_sql("sqlite:///outside.db", "SELECT 1")
    assert out["ok"] is False
    assert "db_ref is not a source selector" in out["error"]


# --------------------------------------------------------------------------
# 失败时的返回（service 层返回 ok:false，HTTP 状态码由 controller 定）
# --------------------------------------------------------------------------
def test_run_sql_error_envelope(recording_connector):
    recording_connector.query_result = RuntimeError("boom")
    out = svc.run_sql(None, "SELECT 1", source_id=SOURCE_ID)
    assert out["ok"] is False
    assert "boom" in out["error"]
    assert out["error_code"] == "query_failed"


def test_explain_sql_error_envelope(recording_connector):
    recording_connector.preflight_result = RuntimeError("boom")
    out = svc.explain_sql(None, "SELECT 1", source_id=SOURCE_ID)
    assert out["ok"] is False
    assert "boom" in out["error"]


# --------------------------------------------------------------------------
# 元库角色（role 不是 business）：数据源标识不适用，连接串为空时回退到
# 当前工作空间的元库
# --------------------------------------------------------------------------
class _FakeMetaConnector:
    def __init__(self):
        self.query_result: object = {
            "row_count": 1,
            "truncated": False,
            "columns": ["n"],
            "rows": [[1]],
            "elapsed_ms": 3,
        }
        self.query_calls: list[tuple] = []

    def query(self, db_ref, sql, *args, **kwargs):
        self.query_calls.append((db_ref, sql, kwargs.get("limit")))
        if isinstance(self.query_result, Exception):
            raise self.query_result
        return self.query_result


@pytest.fixture
def meta_workspace(monkeypatch):
    from dataswarm.knowledge.engine.common import workspace_context as wctx

    fake = _FakeMetaConnector()
    monkeypatch.setattr(svc, "db_connector", fake)
    context = wctx.WorkspaceContext("default", "默认", "sqlite://business.db", "sqlite://meta.db")
    monkeypatch.setattr(wctx, "_workspace_records", lambda: [context])
    monkeypatch.setattr(wctx, "current_workspace", lambda: context)
    return fake


@pytest.mark.parametrize("db_ref", ["", None])
def test_metadata_query_without_ref_uses_workspace_metadata_db(meta_workspace, db_ref):
    out = svc.run_sql(db_ref, "SELECT 1", role="metadata")  # type: ignore[arg-type]
    assert out["ok"] is True
    assert meta_workspace.query_calls == [("sqlite://meta.db", "SELECT 1", 100)]
    assert out["db_ref"] == "sqlite://meta.db"


def test_metadata_query_error_envelope(meta_workspace):
    meta_workspace.query_result = RuntimeError("boom")
    out = svc.run_sql("sqlite://meta.db", "SELECT 1", role="metadata")
    assert out["ok"] is False
    assert "boom" in out["error"]


def test_explicit_ref_fails_closed_without_workspace(monkeypatch):
    monkeypatch.setattr(
        svc.workspace_context,
        "resolve",
        lambda workspace_id=None: (_ for _ in ()).throw(svc.workspace_context.WorkspaceContextRequired(["a", "b"])),
    )
    with pytest.raises(svc.workspace_context.WorkspaceContextRequired):
        svc._resolve_db_ref("sqlite://outside.db")
