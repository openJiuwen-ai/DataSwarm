# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""空态工作空间列表语义：自动创建系统默认工作空间，而非返回空列表。

回归背景：CI ST 首跑 GET /api/dataagent/workspaces 曾返回 400
（WorkspaceNotConfigured 经 api 层 ValueError 兜底转 400），预检判服务不可达——
空态先是合法化为空列表；现为「首次进入即有默认空间可选」，会话默认有归属
（不绑定业务数据源，用户后续建源自动绑定）。创建失败仍按空态返回（页面可用），
其余配置错误照常上抛。
"""
from __future__ import annotations

import pytest

from dataswarm.knowledge.engine.workspace import service
from dataswarm.knowledge.engine.access import db_connector
from dataswarm.knowledge.engine.common import workspace_store
from dataswarm.knowledge.engine.common import workspace_context as wc


@pytest.fixture()
def isolated_workspace_env(monkeypatch, tmp_path):
    """隔离工作空间数据面：yaml 指向 tmp 不存在路径，注册表/元库落 tmp。"""
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    monkeypatch.setattr(
        db_connector, "_datasource_config_path", lambda: config_dir / "datasource.yaml"
    )
    monkeypatch.setattr(workspace_store, "_config_dir", lambda: config_dir)
    return config_dir


def test_list_workspaces_creates_default_when_empty(isolated_workspace_env):
    """完全空态：首次 list 自动创建系统默认工作空间（空绑定）并返回。"""
    payload = service.list_workspaces()
    assert len(payload["workspaces"]) == 1
    ws = payload["workspaces"][0]
    assert ws["workspace_id"] == service.DEFAULT_WORKSPACE_ID
    assert ws["name"] == service.DEFAULT_WORKSPACE_NAME
    assert ws["origin"] == "ui"
    assert ws["business"] is None  # 默认不绑定数据源
    assert ws["sources"] == []
    # 注册行与元库文件真实落地（元库经 ensure_system_schema 建表）
    rows = workspace_store.list_workspaces()
    assert [row["workspace_id"] for row in rows] == [service.DEFAULT_WORKSPACE_ID]
    assert (isolated_workspace_env / f"workspace_{service.DEFAULT_WORKSPACE_ID}.db").is_file()


def test_list_workspaces_default_creation_is_idempotent(isolated_workspace_env):
    """默认空间已存在（重复 list / 二次进入）不重复创建。"""
    first = service.list_workspaces()
    second = service.list_workspaces()
    assert second == first
    assert len(workspace_store.list_workspaces()) == 1


def test_list_workspaces_keeps_existing_without_default(isolated_workspace_env):
    """已有工作空间（非空态）不触发默认空间创建。"""
    workspace_store.create_workspace("已有空间", "sqlite:///biz.db", workspace_id="existing")
    payload = service.list_workspaces()
    assert [ws["workspace_id"] for ws in payload["workspaces"]] == ["existing"]
    assert payload["workspaces"][0]["business"] is None


def test_workspace_lists_only_its_owned_sources(isolated_workspace_env, monkeypatch):
    from dataswarm.knowledge.engine.datasource import store as source_store

    monkeypatch.setattr(source_store, "_initialized_refs", set())
    workspace_store.create_workspace("A", workspace_id="ws-a")
    workspace_store.create_workspace("B", workspace_id="ws-b")
    source_store.insert_source("orders-a", "mysql", "Orders A", {},
                               "mysql://db:3306/orders", workspace_id="ws-a")
    source_store.insert_source("orders-b", "mysql", "Orders B", {},
                               "mysql://db:3306/orders", workspace_id="ws-b")

    payload = service.list_workspaces()["workspaces"]
    by_id = {row["workspace_id"]: row for row in payload}
    assert [source["source_id"] for source in by_id["ws-a"]["sources"]] == ["orders-a"]
    assert [source["source_id"] for source in by_id["ws-b"]["sources"]] == ["orders-b"]
    assert by_id["ws-a"]["business"] is None


def test_list_workspaces_uses_resolved_contexts_for_sources_once(isolated_workspace_env, monkeypatch):
    """一次空间列表只解析一次登记表，汇总各空间源时不重新 resolve 全部空间。"""
    from dataswarm.knowledge.engine.datasource import store as source_store

    monkeypatch.setattr(source_store, "_initialized_refs", set())
    for index in range(6):
        workspace_id = f"ws-{index}"
        workspace_store.create_workspace(f"空间{index}", workspace_id=workspace_id)
        source_store.insert_source(
            f"src-{index}", "mysql", f"源{index}", {},
            f"mysql://db:3306/db{index}", workspace_id=workspace_id,
        )

    calls = 0
    original = wc._workspace_records

    def counted_records():
        nonlocal calls
        calls += 1
        return original()

    monkeypatch.setattr(wc, "_workspace_records", counted_records)
    monkeypatch.setattr(
        source_store,
        "list_sources",
        lambda *_args, **_kwargs: pytest.fail("workspace list must not resolve per workspace"),
    )

    workspaces = service.list_workspaces()["workspaces"]

    assert calls == 1
    assert {ws["workspace_id"]: [s["source_id"] for s in ws["sources"]] for ws in workspaces} == {
        f"ws-{index}": [f"src-{index}"] for index in range(6)
    }


def test_list_business_sources_uses_resolved_contexts(isolated_workspace_env, monkeypatch):
    """业务源全量汇总同样复用一次工作空间解析结果。"""
    from dataswarm.knowledge.engine.datasource import store as source_store

    monkeypatch.setattr(source_store, "_initialized_refs", set())
    for index in range(3):
        workspace_id = f"ws-{index}"
        workspace_store.create_workspace(f"空间{index}", workspace_id=workspace_id)
        source_store.insert_source(
            f"src-{index}", "mysql", f"源{index}", {},
            f"mysql://db:3306/db{index}", workspace_id=workspace_id,
        )

    calls = 0
    original = wc._workspace_records

    def counted_records():
        nonlocal calls
        calls += 1
        return original()

    monkeypatch.setattr(wc, "_workspace_records", counted_records)
    monkeypatch.setattr(
        source_store,
        "list_sources",
        lambda *_args, **_kwargs: pytest.fail("business sources list must not resolve per workspace"),
    )

    rows = service._registered_sources()

    assert calls == 1
    assert sorted(source["source_id"] for source in rows) == [
        "src-0", "src-1", "src-2"
    ]


def test_workspace_rejects_default_business_source(isolated_workspace_env):
    with pytest.raises(ValueError, match="default business source"):
        service.create_workspace({"name": "legacy", "business_db_ref": "sqlite:///biz.db"})


def test_list_workspaces_swallows_concurrent_default_creation(monkeypatch):
    """并发首开：对手已建好默认空间（already exists）被吞掉，按空态返回不 500。"""

    def no_workspace():
        raise wc.WorkspaceNotConfigured("no business database configured")

    monkeypatch.setattr(wc, "list_workspaces", no_workspace)

    def lost_race(payload):
        raise ValueError("workspace_id already exists: default-ws")

    monkeypatch.setattr(service, "create_workspace", lost_race)
    assert service.list_workspaces() == {"workspaces": []}


def test_list_workspaces_survives_default_creation_failure(monkeypatch):
    """默认空间创建失败（非已存在类错误）：记日志后按空态返回，不向页面上抛。"""

    def no_workspace():
        raise wc.WorkspaceNotConfigured("no business database configured")

    monkeypatch.setattr(wc, "list_workspaces", no_workspace)
    monkeypatch.setattr(
        service, "create_workspace", lambda payload: (_ for _ in ()).throw(RuntimeError("disk full"))
    )
    assert service.list_workspaces() == {"workspaces": []}


def test_list_workspaces_still_surfaces_invalid_config(monkeypatch):
    def broken():
        raise wc.WorkspaceContextError("invalid custom workspace registry: boom")

    monkeypatch.setattr(wc, "_workspace_records", broken)
    with pytest.raises(wc.WorkspaceContextError, match="boom"):
        service.list_workspaces()
