# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""会话按数据源工作空间隔离单元测试。

覆盖：
- to_session_info 透出 workspace_id
- 项目会话列表接口（置顶 / 项目会话）按工作空间过滤，没有记录的会话在默认空间显示
- 分叉会话继承源会话的工作空间
- 定时任务与数据工作空间的绑定（绑定、清除、未绑定的任务在默认空间执行）
"""
from __future__ import annotations

import json

import pytest

from dataswarm.knowledge.engine.common import workspace_context
from dataswarm.upstream_patches.cron_workspace import install_cron_default_workspace
from jiuwenswarm.agents.harness.common import session_ops_service
from jiuwenswarm.runtime import session_provisioner
from jiuwenswarm.runtime.cron import workspace_binding
from jiuwenswarm.server.control.store.project_queries import (
    load_pinned_sessions as _load_pinned_sessions,
)
from jiuwenswarm.server.control.store.project_queries import (
    load_project_sessions as _load_project_sessions,
)
from jiuwenswarm.server.control.store.project_queries import (
    session_matches_workspace as _session_matches_workspace,
)
from jiuwenswarm.server.runtime.session import session_metadata
from jiuwenswarm.server.runtime.session.session_info import to_session_info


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
# 过滤辅助
# ===========================================================================
class TestSessionMatchesWorkspace:
    @staticmethod
    def test_no_request_means_no_filter():
        assert _session_matches_workspace({"workspace_id": "bank"}, None)
        assert _session_matches_workspace({"workspace_id": "bank"}, "")

    @staticmethod
    @pytest.mark.parametrize("session", [{}, {"workspace_id": ""}, {"workspace_id": None}])
    def test_session_without_workspace_is_listed_in_the_default_one(session):
        assert _session_matches_workspace(session, "default")
        assert _session_matches_workspace(session, "default-ws")
        assert not _session_matches_workspace(session, "bank")

    @staticmethod
    def test_exact_match():
        assert _session_matches_workspace({"workspace_id": "bank"}, "bank")
        assert not _session_matches_workspace({"workspace_id": "bank"}, "default")
        assert not _session_matches_workspace({"workspace_id": "bank"}, "default-ws")
        # 'default' 归属的会话请求 default 桶命中
        assert _session_matches_workspace({"workspace_id": "default"}, "default")


# ===========================================================================
# 项目会话列表过滤（pinned / get_sessions）
# ===========================================================================
@pytest.fixture()
def sessions_with_workspace(tmp_path, monkeypatch):
    """两个工作空间各一条置顶 + 一条普通会话。"""
    d = tmp_path / "sessions"
    d.mkdir()
    monkeypatch.setattr(
        "jiuwenswarm.server.runtime.session.session_metadata.get_agent_sessions_dir",
        lambda: d,
    )
    monkeypatch.setattr(
        "jiuwenswarm.server.control.store.project_queries.collect_all_sessions_metadata",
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



@pytest.fixture()
def indexed_sessions(sessions_with_workspace, monkeypatch):
    """会话列表由会话索引提供：索引行只带索引字段，命中的分页再按 session_id 取完整元数据。"""
    from jiuwenswarm.server.control.store import project_queries
    from jiuwenswarm.server.runtime.session import project_index

    full = {s["session_id"]: s for s in project_queries.collect_all_sessions_metadata()}
    rows = [
        {"session_id": sid, **{key: s[key] for key in project_index._FIELDS if key in s}} for sid, s in full.items()
    ]
    monkeypatch.setattr(project_index, "query", lambda scan, render: render(rows, True))
    monkeypatch.setattr(project_index, "hydrate", lambda page, pinned=False: [full[r["session_id"]] for r in page])


class TestIndexedSessionsWorkspaceFilter:
    @staticmethod
    def test_pinned_from_index(indexed_sessions):
        payload = _load_pinned_sessions({"workspace_id": "bank"})
        assert {s["session_id"] for s in payload["sessions"]} == {"ws-bank-pin"}
        payload = _load_pinned_sessions({"workspace_id": "default"})
        assert {s["session_id"] for s in payload["sessions"]} == {"ws-default-pin"}

    @staticmethod
    def test_project_sessions_from_index_filter_before_paging(indexed_sessions):
        payload, err, _ = _load_project_sessions({"project_id": "default", "workspace_id": "bank", "limit": 1}, "u1")
        assert err is None
        assert payload["total"] == 1
        assert [s["session_id"] for s in payload["sessions"]] == ["ws-bank-normal"]
        payload, err, _ = _load_project_sessions({"project_id": "default", "workspace_id": "default", "limit": 1}, "u1")
        assert err is None
        assert payload["total"] == 1
        assert [s["session_id"] for s in payload["sessions"]] == ["ws-default-normal"]


# ===========================================================================
# 分叉会话
# ===========================================================================
@pytest.mark.parametrize("workspace_id", ["sales", ""])
def test_fork_inherits_workspace(tmp_path, monkeypatch, workspace_id):
    for module in (session_ops_service, session_metadata):
        monkeypatch.setattr(module, "get_agent_sessions_dir", lambda: tmp_path)
    source = tmp_path / "web_source"
    source.mkdir()
    (source / "metadata.json").write_text(
        json.dumps({"session_id": "web_source", "title": "source", "workspace_id": workspace_id}), encoding="utf-8"
    )

    session_ops_service.fork_session(source_session_id="web_source", target_session_id="web_fork", channel_id="web")

    forked = json.loads((tmp_path / "web_fork" / "metadata.json").read_text(encoding="utf-8"))
    assert forked["forked_from"] == "web_source"
    assert forked["workspace_id"] == workspace_id


# ===========================================================================
# 定时任务与数据工作空间的绑定
# ===========================================================================
@pytest.fixture
def binding_file(tmp_path, monkeypatch):
    path = tmp_path / "cron" / "cron_workspaces.json"
    monkeypatch.setattr(workspace_binding, "_binding_path", lambda: path)
    monkeypatch.setattr(workspace_binding, "_default_workspace", str)
    return path


class TestCronWorkspaceBinding:
    @staticmethod
    def test_bind_and_read_back(binding_file):
        workspace_binding.bind_cron_workspace("j1", "  bank  ")
        assert workspace_binding.get_cron_workspace("j1") == "bank"
        assert binding_file.is_file()

    @staticmethod
    def test_unbound_job_has_no_record(binding_file):
        assert workspace_binding.get_cron_workspace("j2") == ""
        assert not binding_file.exists()

    @staticmethod
    def test_empty_workspace_and_unbind_clear_the_binding(binding_file):
        workspace_binding.bind_cron_workspace("j1", "bank")
        workspace_binding.bind_cron_workspace("j2", "risk")
        workspace_binding.bind_cron_workspace("j1", "")
        workspace_binding.unbind_cron_workspace("j2")
        assert workspace_binding.get_cron_workspace("j1") == ""
        assert workspace_binding.get_cron_workspace("j2") == ""

    @staticmethod
    def test_unreadable_binding_file_is_treated_as_empty(binding_file):
        binding_file.parent.mkdir(parents=True)
        binding_file.write_text("{not json", encoding="utf-8")
        assert workspace_binding.get_cron_workspace("j1") == ""
        workspace_binding.bind_cron_workspace("j1", "bank")
        assert workspace_binding.get_cron_workspace("j1") == "bank"


class TestCronSessionWorkspace:
    """定时任务的执行会话进入哪个工作空间。"""

    @pytest.fixture(autouse=True)
    def configured(self, monkeypatch, binding_file):
        def configure(*names):
            records = [workspace_context.WorkspaceContext(name, name, f"b:{name}", f"m:{name}") for name in names]
            monkeypatch.setattr(workspace_context, "_workspace_records", lambda: records)

        install_cron_default_workspace()
        workspace_binding.bind_cron_workspace("bound", "bank")
        return configure

    @staticmethod
    def _resolve(**fields):
        return session_provisioner._resolve_create_workspace_id(session_provisioner.SessionCreateInput(channel_id="web", **fields))

    def test_bound_job_enters_its_workspace(self, configured):
        configured("default-ws", "bank")
        assert self._resolve(cron_id="bound") == "bank"

    @pytest.mark.parametrize("names, expected", [
        (("bank", "default-ws"), "default-ws"),
        (("default-ws", "default"), "default"),
        (("bank",), "bank"),
        (("bank", "risk"), ""),
    ])
    def test_unbound_job_enters_the_default_workspace(self, configured, names, expected):
        configured(*names)
        assert self._resolve(cron_id="page-job") == expected

    def test_plain_session_without_workspace_stays_unrecorded(self, configured):
        configured("default-ws", "bank")
        assert self._resolve() == ""

    def test_missing_configuration_leaves_the_session_unrecorded(self, monkeypatch):
        def missing():
            raise workspace_context.WorkspaceNotConfigured("none")

        monkeypatch.setattr(workspace_context, "_workspace_records", missing)
        assert self._resolve(cron_id="page-job") == ""
