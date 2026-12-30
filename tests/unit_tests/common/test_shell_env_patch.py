# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""命令执行层环境变量补丁（dataswarm.upstream_patches.shell_env）的单测。"""

from __future__ import annotations

import asyncio
import inspect

import pytest

from dataswarm.upstream_patches import shell_env
from jiuwenswarm.agents.harness.common.tools import bash_tool_safety


@pytest.fixture(autouse=True)
def _reset_install_flags():
    shell_env.reset_installed_flag()
    bash_tool_safety.reset_installed_flag()
    yield
    shell_env.reset_installed_flag()
    bash_tool_safety.reset_installed_flag()


def test_shell_env_patch_covers_all_three_execute_paths() -> None:
    """execute_cmd / execute_cmd_background / execute_cmd_stream 都要被 env patch 覆盖。

    execute_cmd_stream 是 web 前端 BashTool 实际走的路径（流式输出），漏 patch
    会导致 JIUWENSWARM_WORKSPACE_ID 不进 dwcli/skill 子进程（回归防线）。
    """
    from openjiuwen.harness.tools.shell.bash._tool import BashTool
    from openjiuwen.core.sys_operation.local.shell_operation import ShellOperation

    shell_env.install_shell_env_patch()
    for attr in ("execute_cmd", "execute_cmd_background", "execute_cmd_stream"):
        fn = getattr(ShellOperation, attr, None)
        assert fn is not None, attr
        assert getattr(fn, "jiuwenswarm_env_wrapped", False), attr

    # 基座的安全钩子在内层，会话 ID 的暂存在外层；重复安装不会重复包装。
    assert getattr(BashTool.invoke, "jiuwenswarm_safety_wrapped", False)
    assert getattr(BashTool.invoke, "dataswarm_shell_session_hint", False)
    assert getattr(BashTool.stream, "dataswarm_shell_session_hint", False)
    installed_invoke = BashTool.invoke
    shell_env.install_shell_env_patch()
    assert BashTool.invoke is installed_invoke


def test_tool_wrappers_store_session_id_for_env_lookup() -> None:
    """工具调用期间能读到会话 ID，调用结束后恢复原值；没有 session 或调用出错时也不留残留。"""
    seen: list[str | None] = []

    class _Session:
        def __init__(self, session_id: str) -> None:
            self._session_id = session_id

        def get_session_id(self) -> str:
            return self._session_id

    async def original_invoke(self, inputs, **kwargs):
        seen.append(shell_env._SESSION_ID_HINT.get())
        return "ok"

    async def original_stream(self, inputs, **kwargs):
        seen.append(shell_env._SESSION_ID_HINT.get())
        yield "chunk"

    async def failing_invoke(self, inputs, **kwargs):
        raise RuntimeError("boom")

    wrapped_invoke = shell_env._wrap_invoke_with_session_hint(original_invoke)
    wrapped_stream = shell_env._wrap_stream_with_session_hint(original_stream)
    wrapped_failing = shell_env._wrap_invoke_with_session_hint(failing_invoke)

    async def run() -> None:
        assert await wrapped_invoke(None, {}, session=_Session("s1")) == "ok"
        async for _ in wrapped_stream(None, {}, session=_Session("s2")):
            pass
        assert await wrapped_invoke(None, {}) == "ok"
        with pytest.raises(RuntimeError):
            await wrapped_failing(None, {}, session=_Session("s3"))
        assert shell_env._SESSION_ID_HINT.get() is None

    asyncio.run(run())
    assert seen == ["s1", "s2", None]


def test_env_resolution_uses_session_hint_first(monkeypatch: pytest.MonkeyPatch) -> None:
    """三级查找的第一级是工具调用时暂存的会话 ID。"""
    monkeypatch.setattr(
        "jiuwenswarm.server.runtime.session.session_metadata.get_session_metadata",
        lambda session_id, *args, **kwargs: {"workspace_id": "bank"} if session_id == "hinted" else {},
    )
    token = shell_env._SESSION_ID_HINT.set("hinted")
    try:
        env = shell_env._workspace_env_for_current_session()
    finally:
        shell_env._SESSION_ID_HINT.reset(token)
    assert env == {"JIUWENSWARM_WORKSPACE_ID": "bank", "JIUWENSWARM_SESSION_ID": "hinted"}


