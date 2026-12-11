# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""DataSwarm regressions extracted from base tests; unchanged base cases are excluded."""

from __future__ import annotations
import pytest


@pytest.fixture()
def sessions_dir(tmp_path, monkeypatch):
    d = tmp_path / "sessions"
    d.mkdir()
    monkeypatch.setattr("jiuwenswarm.server.runtime.session.session_metadata.get_agent_sessions_dir", lambda: d)
    from jiuwenswarm.server.runtime.session.session_metadata import (
        _METADATA_CACHE,
        _METADATA_QUEUE,
        _SESSION_REBIND_GEN,
    )

    _METADATA_CACHE.clear()
    _SESSION_REBIND_GEN.clear()
    _METADATA_QUEUE.join()
    return d


def _drain_queue():
    from jiuwenswarm.server.runtime.session.session_metadata import _METADATA_QUEUE

    _METADATA_QUEUE.join()


def test_analysis_effort_persists_only_explicit_chat_changes(sessions_dir):
    from jiuwenswarm.server.runtime.session import session_metadata as module

    module.sync_session_request_metadata(session_id="effort", analysis_effort="deep")
    module._METADATA_QUEUE.join()
    module.sync_session_request_metadata(session_id="effort", analysis_effort="quick", is_chat_turn=False)
    module._METADATA_QUEUE.join()
    assert module.get_session_metadata("effort")["analysis_effort"] == "deep"
    module.sync_session_request_metadata(session_id="effort")
    module._METADATA_QUEUE.join()
    assert module.get_session_metadata("effort")["analysis_effort"] == "deep"
    module.sync_session_request_metadata(session_id="effort", analysis_effort="quick")
    module._METADATA_QUEUE.join()
    assert module.get_session_metadata("effort")["analysis_effort"] == "quick"


def test_workspace_id_first_lock_writes(sessions_dir):
    """workspace_id 首次锁定：磁盘为空 → 首条带参请求写入"""
    from jiuwenswarm.server.runtime.session.session_metadata import (
        init_session_metadata,
        sync_session_request_metadata,
        get_session_metadata,
    )

    init_session_metadata(session_id="ws1")
    sync_session_request_metadata(session_id="ws1", workspace_id="bank")
    _drain_queue()
    assert get_session_metadata("ws1")["workspace_id"] == "bank"


def test_stale_workspace_snapshot_cannot_overwrite_first_disk_lock(sessions_dir):
    """Two first writers may race, but the first value on disk stays authoritative."""
    from jiuwenswarm.server.runtime.session.session_metadata import (
        _write_metadata_sync,
        get_session_metadata,
        init_session_metadata,
    )

    init_session_metadata(session_id="ws_race")
    _write_metadata_sync("ws_race", {**get_session_metadata("ws_race", cache_bust=True), "workspace_id": "bank"})
    stale = get_session_metadata("ws_race", cache_bust=True)
    stale["workspace_id"] = "shop"
    _write_metadata_sync("ws_race", stale)
    assert get_session_metadata("ws_race", cache_bust=True)["workspace_id"] == "bank"


def test_workspace_id_locked_ignores_request_value(sessions_dir):
    """已锁定 workspace_id 后，请求带不同值（含切回 default）→ 不覆盖。

    方案 A 核心回归：bank 会话运行期间全局切到 default，后续 chat.send
    带 workspace_id="default" 也不得把归属迁走。
    """
    from jiuwenswarm.server.runtime.session.session_metadata import (
        init_session_metadata,
        sync_session_request_metadata,
        get_session_metadata,
    )

    init_session_metadata(session_id="ws2", workspace_id="bank")
    for intruder in ("default", "shop", ""):
        sync_session_request_metadata(session_id="ws2", workspace_id=intruder)
    _drain_queue()
    assert get_session_metadata("ws2")["workspace_id"] == "bank", "归属终身不可变"


def test_workspace_id_legacy_metadata_locks_once(sessions_dir):
    """存量旧 metadata（无 workspace_id 字段）→ 首条带参请求完成一次初始化"""
    from jiuwenswarm.server.runtime.session.session_metadata import (
        _write_metadata_sync,
        sync_session_request_metadata,
        get_session_metadata,
    )

    _write_metadata_sync("ws_legacy", {"session_id": "ws_legacy", "project_dir": ""})
    sync_session_request_metadata(session_id="ws_legacy", workspace_id="bank")
    _drain_queue()
    assert get_session_metadata("ws_legacy")["workspace_id"] == "bank"
    sync_session_request_metadata(session_id="ws_legacy", workspace_id="default")
    _drain_queue()
    assert get_session_metadata("ws_legacy")["workspace_id"] == "bank"


def test_workspace_id_none_keeps_existing(sessions_dir):
    """请求不带 workspace_id（None）→ 磁盘值不变（含锁定值保持）"""
    from jiuwenswarm.server.runtime.session.session_metadata import (
        init_session_metadata,
        sync_session_request_metadata,
        get_session_metadata,
    )

    init_session_metadata(session_id="ws3", workspace_id="bank")
    sync_session_request_metadata(session_id="ws3")
    _drain_queue()
    assert get_session_metadata("ws3")["workspace_id"] == "bank"


def test_update_session_metadata_workspace_id_first_lock(sessions_dir):
    """update_session_metadata 同语义：空 → 写入；已锁定 → 忽略请求值。

    当前全仓调用方均不传 workspace_id，此处为防御性收口的契约保护。
    """
    from jiuwenswarm.server.runtime.session.session_metadata import (
        init_session_metadata,
        update_session_metadata,
        get_session_metadata,
    )

    init_session_metadata(session_id="ws4")
    update_session_metadata(session_id="ws4", workspace_id="bank")
    _drain_queue()
    assert get_session_metadata("ws4")["workspace_id"] == "bank"
    update_session_metadata(session_id="ws4", workspace_id="shop")
    _drain_queue()
    assert get_session_metadata("ws4")["workspace_id"] == "bank"
