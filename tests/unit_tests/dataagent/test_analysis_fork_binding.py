# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Fork 出的会话在建立版本绑定时继承来源会话的绑定（F_43 的缺陷修复规则）。

宿主 fork 复制会话元数据（``forked_from`` 与 ``workspace_id``）；rail 在 begin 时把来源
会话编号传给引擎（``forked_from`` 空值不发送），引擎 ``_ensure_product_session`` 建立一次性
绑定：fork 原样接管来源会话的绑定——来源固定的版本（可消费时），或者来源的「未绑定」
（实时语义）。没有可接管的绑定（无来源、来源没有产品会话）时才按
当时的 active 指针绑定：fork 继承复制历史的语义背景，而不是按 active 重新选版本。
"""
from __future__ import annotations

import sqlite3

import pytest

from dataswarm.knowledge.client import analysis_client
from dataswarm.knowledge.service import analysis_session

# 引擎规则的用例复用分析任务执行测试的隔离引擎夹具（临时元库 + 工作空间上下文桩）
from tests.unit_tests.dataagent.test_analysis_task_execution import runtime  # noqa: F401


def _db() -> str:
    """Return the metadata DB file of the isolated workspace context."""
    from dataswarm.knowledge.engine.common import workspace_context

    return workspace_context.current_workspace().metadata_db_ref.removeprefix("sqlite://")


def _ensure_tables(db: str) -> None:
    from dataswarm.knowledge.engine.common.schema.ensure import ensure_system_schema

    ensure_system_schema(f"sqlite://{db}")


def _seed_release(db: str, release_id: str, status: str = "ready") -> None:
    with sqlite3.connect(db) as conn:
        conn.execute(
            "INSERT INTO dw_workspace_releases (release_id, workspace_id, content_digest, asset_counts_json, created_at)"
            " VALUES (?, 'ws', ?, '{}', 't0')", (release_id, f"digest-{release_id}"),
        )
        conn.execute("INSERT INTO dw_workspace_release_bindings(workspace_id,release_id,status,created_at,updated_at) "
                     "VALUES ('ws',?,?,'t0','t0')", (release_id, status))


def _set_active(db: str, release_id: str) -> None:
    with sqlite3.connect(db) as conn:
        conn.execute("DELETE FROM dw_workspace_release_state WHERE workspace_id='ws'")
        conn.execute(
            "INSERT INTO dw_workspace_release_state (workspace_id, active_release_id, set_at, set_by)"
            " VALUES ('ws', ?, 't0', '')",
            (release_id,),
        )


def _invalidate(db: str, release_id: str) -> None:
    # 模拟 F_38 的级联：来源会话绑定后，它绑定的版本被确认的物理变化标为失效
    with sqlite3.connect(db) as conn:
        conn.execute(
            "UPDATE dw_workspace_release_bindings SET status='unbound', reason_detail='引用的物理对象已删除'"
            " WHERE release_id=?",
            (release_id,),
        )


def _begin(session_id: str, forked_from: str = "") -> None:
    analysis_session.handle({"operation": "begin", "session_id": session_id,
                             "workspace_id": "ws", "forked_from": forked_from})


def _bound(session_id: str) -> str | None:
    from dataswarm.knowledge.engine.sessions import service as session_service

    view = session_service.get_session(session_id)
    assert view is not None
    return view["release_id"]


# ---------------------------------------------------------------------------
# 引擎规则：begin 建立绑定时的取值（fork 继承 > active）
# ---------------------------------------------------------------------------

@pytest.mark.usefixtures("runtime")
def test_fork_inherits_the_release_its_source_pinned():
    db = _db()
    _ensure_tables(db)
    _seed_release(db, "rel_a")
    _seed_release(db, "rel_b")
    _set_active(db, "rel_b")
    from dataswarm.knowledge.engine.sessions import service as session_service

    session_service.bind_session("source-1", release_id="rel_a")
    _begin("fork-1", forked_from="source-1")
    # 继承来源的绑定，而不是当时的 active（rel_b）：fork 复制的历史就是 rel_a 的语义背景
    assert _bound("fork-1") == "rel_a"


@pytest.mark.usefixtures("runtime")
def test_fork_cannot_switch_when_the_pinned_release_is_unbound():
    db = _db()
    _ensure_tables(db)
    _seed_release(db, "rel_a")
    _seed_release(db, "rel_b")
    _set_active(db, "rel_b")
    from dataswarm.knowledge.engine.sessions import service as session_service

    session_service.bind_session("source-2", release_id="rel_a")
    _invalidate(db, "rel_a")
    with pytest.raises(session_service.ReleaseUnavailableError):
        _begin("fork-2", forked_from="source-2")
    assert session_service.get_session("fork-2") is None


@pytest.mark.usefixtures("runtime")
def test_fork_of_unbound_source_stays_unbound():
    """来源未绑定（实时语义）时 fork 也未绑定：即使此后工作空间又有了生效版本。

    清空生效版本后开的任务不绑定版本；用户随后再设一个生效版本，这时 fork 该任务，
    fork 复制的历史是实时语义下产生的，不能悄悄绑到新版本上（F_44：无绑定也是终态）。
    """
    db = _db()
    _ensure_tables(db)
    _seed_release(db, "rel_b")
    _set_active(db, "rel_b")
    from dataswarm.knowledge.engine.sessions import service as session_service

    session_service.bind_session("source-3")
    _begin("fork-3", forked_from="source-3")
    assert _bound("fork-3") is None
    # 之后生效版本再变化，已建立的「未绑定」也不会变
    _seed_release(db, "rel_c")
    _set_active(db, "rel_c")
    _begin("fork-3", forked_from="source-3")
    assert _bound("fork-3") is None


@pytest.mark.usefixtures("runtime")
def test_begin_without_fork_binds_active_as_before():
    db = _db()
    _ensure_tables(db)
    _seed_release(db, "rel_b")
    _set_active(db, "rel_b")
    _begin("plain-1")
    assert _bound("plain-1") == "rel_b"


@pytest.mark.usefixtures("runtime")
def test_fork_of_unknown_source_binds_active():
    db = _db()
    _ensure_tables(db)
    _seed_release(db, "rel_b")
    _set_active(db, "rel_b")
    _begin("fork-4", forked_from="never-existed")
    assert _bound("fork-4") == "rel_b"


@pytest.mark.usefixtures("runtime")
def test_binding_still_cannot_change_after_the_fork():
    from dataswarm.knowledge.engine.sessions import service as session_service

    db = _db()
    _ensure_tables(db)
    _seed_release(db, "rel_a")
    _seed_release(db, "rel_b")
    _set_active(db, "rel_b")
    session_service.bind_session("source-5", release_id="rel_a")
    _begin("fork-5", forked_from="source-5")
    _begin("fork-5", forked_from="source-5")  # 重复 begin 幂等：绑定不再变化
    assert _bound("fork-5") == "rel_a"
    with pytest.raises(session_service.BindingMismatchError):
        session_service.bind_session("fork-5", release_id="rel_b")  # 换绑仍被拒绝（S19 不变量不变）


# ---------------------------------------------------------------------------
# 通道：rail 把来源会话编号传给引擎；空值不发送
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_rail_sends_the_fork_source_with_begin(monkeypatch):
    from dataswarm.knowledge.client import analysis_rail

    class FakeClient:
        def __init__(self) -> None:
            self.calls: list[tuple[str, dict]] = []

        def call(self, operation: str, **arguments: object) -> dict:
            self.calls.append((operation, dict(arguments)))
            return {"analysis_id": ""}

    monkeypatch.setattr(
        analysis_rail, "get_session_metadata",
        lambda session_id: {"workspace_id": "ws", "work_mode": "work", "forked_from": "source-1"},
    )
    rail = analysis_rail.AnalysisRuntimeRail("fork-9")
    rail._client = FakeClient()  # 桩掉网络客户端，只看传参
    await rail.begin_turn(None)
    (operation, arguments), = rail._client.calls
    assert operation == "begin"
    assert arguments["forked_from"] == "source-1"
    assert arguments["workspace_id"] == "ws"


@pytest.mark.asyncio
async def test_rail_sends_no_forked_from_without_a_source(monkeypatch):
    from dataswarm.knowledge.client import analysis_rail

    class FakeClient:
        def __init__(self) -> None:
            self.calls: list[tuple[str, dict]] = []

        def call(self, operation: str, **arguments: object) -> dict:
            self.calls.append((operation, dict(arguments)))
            return {"analysis_id": ""}

    monkeypatch.setattr(
        analysis_rail, "get_session_metadata", lambda session_id: {"workspace_id": "ws", "work_mode": "work"},
    )
    rail = analysis_rail.AnalysisRuntimeRail("plain-9")
    rail._client = FakeClient()
    await rail.begin_turn(None)
    (operation, arguments), = rail._client.calls
    assert operation == "begin"
    assert arguments.get("forked_from", "") == ""


def test_body_drops_the_empty_forked_from():
    body = analysis_client._body("begin", {"session_id": "s", "workspace_id": "w", "forked_from": ""})
    assert "forked_from" not in body
    body = analysis_client._body("begin", {"forked_from": "source-1"})
    assert body == {"forked_from": "source-1"}