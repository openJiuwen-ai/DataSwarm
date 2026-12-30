# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""知识消费请求的 Release 解析与 Session pin 核验（设计《02》§3、§4）。

声明了 ``release="required"`` 的接口在进入处理函数之前经过这里：

1. 取请求显式携带的 ``release_id``（GET/HEAD 在查询参数，带请求体的在请求体）；缺失即拒绝，
   不回退到 active Release。
2. Release 必须属于路径工作空间且 Binding 为 ``ready``。
3. 请求带 ``session_id`` 时核验持久绑定：会话必须存在、未关闭、pin 与请求一致；
   未固定过 Release 的会话不能消费知识。

任何一步失败都发生在触碰数据源/对象存储之前（fail-closed）。通过后 ``request.release_id``
是这次请求的权威版本，处理函数只读它，不再自行解析。

``release="optional"`` 的接口（F_44）是可活读的消费：``release_id`` 在场时走与 required
相同的校验；缺失时保持空，处理函数按 Working Copy 实时读（个人实例）。企业实例
（``DATASWARM_REQUIRE_RELEASE``）缺失即拒绝——不允许无版本的活读消费。
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from .errors import (
    RELEASE_BINDING_MISMATCH,
    RELEASE_NOT_FOUND,
    RELEASE_REQUIRED,
    RELEASE_REQUIRED_STRICT,
    SESSION_CLOSED,
    SESSION_NOT_FOUND,
    SESSION_RELEASE_UNBOUND,
    ApiError,
)

if TYPE_CHECKING:  # 引用类型用，运行时避免循环
    from .request import V1Request


def _declared_value(request: V1Request, name: str) -> str:
    value = str(request.params.get(name) or "")
    if not value and isinstance(request.body, dict):
        value = str(request.body.get(name) or "")
    return value.strip()


def _resolve_and_verify(request: V1Request, release_id: str) -> None:
    """Validate a present release id (workspace ownership, active status, session binding)."""
    from ...engine.release import binding_store, install_store

    installed = install_store.get(request.workspace_id, release_id)
    if installed is None:
        raise ApiError(RELEASE_NOT_FOUND.code, f"Release {release_id!r} 不存在或未安装到这个工作空间")
    binding = binding_store.get(request.workspace_id, release_id)
    if binding is None or str(binding.get("status") or "") != binding_store.READY:
        reason = str((binding or {}).get("reason_code") or "")
        from .errors import RELEASE_BINDING_UNAVAILABLE

        raise ApiError(RELEASE_BINDING_UNAVAILABLE.code,
                       f"Release {release_id!r} 当前无法绑定目标 Workspace" + (f"：{reason}" if reason else ""),
                       {"reason_code": reason})
    session_id = _declared_value(request, "session_id")
    if session_id:
        from ...engine.sessions import service as session_service

        try:
            session_service.verify_pin(request.workspace_id, session_id, release_id)
        except session_service.SessionNotFound as exc:
            raise ApiError(SESSION_NOT_FOUND.code, f"会话 {session_id!r} 不存在") from exc
        except session_service.SessionClosedError as exc:
            raise ApiError(SESSION_CLOSED.code, "会话已经关闭") from exc
        except session_service.SessionUnboundError as exc:
            raise ApiError(
                SESSION_RELEASE_UNBOUND.code, "会话未固定语义版本，不能消费知识；请先绑定或新建会话",
                {"field": "release_id"},
            ) from exc
        except session_service.BindingMismatchError as exc:
            raise ApiError(RELEASE_BINDING_MISMATCH.code, "请求的语义版本与会话固定版本不一致",
                           {"field": "release_id"}) from exc
    request.release_id = release_id


def enter(request: V1Request) -> None:
    """Resolve and verify the release pin of one knowledge-consumption request (``required``).

    Raises:
        ApiError: ``RELEASE_REQUIRED`` when the request carries no release id; the same
            family as :func:`enter_optional` for a present id.
    """
    release_id = _declared_value(request, "release_id")
    if not release_id:
        raise ApiError(RELEASE_REQUIRED.code, "知识消费请求必须显式携带 release_id", {"field": "release_id"})
    _resolve_and_verify(request, release_id)


def enter_optional(request: V1Request) -> None:
    """Resolve the release pin of one live-capable knowledge request (``optional``).

    A present release id gets the same validation as ``required``. An absent one is
    the live path: the handler consumes the Working Copy without a pinned release
    (unbound sessions, manual commands). Instances running with
    ``DATASWARM_REQUIRE_RELEASE`` refuse the absent case instead — every request
    must carry a release id there.

    Raises:
        ApiError: ``RELEASE_REQUIRED_STRICT`` when the id is absent and this instance
            requires one; the same family as :func:`enter` otherwise.
    """
    release_id = _declared_value(request, "release_id")
    if not release_id:
        from ...engine.release import context as release_context

        if release_context.require_release():
            raise ApiError(
                RELEASE_REQUIRED_STRICT.code,
                "本实例已开启 DATASWARM_REQUIRE_RELEASE：无版本的活读消费被禁止，请求必须携带 release_id",
                {"field": "release_id"},
            )
        return
    _resolve_and_verify(request, release_id)
