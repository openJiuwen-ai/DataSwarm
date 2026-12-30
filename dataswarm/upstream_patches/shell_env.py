# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""给 openjiuwen 的命令执行层注入工作空间环境变量，并统一 UTF-8 编解码。

Agent 的 ``bash`` 工具最终走 openjiuwen 的 ``ShellOperation``。这一层没有按调用注入环境变量的
入口，所以把 ``execute_cmd``、``execute_cmd_background``、``execute_cmd_stream`` 包一层：

- 按当前会话所属的数据工作空间，注入 ``JIUWENSWARM_WORKSPACE_ID`` 和 ``JIUWENSWARM_SESSION_ID``；
  swarm 成员会话（编号形如 ``{host_session_id}:{agent_id}``）没有自己的元数据与绑定，
  归到宿主会话注入（subagent 继承主 agent 的 Release）。
  ``dwcli`` 和技能脚本据此选择工作空间。会话在知识引擎固定了语义 Release 时还注入
  ``DATASWARM_RELEASE_ID``，让同一会话内所有技能与 ``dwcli`` 消费同一个固定版本。
- 注入 ``PYTHONUTF8``、``PYTHONIOENCODING``，并把输出解码固定为 UTF-8。Windows 默认按本地代码页
  编解码，子进程里的中文参数和输出会乱码；写入端和解码端必须一致，只改一端反而更糟。

