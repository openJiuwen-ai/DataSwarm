# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""/v1 的产品会话接口：创建/补绑、读取绑定状态、关闭（幂等墓碑）。

Session 是产品对话在知识引擎侧的固定绑定（`session_id → workspace_id + release_id`）。
创建时可以带 Release 立即固定，也可以不带——没有发布过任何 Release 的工作空间照样
可以对话，只是知识消费请求会被拒绝。绑定一旦成立不可改；关闭留下墓碑，迟到的
同 ID 请求不能复活或重绑。设计见《02-EDKE接口与执行上下文》§3.2。
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from ....engine.sessions import service
from ..errors import (
    RELEASE_BINDING_MISMATCH,
    RELEASE_BINDING_UNAVAILABLE,
    RELEASE_NOT_FOUND,
    SESSION_CLOSED,
    SESSION_NOT_FOUND,
    ApiError,
)
from ..request import V1Request
from ..router import route
from ..schema import Obj, Str

TAG = "sessions"
CAP_READ = "session:read"
CAP_MANAGE = "session:manage"

_SESSION = Obj({
    "workspace_id": Str(),
    "session_id": Str(description="上游（宿主/BFF）生成的稳定产品会话编号"),
    "release_id": Str(nullable=True, description="固定的语义版本；null 表示尚未绑定（纯对话会话）"),
    "status": Str(enum=("open", "closed"), description="closed 是终态墓碑：不复活、不重绑"),
    "closed_at": Str(nullable=True),
    "client_metadata": Obj({}, additional=True, description="调用方展示性元数据；不参与授权"),
    "created_at": Str(),
    "updated_at": Str(),
}, additional=False)


def _call(action: Callable[[], Any]) -> Any:
    try:
        return action()
    except service.SessionClosedError as exc:
        raise ApiError(SESSION_CLOSED.code, "会话已经关闭，不能复活或重绑") from exc
    except service.BindingMismatchError as exc:
        raise ApiError(RELEASE_BINDING_MISMATCH.code, str(exc), {"field": "release_id"}) from exc
    except service.ReleaseUnavailableError as exc:
        if "无法绑定" in exc.reason:
            raise ApiError(RELEASE_BINDING_UNAVAILABLE.code, f"Release {exc.release_id} 当前无法绑定") from exc
        raise ApiError(RELEASE_NOT_FOUND.code, f"Release {exc.release_id!r} 不存在或未安装到这个工作空间") from exc
    except KeyError as exc:
        raise ApiError(SESSION_NOT_FOUND.code) from exc


@route(
    "POST", "/v1/workspaces/{workspace_id}/sessions", operation_id="createSession",
    summary="创建产品会话；可同时固定 Release，或留给未绑定会话一次性补绑",
    tags=(TAG,), scope="workspace", capability=CAP_MANAGE, side_effects=True, success_status=201,
    also_returns=(200,),
    body=Obj({
        "session_id": Str(required=True, min_length=1, max_length=100,
                          description="上游生成的稳定会话编号；同 ID 同绑定幂等，换绑定是冲突"),
        "release_id": Str(default="", max_length=100,
                          description="要固定的 Release；空表示创建未绑定会话。个人版上游可先读 "
                                      "working-copy 的 active_release_id 再传入，EDKE 不做缺省回退"),
        "client_metadata": Obj({}, additional=True,
                               description="展示性元数据（如 channel）；必须是纯 JSON 且不用于授权"),
    }, additional=False),
    response=_SESSION,
    errors=("RELEASE_NOT_FOUND", "RELEASE_BINDING_UNAVAILABLE", "RELEASE_BINDING_MISMATCH", "SESSION_CLOSED"),
    description=(
        "同 ID 已存在且绑定一致时幂等返回原会话（200）；未绑定会话带 release_id 时完成一次性补绑。"
        "已关闭的同 ID 会话返回 409 SESSION_CLOSED——墓碑不复活。"
    ),
)
def create_session(req: V1Request) -> dict:
    body = dict(req.body)
    release_id = str(body.pop("release_id", "") or "").strip() or None
    metadata = body.pop("client_metadata", None) or {}

    def run() -> dict:
        view, created = service.bind_session(
            str(body["session_id"]), release_id=release_id, client_metadata=metadata,
        )
        if not created:
            req.response_status = 200
        return view

    return _call(run)


@route(
    "GET", "/v1/workspaces/{workspace_id}/sessions/{session_id}", operation_id="getSession",
    summary="读取会话的权威绑定状态", tags=(TAG,), scope="workspace", capability=CAP_READ,
    response=_SESSION, errors=("SESSION_NOT_FOUND",),
)
def get_session(req: V1Request) -> dict:
    view = _call(lambda: service.get_session(req.path_params["session_id"]))
    if view is None:
        raise ApiError(SESSION_NOT_FOUND.code, "会话不存在或不属于这个工作空间")
    return view


@route(
    "POST", "/v1/workspaces/{workspace_id}/sessions/{session_id}:close", operation_id="closeSession",
    summary="关闭会话（幂等，保留墓碑）", tags=(TAG,), scope="workspace", capability=CAP_MANAGE,
    side_effects=True, body=Obj({}, additional=False), response=_SESSION,
    errors=("SESSION_NOT_FOUND",),
    description="关闭后的会话不能复活或重绑；知识消费请求命中墓碑按 SESSION_CLOSED 拒绝。",
)
def close_session(req: V1Request) -> dict:
    view = _call(lambda: service.close_session(req.path_params["session_id"]))
    if view is None:
        raise ApiError(SESSION_NOT_FOUND.code, "会话不存在或不属于这个工作空间")
    return view
