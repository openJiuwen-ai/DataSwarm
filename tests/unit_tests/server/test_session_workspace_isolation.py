# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""会话按数据源工作空间隔离（chat-workspace-isolation-plan）单元测试。

覆盖：
- to_session_info 透出 workspace_id
- project_adapter 三个列表接口的 workspace 归桶过滤
- CronJob.workspace_id 序列化 roundtrip 与旧数据兜底
"""
from __future__ import annotations

import pytest

from jiuwenswarm.server.runtime.session.session_info import to_session_info
from jiuwenswarm.server.runtime.gateway_adapter.project_adapter import (
    _load_pinned_sessions,
    _load_project_sessions,
    _session_matches_workspace,
    _workspace_bucket,
)
from jiuwenswarm.gateway.cron.models import CronJob


# ===========================================================================
# to_session_info 投影
# ===========================================================================
class TestToSessionInfoWorkspace:
    @staticmethod
    def test_workspace_id_passthrough():
        meta = {"session_id": "s1", "workspace_id": "bank"}
        info = to_session_info(meta)
        assert info["workspace_id"] == "bank"

    @staticmethod
    def test_workspace_id_missing_defaults_empty():
        info = to_session_info({"session_id": "s1"})
        assert info["workspace_id"] == ""

    @staticmethod
    def test_workspace_id_non_string_coerced():
        info = to_session_info({"session_id": "s1", "workspace_id": 123})
        assert info["workspace_id"] == "123"


# ===========================================================================
# 归桶与过滤辅助
# ===========================================================================
class TestWorkspaceBucket:
    @staticmethod
    def test_empty_and_default_normalize():
        assert _workspace_bucket("") == "default"
        assert _workspace_bucket(None) == "default"
        assert _workspace_bucket("default") == "default"

    @staticmethod
    def test_literal_passthrough():
        assert _workspace_bucket("bank") == "bank"
        assert _workspace_bucket(" bank ") == "bank"


class TestSessionMatchesWorkspace:
    @staticmethod
    def test_no_request_means_no_filter():
        assert _session_matches_workspace({"workspace_id": "bank"}, None)
        assert _session_matches_workspace({"workspace_id": "bank"}, "")

    @staticmethod
    def test_legacy_session_falls_into_default_bucket():
        # 存量会话无 workspace_id 字段 → 默认桶
        assert _session_matches_workspace({}, "default")
        assert not _session_matches_workspace({}, "bank")

    @staticmethod
    def test_exact_match():
        assert _session_matches_workspace({"workspace_id": "bank"}, "bank")
        assert not _session_matches_workspace({"workspace_id": "bank"}, "default")
        # 'default' 归属的会话请求 default 桶命中
        assert _session_matches_workspace({"workspace_id": "default"}, "default")


# ===========================================================================
# project_adapter 列表过滤（pinned / get_sessions）
# ===========================================================================
@pytest.fixture()
def sessions_with_workspace(tmp_path, monkeypatch):
    """两个工作空间各一条置顶 + 一条普通会话。"""
    from jiuwenswarm.server.runtime.session import session_metadata as sm

    d = tmp_path / "sessions"
    d.mkdir()
    monkeypatch.setattr(
        "jiuwenswarm.server.runtime.session.session_metadata.get_agent_sessions_dir",
        lambda: d,
    )
    monkeypatch.setattr(
        "jiuwenswarm.server.runtime.gateway_adapter.project_adapter.collect_all_sessions_metadata",
        lambda: [
            {
                "session_id": "ws-bank-pin",
                "title": "bank pin",
                "workspace_id": "bank",
                "pinned": True,
                "pin_order": 1,
                "channel_id": "web",
                "project_id": "",
                "cron_id": "",
                "last_user_message_at": 10.0,
                "work_mode": "work",
            },
            {
                "session_id": "ws-default-pin",
                "title": "default pin",
                # 存量无字段 → 默认桶
                "pinned": True,
                "pin_order": 2,
                "channel_id": "web",
                "project_id": "",
                "cron_id": "",
                "last_user_message_at": 9.0,
                "work_mode": "work",
            },
            {
                "session_id": "ws-bank-normal",
                "title": "bank normal",
                "workspace_id": "bank",
                "pinned": False,
                "channel_id": "web",
                "project_id": "",
                "cron_id": "",
                "last_user_message_at": 8.0,
                "work_mode": "work",
            },
            {
                "session_id": "ws-default-normal",
                "title": "default normal",
                "workspace_id": "",
                "pinned": False,
                "channel_id": "web",
                "project_id": "",
                "cron_id": "",
                "last_user_message_at": 7.0,
                "work_mode": "work",
            },
        ],
    )
    return d


class TestPinnedSessionsWorkspaceFilter:
    @staticmethod
    def test_no_param_returns_all(sessions_with_workspace):
        payload = _load_pinned_sessions(None)
        ids = {s["session_id"] for s in payload["sessions"]}
        assert ids == {"ws-bank-pin", "ws-default-pin"}

    @staticmethod
    def test_default_bucket_includes_legacy(sessions_with_workspace):
        payload = _load_pinned_sessions({"workspace_id": "default"})
        ids = {s["session_id"] for s in payload["sessions"]}
        assert ids == {"ws-default-pin"}

    @staticmethod
    def test_bank_bucket(sessions_with_workspace):
        payload = _load_pinned_sessions({"workspace_id": "bank"})
        ids = {s["session_id"] for s in payload["sessions"]}
        assert ids == {"ws-bank-pin"}


class TestProjectSessionsWorkspaceFilter:
    @staticmethod
    def test_filter_and_no_filter(sessions_with_workspace):
        # 未带 workspace_id → 不过滤（向后兼容）
        payload, err, _ = _load_project_sessions({"project_id": "default"}, "u1")
        assert err is None
        assert {s["session_id"] for s in payload["sessions"]} == {
            "ws-bank-normal", "ws-default-normal",
        }
        # 带 default → 仅默认桶（含空归属存量）
        payload, err, _ = _load_project_sessions(
            {"project_id": "default", "workspace_id": "default"}, "u1"
        )
        assert err is None
        assert {s["session_id"] for s in payload["sessions"]} == {"ws-default-normal"}
        # 带 bank → 仅 bank
        payload, err, _ = _load_project_sessions(
            {"project_id": "default", "workspace_id": "bank"}, "u1"
        )
        assert err is None
        assert {s["session_id"] for s in payload["sessions"]} == {"ws-bank-normal"}


# ===========================================================================
# CronJob.workspace_id 序列化
# ===========================================================================
class TestCronJobWorkspaceId:
    @staticmethod
    def _base_kwargs() -> dict:
        return {
            "name": "job",
            "cron_expr": "0 9 * * *",
            "timezone": "Asia/Shanghai",
            "description": "d",
            "targets": "web",
        }

    @staticmethod
    def test_roundtrip():
        job = CronJob.from_dict({
            **TestCronJobWorkspaceId._base_kwargs(),
            "id": "j1",
            "workspace_id": "bank",
        })
        assert job.workspace_id == "bank"
        d = job.to_dict()
        assert d["workspace_id"] == "bank"
        assert CronJob.from_dict(d).workspace_id == "bank"

    @staticmethod
    def test_legacy_data_defaults_empty():
        job = CronJob.from_dict({
            **TestCronJobWorkspaceId._base_kwargs(),
            "id": "j2",
        })
        assert job.workspace_id == ""
        assert job.to_dict()["workspace_id"] == ""

    @staticmethod
    def test_workspace_id_strips():
        job = CronJob.from_dict({
            **TestCronJobWorkspaceId._base_kwargs(),
            "id": "j3",
            "workspace_id": "  bank  ",
        })
        assert job.workspace_id == "bank"