调用方显式设置的环境变量和 ``options.encoding`` 不会被覆盖。
"""

from __future__ import annotations

import functools
import inspect
import logging
from contextvars import ContextVar, Token
from typing import Any, Awaitable, Callable, cast

logger = logging.getLogger(__name__)

_installed = False
_env_patched = False

# 当前会话的 ID 在工具调用时暂存于此，供命令执行层查找工作空间时使用（三级查找的第一级）。
# openjiuwen 自己的 shell session contextvar 在 DeepAgent 派发链上会丢失，而工具调用与
# execute_cmd 处于同一条 await 链，这个 ContextVar 必然传播。
_SESSION_ID_HINT: ContextVar[str | None] = ContextVar("jw_shell_sid_hint", default=None)


def _session_id_hint_token(session: Any) -> Token | None:
    """从工具调用传入的 session 对象里取出会话 ID 并暂存；取不到时返回 None。"""
    sid = ""
    for attr in ("get_session_id", "session_id", "id"):
        try:
            value = getattr(session, attr)
            sid = str(value() if callable(value) else value or "").strip()
        except Exception:  # noqa: BLE001 —— session 形态多样，取不到就换下一个属性
            sid = ""
        if sid:
            break
    if not sid:
        return None
    return _SESSION_ID_HINT.set(sid)


def _reset_session_id_hint(token: Token | None) -> None:
    if token is not None:
        _SESSION_ID_HINT.reset(token)


def _wrap_invoke_with_session_hint(
    original: Callable[..., Awaitable[Any]],
) -> Callable[..., Awaitable[Any]]:
    @functools.wraps(original)
    async def invoke(self: Any, inputs: dict[str, Any], **kwargs: Any) -> Any:
        token = _session_id_hint_token(kwargs.get("session"))
        try:
            return await original(self, inputs, **kwargs)
        finally:
            _reset_session_id_hint(token)

    invoke.dataswarm_shell_session_hint = True  # type: ignore[attr-defined]
    return invoke


def _wrap_stream_with_session_hint(original: Callable[..., Any]) -> Callable[..., Any]:
    @functools.wraps(original)
    async def stream(self: Any, inputs: dict[str, Any], **kwargs: Any):
        token = _session_id_hint_token(kwargs.get("session"))
        try:
            async for item in original(self, inputs, **kwargs):
                yield item
        finally:
            _reset_session_id_hint(token)

    stream.dataswarm_shell_session_hint = True  # type: ignore[attr-defined]
    return stream


def _patch_tool_class_with_session_hint(tool_cls: type) -> None:
    dynamic_tool_cls = cast(Any, tool_cls)
    if not getattr(dynamic_tool_cls.invoke, "dataswarm_shell_session_hint", False):
        dynamic_tool_cls.invoke = _wrap_invoke_with_session_hint(dynamic_tool_cls.invoke)
    if not getattr(dynamic_tool_cls.stream, "dataswarm_shell_session_hint", False):
        dynamic_tool_cls.stream = _wrap_stream_with_session_hint(dynamic_tool_cls.stream)


def _workspace_env_for_current_session() -> dict[str, str]:
    """查出当前会话所属的数据工作空间，返回要注入子进程的环境变量；查不到时返回空字典。"""
    env: dict[str, str] = {}
    try:
        sid = ""
        # 一级：工具调用时暂存的 session_id（同一 await 链，必然传播）
        sid = (_SESSION_ID_HINT.get() or "").strip()
        # 二级：openjiuwen 的 current-session contextvar（BashTool 写 history 就靠它，
        # 在 tool 执行 context 中被验证存活）
        if not sid:
            try:
                from openjiuwen.core.session import get_current_session

                _sess = get_current_session()
                if _sess is not None:
                    sid = str(_sess.get_session_id() or "").strip()
            except Exception:  # noqa: BLE001 —— session 形态不可用时静默降级
                sid = ""
        # 三级：openjiuwen shell registry 的 contextvar + logging trace fallback
        if not sid:
            from openjiuwen.core.sys_operation.shell_process_registry import (
                resolve_shell_session_id,
            )

            sid = resolve_shell_session_id() or ""
        if not sid:
            logger.info(
                "[ShellEnv] no shell session id resolved (hint/current-session/"
                "shell-registry all unset) — workspace env NOT injected"
            )
            return env
        from jiuwenswarm.server.runtime.session.session_metadata import get_session_metadata

        # cache_bust=True：workspace_id 由 gateway/app_web 进程写盘，AgentServer 的
        # 进程内 _METADATA_CACHE（无 TTL）可能缓存了写入前的旧版本，必须强制读盘。
        metadata = get_session_metadata(sid, cache_bust=True) or {}
        # swarm/DeepAgent 成员会话的标识是 "{host_session_id}:{agent_id}"（openjiuwen
        # agent_teams 的会话编号）：元数据与版本绑定都在宿主会话上。成员的 shell 命令
        # 归到宿主会话的空间与版本绑定注入（subagent 继承主 agent 的 Release，F_44）。
        # 产品会话编号不含冒号，这个回退不会误伤真正的会话。
        lookup_sid = sid
        if not metadata and ":" in sid:
            host_sid = sid.split(":", 1)[0]
            metadata = get_session_metadata(host_sid, cache_bust=True) or {}
            if metadata:
                lookup_sid = host_sid
        workspace_id = str(metadata.get("workspace_id") or "").strip()
        if workspace_id:
            env["JIUWENSWARM_WORKSPACE_ID"] = workspace_id
            env.setdefault("JIUWENSWARM_SESSION_ID", sid)
            release_id = _release_id_for_session(lookup_sid, workspace_id)
            if release_id:
                env.setdefault("DATASWARM_RELEASE_ID", release_id)
        logger.info(
            "[ShellEnv] sid=%s workspace_id=%r injected_keys=%s",
            sid, workspace_id, sorted(env),
        )
    except Exception:
        logger.warning("[ShellEnv] workspace env resolution failed", exc_info=True)
    return env


def _release_id_for_session(session_id: str, workspace_id: str) -> str:
    """Ask the knowledge service for the Release pinned by one product session.

    Unavailable engine / unbound session / closed session all resolve to an empty
    string so shell commands keep working; only a bound, active pin is injected.
    """
    try:
        from dataswarm.knowledge.client.analysis_client import AnalysisClient

        return AnalysisClient().session_release(session_id, workspace_id)
    except Exception:  # shell 环境注入失败不影响命令执行
        logger.debug("[ShellEnv] session release resolution failed", exc_info=True)
        return ""


def _patch_shell_operation_env() -> None:
    """给 openjiuwen ``ShellOperation`` 的三个执行方法包上环境变量注入；重复调用不会重复包装。"""
    global _env_patched
    if _env_patched:
        return
    try:
        from openjiuwen.core.sys_operation.local.shell_operation import ShellOperation
    except ImportError:
        return

    # 统一注入 UTF-8 模式 env；已显式设置的不覆盖
    utf8_defaults = {"PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}

    def _pin_utf8(self, kwargs: dict, *, with_options: bool) -> dict:
        """注入 UTF-8 env，并把解码端一并固定为 UTF-8。

        ``with_options``：只有目标方法接受 ``options`` 时才能设置解码端。``execute_cmd_background``
        的签名里没有 ``options``（它立即返回 PID，不经 handler 解码），传了会 TypeError。
        """
        merged = dict(kwargs.get("environment") or {})
        for key, value in {**_workspace_env_for_current_session(), **utf8_defaults}.items():
            merged.setdefault(key, value)
        kwargs["environment"] = merged
        if with_options:
            options = dict(kwargs.get("options") or {})
            options.setdefault("encoding", "utf-8")
            kwargs["options"] = options
        return kwargs

    def _accepts_options(fn) -> bool:
        try:
            return "options" in inspect.signature(fn).parameters
        except (TypeError, ValueError):
            return False

    def _make_env_wrapper(original, *, with_options: bool):
        @functools.wraps(original)
        async def _merge_env(self, command, **kwargs):
            return await original(
                self, command, **_pin_utf8(self, kwargs, with_options=with_options))

        return _merge_env

    def _make_env_stream_wrapper(original):
        # execute_cmd_stream 是 async generator：wrapper 必须返回 generator 而非
        # await 结果；env 合并在 generator 创建时同步完成。
        @functools.wraps(original)
        def _merge_env_stream(self, command, **kwargs):
            return original(self, command, **_pin_utf8(self, kwargs, with_options=True))

        return _merge_env_stream

    for attr in ("execute_cmd", "execute_cmd_background"):
        fn = getattr(ShellOperation, attr, None)
        if fn is None or getattr(fn, "jiuwenswarm_env_wrapped", False):
            continue
        wrapped = _make_env_wrapper(fn, with_options=_accepts_options(fn))
        wrapped.jiuwenswarm_env_wrapped = True
        setattr(ShellOperation, attr, wrapped)

    stream_fn = getattr(ShellOperation, "execute_cmd_stream", None)
    if stream_fn is not None and not getattr(stream_fn, "jiuwenswarm_env_wrapped", False):
        wrapped_stream = _make_env_stream_wrapper(stream_fn)
        wrapped_stream.jiuwenswarm_env_wrapped = True
        setattr(ShellOperation, "execute_cmd_stream", wrapped_stream)
    _env_patched = True


def install_shell_env_patch() -> None:
    """安装命令执行层的环境变量补丁；重复调用不会重复包装。

    先确保基座的安全钩子已经安装，再在它的外层包上会话 ID 的暂存，最后给命令执行层包上
    环境变量注入。AgentServer 启动时经 :func:`dataswarm.upstream_patches.install_runtime_patches`
    调用一次，之后每次执行 shell 命令都会生效。
    """
    global _installed
    if _installed:
        return
    from jiuwenswarm.agents.harness.common.tools.bash_tool_safety import (
        install_shell_tool_safety_hooks,
    )

    install_shell_tool_safety_hooks()

    from openjiuwen.harness.tools.shell.bash._tool import BashTool

    _patch_tool_class_with_session_hint(BashTool)
    try:
        from openjiuwen.harness.tools.shell.powershell._tool import PowerShellTool

        _patch_tool_class_with_session_hint(PowerShellTool)
    except ImportError:
        pass

    _patch_shell_operation_env()
    _installed = True


def reset_installed_flag() -> None:
    """清除已安装标记，让补丁可以重新安装（测试用）。"""
    global _installed, _env_patched
    _installed = False
    _env_patched = False


__all__ = ["install_shell_env_patch", "reset_installed_flag"]
