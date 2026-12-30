# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""分析链的 Release 固定版本上下文（G5 第三批）。

分析实例在账本里固定 ``release_id`` 后，其召回、规划、校验与执行各步都经本模块把
固定版本放进当前执行上下文；各元数据读取入口（metrics store / glossary db /
knowledge store / semantic workbench 与关联）检测到固定版本时从 Release 内容取数，
而不是实时 Working Copy。上下文沿用 ``workspace_context`` 的 ContextVar 模式，在
每个动作边界进入、退出时复位，不跨请求或异步任务共享；未固定版本（个人版尚未
发布过 Release）时所有读取保持原有活表路径。

Release 无法绑定或不存在时，进入固定上下文即失败，不静默回退到 active
或 Working Copy。
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

Pin = tuple[str, str]


def require_release() -> bool:
    """Whether this engine instance forbids release-less live semantic consumption.

    Enterprise deployments set ``DATASWARM_REQUIRE_RELEASE=1`` so every knowledge
    consumption carries an explicit release id (interfaces reject live reads,
    clearing the active pointer is refused, unpinned analyses fail to start).
    Personal instances leave it unset: an empty binding consumes the Working Copy
    live. The check lives in the engine itself because every request arrives as
    the local principal (``*``) — no caller identity distinguishes the editions.
    """
    return os.getenv("DATASWARM_REQUIRE_RELEASE", "").strip().lower() in {"1", "true", "yes", "on"}

_PINNED: ContextVar[Pin | None] = ContextVar("dataswarm_release_pin", default=None)


class ReleasePinUnavailable(ValueError):
    """分析固定版本不存在或无法绑定，不能继续消费。"""

    def __init__(self, release_id: str, reason: str) -> None:
        super().__init__(f"固定的语义版本 {release_id} {reason}")
        self.release_id = release_id
        self.reason = reason


def current() -> Pin | None:
    """Return the active ``(workspace_id, release_id)`` pin, or ``None`` when unpinned."""
    return _PINNED.get()


def current_id() -> str:
    """Return the pinned release id (empty when unpinned)."""
    pin = _PINNED.get()
    return pin[1] if pin is not None else ""


def is_pinned() -> bool:
    """Whether metadata reads in this context are pinned to a Release."""
    return _PINNED.get() is not None


def validate(workspace_id: str, release_id: str) -> Pin:
    """Check that ``release_id`` belongs to the workspace and has a ready binding.

    Raises:
        ReleasePinUnavailable: The installation is absent or its binding is unavailable.
    """
    from ..common import workspace_context
    from . import binding_store, install_store

    workspace = str(workspace_id or "").strip()
    if not workspace:
        workspace = workspace_context.current_workspace().workspace_id or "default"
    installed = install_store.get(workspace, release_id)
    if installed is None:
        raise ReleasePinUnavailable(release_id, "不存在或未安装到这个工作空间")
    binding = binding_store.get(workspace, release_id)
    if binding is None or (binding.get("status") or "") != binding_store.READY:
        raise ReleasePinUnavailable(release_id, "当前无法绑定目标 Workspace")
    return workspace, release_id


@contextmanager
def pinned(release_id: str, *, workspace_id: str = "") -> Iterator[Pin | None]:
    """Enter the pinned context for one action; an empty id keeps the live path."""
    rid = str(release_id or "").strip()
    pin = validate(workspace_id, rid) if rid else None
    token = _PINNED.set(pin)
    try:
        yield pin
    finally:
        _PINNED.reset(token)