def test_env_stream_wrapper_merges_workspace_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """execute_cmd_stream wrapper（async generator 形态）合并 workspace env 且保留原 kwargs。"""
    from openjiuwen.core.sys_operation import shell_process_registry as reg
    from openjiuwen.core.sys_operation.local.shell_operation import ShellOperation

    captured: dict[str, str] = {}

    async def fake_original(self, command, **kwargs):
        captured.update(kwargs.get("environment") or {})
        yield "chunk"

    def fake_metadata(session_id, *args, **kwargs):
        return {"workspace_id": "bank"} if session_id == "web_test_ws" else {}

    monkeypatch.setattr(
        "jiuwenswarm.server.runtime.session.session_metadata.get_session_metadata",
        fake_metadata,
    )

    original_stream = ShellOperation.execute_cmd_stream
    try:
        # 把类方法换成 fake original 再装 patch，让 wrapper 包住可观察的 fake
        shell_env.reset_installed_flag()
        ShellOperation.execute_cmd_stream = fake_original
        shell_env._patch_shell_operation_env()
        wrapped = ShellOperation.execute_cmd_stream

        async def run_wrapped() -> None:
            token = reg.set_shell_session_id("web_test_ws")
            try:
                async for _ in wrapped(None, "echo hi", environment={"A": "1"}):
                    pass
            finally:
                reg.reset_shell_session_id(token)

        asyncio.run(run_wrapped())
    finally:
        ShellOperation.execute_cmd_stream = original_stream
        shell_env.reset_installed_flag()

    assert captured.get("JIUWENSWARM_WORKSPACE_ID") == "bank"
    assert captured.get("JIUWENSWARM_SESSION_ID") == "web_test_ws"
    assert captured.get("A") == "1"

    # 无会话上下文（contextvar 未 set，trace fallback 也不可用）：不注入 workspace env
    captured.clear()

    async def run_no_sid() -> None:
        async for _ in wrapped(None, "echo hi", environment={"A": "1"}):
            pass

    asyncio.run(run_no_sid())
    assert "JIUWENSWARM_WORKSPACE_ID" not in captured
    assert captured.get("A") == "1"


def test_env_resolution_falls_back_to_current_session(monkeypatch: pytest.MonkeyPatch) -> None:
    """shell registry contextvar 丢失时（DeepAgent 派发链断层），经
    openjiuwen current-session contextvar 解析 session_id 并注入 workspace env。

    BashTool 写 history 就靠 get_current_session()，该 contextvar 在 tool 执行
    context 中被验证存活，是最可靠的 fallback。
    """
    from openjiuwen.core import session as sess_mod
    from openjiuwen.core.sys_operation.shell_process_registry import _shell_session_id

    class _FakeSession:
        def get_session_id(self) -> str:
            return "web_test_ws"

    def fake_metadata(session_id, *args, **kwargs):
        return {"workspace_id": "bank"} if session_id == "web_test_ws" else {}

    monkeypatch.setattr(
        "jiuwenswarm.server.runtime.session.session_metadata.get_session_metadata",
        fake_metadata,
    )

    async def run() -> dict[str, str]:
        _shell_session_id.set(None)  # 模拟 shell registry contextvar 断裂
        token = sess_mod._current_session.set(_FakeSession())
        try:
            return shell_env._workspace_env_for_current_session()
        finally:
            sess_mod._current_session.reset(token)

    env = asyncio.run(run())
    assert env.get("JIUWENSWARM_WORKSPACE_ID") == "bank"
    assert env.get("JIUWENSWARM_SESSION_ID") == "web_test_ws"


def test_shell_env_patch_pins_utf8_decode_alongside_utf8_env() -> None:
    """平台不变量：注入 UTF-8 env 的同时必须把解码端 ``options.encoding`` 也钉成 UTF-8。

    只注入 env 不改解码 → 子进程写 UTF-8、框架按 locale(cp936) 解 → Windows 中文
    必乱码；Linux 因 locale 本就是 UTF-8 恰好自洽，故该缺陷只在 Windows 暴露。
    这里锁死「注入编码 == 解码编码」这条不变量（平台级回归防线）。
    """
    from openjiuwen.core.sys_operation.local.shell_operation import ShellOperation

    seen: dict = {}

    async def fake_original(self, command, **kwargs):
        seen.update(kwargs)
        yield "chunk"

    original_stream = ShellOperation.execute_cmd_stream
    try:
        shell_env.reset_installed_flag()
        ShellOperation.execute_cmd_stream = fake_original
        shell_env._patch_shell_operation_env()
        wrapped = ShellOperation.execute_cmd_stream

        async def run(**kwargs) -> None:
            async for _ in wrapped(None, "echo hi", **kwargs):
                pass

        asyncio.run(run())
        env = seen.get("environment") or {}
        assert env.get("PYTHONUTF8") == "1"
        assert env.get("PYTHONIOENCODING") == "utf-8"
        assert (seen.get("options") or {}).get("encoding") == "utf-8"

        # 调用方显式指定的 encoding 不被覆盖（setdefault 语义），其余 options 保留
        seen.clear()
        asyncio.run(run(options={"encoding": "latin-1", "chunk_size": 8}))
        assert seen["options"]["encoding"] == "latin-1"
        assert seen["options"]["chunk_size"] == 8
    finally:
        ShellOperation.execute_cmd_stream = original_stream
        shell_env.reset_installed_flag()


