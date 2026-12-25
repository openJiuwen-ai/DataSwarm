# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""/v1 的工作空间接口：列出、读取当前生效的空间、新建、修改、删除和连通性探测。

工作空间是数据源、指标、术语和知识的归属单位。这些接口不属于任何一个工作空间
（新建之前还没有工作空间），所以地址里没有 ``{workspace_id}``；探测和选中针对一个已存在
的工作空间，地址里带它的编号。
"""

from __future__ import annotations

from threading import Thread

from ....engine.common import workspace_context
from ....engine.datasource.context import describe_context
from ....engine.workspace import service
from ..errors import RESOURCE_ID_CONFLICT, VALIDATION_FAILED, WORKSPACE_NOT_FOUND, ApiError, define
from ..mapping import check, translated
from ..paging import paginate
from ..request import V1Request
from ..router import route
from ..schema import Arr, Bool, Int, Obj, Str

TAG = "workspaces"
CAP_READ = "workspace:read"
CAP_ADMIN = "workspace:admin"

DEFAULT_WORKSPACE_PROTECTED = define("DEFAULT_WORKSPACE_PROTECTED", 409, "默认工作空间不能删除")
YAML_WORKSPACE_READ_ONLY = define(
    "YAML_WORKSPACE_READ_ONLY", 409, "配置文件里声明的工作空间是只读的，要修改请改配置文件"
)
LAST_WORKSPACE = define("LAST_WORKSPACE", 409, "至少要保留一个工作空间")

_WORKSPACE = Obj({
    "workspace_id": Str(description="工作空间编号"),
    "name": Str(),
    "origin": Str(description="yaml 表示配置文件声明（只读），ui 表示界面上创建"),
    "sources": Arr(Obj({
        "source_id": Str(), "name": Str(), "type": Str(description="数据源类型"),
    }, additional=False)),
    "metadata": Obj({"type": Str(), "database": Str()}, additional=True, nullable=True),
    "description": Str(),
}, additional=False)

_SELECT_RESULT = Obj({
    "workspace_id": Str(),
    "notify_forwarded": Bool(description="是否已经向宿主会话转发「工作空间已切换」的通知"),
}, additional=False)

#: 工作空间的「数据源目录」视图：工作空间本身加上它登记的数据源和元数据库（不含连接配置）
_CONTEXT = Obj({
    "workspace_id": Str(),
    "metadata": Obj({"type": Str(), "database": Str(), "dialect": Str()}, additional=False),
    "sources": Arr(Obj({
        "source_id": Str(), "type": Str(), "dialect": Str(), "database": Str(),
    }, additional=False), description="数据源目录；include_sources 为 false 时没有这个字段"),
    "source_count": Int(description="数据源数量；include_sources 为 false 时没有这个字段"),
    "summary": Str(description="给命令行看的一行摘要"),
})
_CONTEXT_QUERY = {"include_sources": Bool(default=True, description="是否附带这个工作空间的数据源目录")}
_CONTEXT_LEGACY = ("GET /api/dataagent/datasource/current", "GET /api/dataagent/datasource/meta")


def _notify(session_id: str, workspace_id: str, action: str, name: str = "") -> bool:
    """Tell the host chat session named by ``session_id`` that its workspace changed.

    The notification is delivered in the background and never changes the response.
    """
    session_id = session_id.strip()
    if not session_id:
        return False
    from ...gateway_notify import notify_workspace_change

    Thread(
        target=notify_workspace_change,
        args=(session_id, workspace_id),
        kwargs={"action": action, "name": name},
        name="workspace-change-notify",
        daemon=True,
    ).start()
    return True


def _workspace_view(payload: dict) -> dict:
    return {"workspace": payload["workspace"]}


@route(
    "GET", "/v1/workspaces", operation_id="listWorkspaces", summary="列出调用方可见的工作空间",
    tags=(TAG,), capability=CAP_READ, listed=True, page_size=(500, 500), response=Obj({"items": Arr(_WORKSPACE)}),
    legacy=("GET /api/dataagent/workspaces",),
)
def list_workspaces(req: V1Request) -> dict:
    with translated():
        return paginate(service.list_workspaces()["workspaces"], req.pager)


@route(
    "GET", "/v1/workspaces:current", operation_id="getCurrentWorkspace",
    summary="读取调用方当前生效的工作空间和数据源目录（不含连接信息）",
    tags=(TAG,), capability=CAP_READ,
    query=_CONTEXT_QUERY, response=_CONTEXT,
    errors=("WORKSPACE_CONTEXT_REQUIRED",),
    description=(
        "个人版本机调用没有选定工作空间时，只有一个工作空间就返回它；有多个则返回 "
        "`WORKSPACE_CONTEXT_REQUIRED`，并在 `details.workspaces` 里列出可选的编号。"
        "要读取指定工作空间的同一份内容，用 `GET /v1/workspaces/{workspace_id}:context`。"
    ),
    legacy=_CONTEXT_LEGACY,
)
def current_workspace(req: V1Request) -> dict:
    with translated():
        return describe_context(None, include_sources=bool(req.params["include_sources"]))


@route(
    "GET", "/v1/workspaces/{workspace_id}:context", operation_id="getWorkspaceContext",
    summary="读取指定工作空间的数据源目录：它登记的数据源和元数据库，不含连接配置",
    tags=(TAG,), scope="workspace", capability=CAP_READ, query=_CONTEXT_QUERY, response=_CONTEXT,
    errors=("WORKSPACE_NOT_FOUND",), legacy=_CONTEXT_LEGACY,
)
def workspace_context_view(req: V1Request) -> dict:
    with translated():
        return describe_context(req.workspace_id, include_sources=bool(req.params["include_sources"]))


@route(
    "POST", "/v1/workspaces", operation_id="createWorkspace", summary="创建工作空间",
    tags=(TAG,), capability=CAP_ADMIN, side_effects=True, success_status=201,
    body=Obj({
        "name": Str(required=True, min_length=1, max_length=120),
        "description": Str(default="", max_length=500),
        "workspace_id": Str(default="", max_length=64, pattern=r"^[A-Za-z0-9_-]*$",
                            description="调用方指定的编号；不传或为空时由服务端生成"),
        "session_id": Str(default="", max_length=256,
                          description="要通知「工作空间已切换」的宿主会话；只用于投递通知，不参与授权"),
    }, additional=False),
    response=Obj({"workspace": _WORKSPACE, "notify_forwarded": Bool()}, additional=False),
    errors=("RESOURCE_ID_CONFLICT", "WORKSPACE_CONTEXT_REQUIRED"),
    legacy=("POST /api/dataagent/workspaces",),
)
def create_workspace(req: V1Request) -> dict:
    body = dict(req.body)
    session_id = str(body.pop("session_id") or "")
    with translated():
        try:
            created = service.create_workspace(body)
        except ValueError as exc:
            if "already exists" in str(exc):
                raise ApiError(RESOURCE_ID_CONFLICT.code, str(exc)) from exc
            raise ApiError(VALIDATION_FAILED.code, str(exc)) from exc
    workspace = created["workspace"]
    return {
        "workspace": workspace,
        "notify_forwarded": _notify(session_id, workspace["workspace_id"], "create", workspace.get("name") or ""),
    }


@route(
    "PATCH", "/v1/workspaces/{workspace_id}", operation_id="updateWorkspace",
    summary="修改工作空间的名称或描述", tags=(TAG,), scope="workspace", capability=CAP_ADMIN,
    body=Obj({
        "name": Str(min_length=1, max_length=120),
        "description": Str(max_length=500),
    }, additional=False),
    response=_WORKSPACE,
    errors=("YAML_WORKSPACE_READ_ONLY", "DEFAULT_WORKSPACE_PROTECTED", "WORKSPACE_NOT_FOUND"),
    legacy=("POST /api/dataagent/workspaces/{workspace_id}/update",),
)
def update_workspace(req: V1Request) -> dict:
    with translated():
        try:
            updated = service.update_workspace(req.path_params["workspace_id"], dict(req.body))
        except ValueError as exc:
            raise _update_error(exc) from exc
    return updated["workspace"]


def _update_error(exc: ValueError) -> ApiError:
    text = str(exc)
    if "not found" in text:
        return ApiError(WORKSPACE_NOT_FOUND.code, text)
    if "YAML" in text:
        return ApiError(YAML_WORKSPACE_READ_ONLY.code, text)
    if "cannot be renamed" in text:
        return ApiError(DEFAULT_WORKSPACE_PROTECTED.code, text)
    return ApiError(VALIDATION_FAILED.code, text)


@route(
    "DELETE", "/v1/workspaces/{workspace_id}", operation_id="deleteWorkspace", summary="删除工作空间",
    tags=(TAG,), scope="workspace", capability=CAP_ADMIN,
    response=Obj({
        "workspace_id": Str(),
        "unbound_workspaces": Arr(Str(), description="因为这次删除而失去业务库绑定的工作空间"),
        "warning": Str(description="清理未完成时的说明；没有则为空字符串"),
    }, additional=False),
    errors=(
        "DEFAULT_WORKSPACE_PROTECTED", "YAML_WORKSPACE_READ_ONLY", "WORKSPACE_NOT_FOUND", "LAST_WORKSPACE",
    ),
    description=(
        "当前实现是物理删除：先处理它登记的数据源，再删除登记信息和它的元数据库文件。"
        "默认工作空间、配置文件声明的工作空间和最后一个工作空间不能删除。"
    ),
    legacy=("POST /api/dataagent/workspaces/{workspace_id}/delete",),
)
def delete_workspace(req: V1Request) -> dict:
    workspace_id = req.path_params["workspace_id"]
    with translated():
        result = check(service.delete_workspace(workspace_id))
    return {"workspace_id": workspace_id, **{key: item for key, item in result.items() if key != "workspace_id"}}


@route(
    "GET", "/v1/workspaces/{workspace_id}:probe", operation_id="probeWorkspace",
    summary="探测工作空间的业务库和元数据库能否连通", tags=(TAG,), scope="workspace", capability=CAP_READ,
    response=Obj({
        "workspace_id": Str(),
        "business": Obj({"ok": Bool(), "error": Str(), "error_code": Str()}, additional=True),
        "metadata": Obj({"ok": Bool(), "error": Str(), "error_code": Str()}, additional=True),
    }, additional=False),
    legacy=("POST /api/dataagent/workspaces/{workspace_id}/probe",),
)
def probe_workspace(req: V1Request) -> dict:
    return service.probe(req.path_params["workspace_id"])


@route(
    "POST", "/v1/workspaces/{workspace_id}:select", operation_id="selectWorkspace",
    summary="把宿主会话的当前工作空间切换为这个工作空间", tags=(TAG,), scope="workspace", capability=CAP_READ,
    body=Obj({"session_id": Str(default="", max_length=256)}, additional=False),
    response=_SELECT_RESULT,
    legacy=("POST /api/dataagent/workspaces/{workspace_id}/select",),
)
def select_workspace(req: V1Request) -> dict:
    workspace_id = req.workspace_id
    with translated():
        name = workspace_context.resolve(workspace_id).name
    return {
        "workspace_id": workspace_id,
        "notify_forwarded": _notify(str(req.body.get("session_id") or ""), workspace_id, "select", name),
    }