def test_accepts_options_matches_real_signatures() -> None:
    """签名判定基线：只有 execute_cmd / execute_cmd_stream 收 ``options``。

    ``execute_cmd_background`` 立即返回 PID、不经 handler 解码，签名里没有
    ``options``——给它注入会 TypeError。openjiuwen 若改签名，此测试先炸。
    """
    from openjiuwen.core.sys_operation.local.shell_operation import ShellOperation

    assert "options" in inspect.signature(ShellOperation.execute_cmd).parameters
    assert "options" in inspect.signature(ShellOperation.execute_cmd_stream).parameters
    assert "options" not in inspect.signature(ShellOperation.execute_cmd_background).parameters


def test_background_path_gets_env_but_no_options_kwarg() -> None:
    """后台路径必须只注入 env、不注入 options（否则真方法 TypeError）。"""
    from openjiuwen.core.sys_operation.local.shell_operation import ShellOperation

    seen: dict = {}

    async def fake_bg(self, command, **kwargs):
        seen.update(kwargs)
        return "ok"

    original_bg = ShellOperation.execute_cmd_background
    try:
        shell_env.reset_installed_flag()
        ShellOperation.execute_cmd_background = fake_bg
        shell_env._patch_shell_operation_env()
        asyncio.run(ShellOperation.execute_cmd_background(None, "sleep 1"))
    finally:
        ShellOperation.execute_cmd_background = original_bg
        shell_env.reset_installed_flag()

    assert "options" not in seen
    assert (seen.get("environment") or {}).get("PYTHONIOENCODING") == "utf-8"
    assert (seen.get("environment") or {}).get("PYTHONUTF8") == "1"


def test_env_injects_pinned_release_of_the_session(monkeypatch: pytest.MonkeyPatch) -> None:
    """会话在知识引擎固定了 Release 时注入 DATASWARM_RELEASE_ID；未固定不注入。"""
    from dataswarm.knowledge.client.analysis_client import AnalysisClient

    monkeypatch.setattr(
        "jiuwenswarm.server.runtime.session.session_metadata.get_session_metadata",
        lambda session_id, *args, **kwargs: {"workspace_id": "bank"} if session_id == "hinted" else {},
    )
    monkeypatch.setattr(AnalysisClient, "session_release", lambda self, session_id, workspace_id="": "rel_pin")
    token = shell_env._SESSION_ID_HINT.set("hinted")
    try:
        env = shell_env._workspace_env_for_current_session()
    finally:
        shell_env._SESSION_ID_HINT.reset(token)
    assert env == {"JIUWENSWARM_WORKSPACE_ID": "bank", "JIUWENSWARM_SESSION_ID": "hinted",
                   "DATASWARM_RELEASE_ID": "rel_pin"}

    monkeypatch.setattr(AnalysisClient, "session_release", lambda self, session_id, workspace_id="": "")
    token = shell_env._SESSION_ID_HINT.set("hinted")
    try:
        env = shell_env._workspace_env_for_current_session()
    finally:
        shell_env._SESSION_ID_HINT.reset(token)
    assert "DATASWARM_RELEASE_ID" not in env


def test_env_resolves_member_sessions_to_the_host_binding(monkeypatch: pytest.MonkeyPatch) -> None:
    """swarm 成员会话（{host_sid}:{agent_id}）没有自己的元数据：归到宿主会话的空间与版本绑定（D7）。"""
    from dataswarm.knowledge.client.analysis_client import AnalysisClient

    seen_release: list[str] = []
    def fake_release(self, session_id, workspace_id=""):
        seen_release.append(session_id)
        return "rel_pin" if session_id == "host" else ""
    monkeypatch.setattr(AnalysisClient, "session_release", fake_release)
    monkeypatch.setattr(
        "jiuwenswarm.server.runtime.session.session_metadata.get_session_metadata",
        lambda session_id, *args, **kwargs: {"workspace_id": "bank"} if session_id == "host" else {},
    )
    token = shell_env._SESSION_ID_HINT.set("host:reviewer-1")
    try:
        env = shell_env._workspace_env_for_current_session()
    finally:
        shell_env._SESSION_ID_HINT.reset(token)
    # 元数据与版本绑定都取宿主会话；JIUWENSWARM_SESSION_ID 仍是成员自己的编号
    assert env == {"JIUWENSWARM_WORKSPACE_ID": "bank", "JIUWENSWARM_SESSION_ID": "host:reviewer-1",
                   "DATASWARM_RELEASE_ID": "rel_pin"}
    assert seen_release == ["host"]

