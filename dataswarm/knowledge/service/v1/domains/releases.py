# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""/v1 的 Release 接口：Working Copy 摘要与校验、发布、导入、列表与绑定摘要。

Release 是独立的不可变语义制品，也是知识消费的版本锚点。发布且绑定
就绪或用户手动切换（``releases/{release_id}:activate``）才改变工作空间 active 指针；
导入只创建 Release，不切 active（企业控制面或个人用户自行决定消费哪个版本）。
设计见《01-语义模型与Release》《02-EDKE接口与执行上下文》§2.2。
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from ....engine.release import archive, objects, service
from ....engine.semantic import release_graph
from ....engine.tasks import service as task_service
from ..errors import (
    OBJECT_STORAGE_UNAVAILABLE,
    RELEASE_BINDING_UNAVAILABLE,
    RELEASE_NOT_FOUND,
    RELEASE_REQUIRED_STRICT,
    VALIDATION_FAILED,
    ApiError,
)
from ..request import V1Request
from ..router import route
from ..schema import Arr, Bool, Int, Obj, Str
from .tasks import TASK_VIEW, UPLOAD_TARGET

TAG = "releases"
CAP_READ = "release:read"
CAP_PUBLISH = "release:publish"
CAP_IMPORT = "release:import"
CAP_EXPORT = "release:export"

_IMPORT_REQUEST = Obj({
    "size_bytes": Int(required=True, ge=1, le=archive.MAX_PACKAGE_BYTES,
                      description="声明的 ZIP 包大小（字节）；finalize 时校验一致性"),
    "content_digest": Str(default="", max_length=64, pattern=r"^[0-9a-f]*$",
                          description="可选：声明的内容逻辑摘要；提供时必须与包内容重算一致"),
}, additional=False)

_IMPORT_CREATED = Obj({
    "workspace_id": Str(),
    "task": TASK_VIEW,
    "upload": UPLOAD_TARGET,
}, additional=False)

_RELEASE = Obj({
    "release_id": Str(),
    "workspace_id": Str(),
    "content_digest": Str(description="内容的 SHA-256 逻辑摘要；相同内容在本工作空间幂等"),
    "status": Str(enum=("ready", "unbound"), description="当前 Workspace 的 Binding 状态"),
    "binding_status": Str(nullable=True),
    "binding_reason_code": Str(nullable=True),
    "binding_reason_detail": Str(nullable=True),
    "is_active": Bool(description="是否是本工作空间当前的生效版本（由发布或手动切换 activate 设置）；无法绑定时仍保留选择"),
    "asset_counts": Obj({}, additional=True, description="各内容分节的行数，另加 physical_sources 数据源引用数"),
    "content_bytes": Int(),
    "created_by": Str(),
    "created_at": Str(),
}, additional=False)

_WORKING_COPY = Obj({
    "workspace_id": Str(),
    "asset_counts": Obj({}, additional=True),
    "last_modified": Str(description="正式资产最后修改时间；空表示还没有资产"),
    "active_release_id": Str(nullable=True,
                             description="当前的生效版本；没有生效版本时为 null（还没有发布过或已清空；无法绑定时仍返回所选版本）"),
}, additional=False)

_VALIDATE_RESULT = Obj({
    "workspace_id": Str(),
    "ok": Bool(),
    "issues": Arr(Str()),
    "asset_counts": Obj({}, additional=True),
}, additional=False)

_VALIDATION = Obj({
    "workspace_id": Str(),
    "release_id": Str(),
    "status": Str(enum=("ready", "unbound")),
    "binding_status": Str(nullable=True),
    "binding_reason_code": Str(nullable=True),
    "binding_reason_detail": Str(nullable=True),
    "asset_counts": Obj({}, additional=True),
    "content_digest": Str(),
}, additional=False)


def _call(action: Callable[[], Any]) -> Any:
    """Run an engine call and translate its failures into stable error codes."""
    try:
        return action()
    except service.ContentValidationError as exc:
        raise ApiError(VALIDATION_FAILED.code, "Release 内容校验失败", {"issues": exc.issues}) from exc
    except service.ReleaseBindingUnavailable as exc:
        raise ApiError(RELEASE_BINDING_UNAVAILABLE.code, str(exc), {"reason_code": exc.reason_code}) from exc
    except service.ReleaseStrictError as exc:
        raise ApiError(RELEASE_REQUIRED_STRICT.code, str(exc)) from exc
    except (objects.ObjectStoreError, OSError):
        raise ApiError(OBJECT_STORAGE_UNAVAILABLE.code) from None


def _not_found(release_id: str) -> ApiError:
    return ApiError(RELEASE_NOT_FOUND.code, f"Release {release_id!r} 不存在或不属于这个工作空间")


@route(
    "GET", "/v1/workspaces/{workspace_id}/working-copy", operation_id="getWorkingCopy",
    summary="读取工作空间 Working Copy 的摘要：各分节资产计数、最后修改时间和 active Release",
    tags=(TAG,), scope="workspace", capability=CAP_READ, response=_WORKING_COPY,
)
def get_working_copy(req: V1Request) -> dict:
    return _call(service.working_copy_summary)


@route(
    "POST", "/v1/workspaces/{workspace_id}/working-copy:validate", operation_id="validateWorkingCopy",
    summary="发布前验证：干跑发布校验，不创建 Release",
    tags=(TAG,), scope="workspace", capability=CAP_PUBLISH, side_effects=False,
    body=Obj({}, additional=False), response=_VALIDATE_RESULT,
    errors=("VALIDATION_FAILED",),
)
def validate_working_copy(req: V1Request) -> dict:
    return _call(service.validate_working_copy)


@route(
    "POST", "/v1/workspaces/{workspace_id}/releases:publish", operation_id="publishRelease",
    summary="把 Working Copy 的正式语义资产发布为不可变 Release，仅绑定就绪时原子切换 active 指针",
    tags=(TAG,), scope="workspace", capability=CAP_PUBLISH, side_effects=True, success_status=201,
    body=Obj({}, additional=False), response=_RELEASE,
    errors=("VALIDATION_FAILED", "OBJECT_STORAGE_UNAVAILABLE",),
    description=(
        "相同内容重复发布幂等返回既有 Release。发布不清空 Working Copy，后续编辑不影响已发布版本。"
        "个人模式的能力；企业普通用户在服务端被拒绝（缺少 release:publish 能力）。"
    ),
)
def publish_release(req: V1Request) -> dict:
    return _call(lambda: service.publish(created_by=req.principal.principal_id))


@route(
    "POST", "/v1/workspaces/{workspace_id}/releases:import", operation_id="importRelease",
    summary="创建 Release ZIP 包的持久化导入任务并返回绑定 Task 的受控上传目标",
    tags=(TAG,), scope="workspace", capability=CAP_IMPORT, side_effects=True, success_status=202,
    body=_IMPORT_REQUEST, response=_IMPORT_CREATED,
    errors=("VALIDATION_FAILED",),
    description=(
        "不再用单个大 JSON 请求承载整包：创建任务后用返回的短期上传目标上传 ZIP，"
        "再调用 POST /v1/tasks/{task_id}:finalize 触发校验。finalize/worker 校验 ZIP 安全边界、"
        "逻辑 digest 和物理契约；合法内容安装并尝试本地绑定，无法绑定也将任务置 "
        "succeeded，不切换 active 指针。失败任务置 failed，修正后须新建任务重试。"
    ),
)
def import_release(req: V1Request) -> dict:
    body = req.body
    return task_service.create_import_task(
        principal_id=req.principal.principal_id,
        declared_bytes=int(body["size_bytes"]),
        declared_digest=str(body.get("content_digest") or ""),
        idempotency_key=req.header("idempotency-key"),
    )


@route(
    "POST", "/v1/workspaces/{workspace_id}/releases/{release_id}:export", operation_id="exportRelease",
    summary="把一个 Release 打包为 ZIP 导出任务，成功后产出短期制品",
    tags=(TAG,), scope="workspace", capability=CAP_EXPORT, side_effects=True, success_status=202,
    body=Obj({}, additional=False), response=TASK_VIEW,
    errors=("RELEASE_NOT_FOUND", "OBJECT_STORAGE_UNAVAILABLE"),
    description=(
        "异步导出：worker 认领任务后生成 manifest.json + content.json 的 ZIP 制品，"
        "任务 succeeded 的 result_ref 是 artifact_id；制品默认 24 小时后过期。"
        "导出需要单独的 release:export 能力，不因知识消费权自动获得。"
    ),
)
def export_release(req: V1Request) -> dict:
    release_id = req.path_params["release_id"]
    try:
        return task_service.create_export_task(release_id, principal_id=req.principal.principal_id)
    except task_service.ReleaseMissingError as exc:
        raise _not_found(release_id) from exc


@route(
    "POST", "/v1/workspaces/{workspace_id}/releases/{release_id}:activate", operation_id="activateRelease",
    summary="把一个已有的 Release 设为工作空间的生效版本（active 指针）",
    tags=(TAG,), scope="workspace", capability=CAP_PUBLISH, side_effects=True,
    body=Obj({}, additional=False), response=_RELEASE,
    errors=("RELEASE_NOT_FOUND", "RELEASE_BINDING_UNAVAILABLE"),
    description=(
        "只移动 active 指针：不创建或修改 Release 内容，也不重新校验物理引用"
        "（无法绑定的 Release 不能被切换）。之后新开的会话按新的 active 绑定，"
        "已经绑定版本的会话不受影响。与发布使用同一能力，企业普通用户在服务端被拒绝。"
    ),
)
def activate_release(req: V1Request) -> dict:
    release_id = req.path_params["release_id"]
    view = _call(lambda: service.activate(release_id, set_by=req.principal.principal_id))
    if view is None:
        raise _not_found(release_id)
    return view


@route(
    "POST", "/v1/workspaces/{workspace_id}/releases/{release_id}:bind", operation_id="bindRelease",
    summary="重新解析并绑定 Release 到当前 Workspace 的物理环境", tags=(TAG,), scope="workspace",
    capability=CAP_PUBLISH, side_effects=True, body=Obj({}, additional=False),
    response=Obj({"workspace_id": Str(), "release_id": Str(), "status": Str(enum=("ready", "unbound")),
                  "reason_code": Str(), "reason_detail": Str()}, additional=False),
    errors=("RELEASE_NOT_FOUND", "RELEASE_BINDING_UNAVAILABLE", "OBJECT_STORAGE_UNAVAILABLE"),
)
def bind_release(req: V1Request) -> dict:
    release_id = req.path_params["release_id"]
    result = _call(lambda: service.bind_release(release_id))
    if result is None:
        raise _not_found(release_id)
    return {key: result.get(key, "") for key in
            ("workspace_id", "release_id", "status", "reason_code", "reason_detail")}


@route(
    "POST", "/v1/workspaces/{workspace_id}/releases/active:clear", operation_id="clearActiveRelease",
    summary="清空工作空间的生效版本（active 指针）",
    tags=(TAG,), scope="workspace", capability=CAP_PUBLISH, side_effects=True,
    body=Obj({}, additional=False),
    response=Obj({
        "workspace_id": Str(),
        "active_release_id": Str(nullable=True, description="清空后为 null"),
    }, additional=False),
    errors=("RELEASE_REQUIRED_STRICT",),
    description=(
        "清空后新开的会话不再自动绑定版本：未绑定的会话按 Working Copy 实时消费"
        "（个人实例默认活读）。已经绑定版本的会话不受影响；清空幂等（已空也成功）。"
        "企业实例（DATASWARM_REQUIRE_RELEASE）拒绝清空：那里的会话必须固定语义版本。"
        "与发布、切换生效版本使用同一能力；企业普通用户在服务端被拒绝。"
    ),
)
def clear_active_release(req: V1Request) -> dict:
    """清空当前工作空间的 active Release 指针（无行 = 从未设置；删除指针行）。"""
    return _call(lambda: service.clear(set_by=req.principal.principal_id))


@route(
    "GET", "/v1/workspaces/{workspace_id}/releases", operation_id="listReleases",
    summary="列出工作空间的 Release（新者优先）", tags=(TAG,), scope="workspace", capability=CAP_READ,
    listed=True, page_size=(20, 100), query={"status": Str(enum=("ready", "unbound"))},
    response=Obj({
        "items": Arr(_RELEASE), "next_page_token": Str(), "total": Int(),
        "workspace_id": Str(),
    }, additional=False),
    errors=("RELEASE_NOT_FOUND",),
)
def list_releases(req: V1Request) -> dict:
    def run() -> dict:
        rows, total = service.list_releases(status=req.params.get("status"),
                                            limit=req.pager.page_size, offset=req.pager.offset)
        return req.pager.page(rows, total=total)

    return _call(run)


@route(
    "GET", "/v1/workspaces/{workspace_id}/releases/{release_id}", operation_id="getRelease",
    summary="读取一个 Release 的元数据", tags=(TAG,), scope="workspace", capability=CAP_READ,
    response=_RELEASE, errors=("RELEASE_NOT_FOUND",),
)
def get_release(req: V1Request) -> dict:
    release_id = req.path_params["release_id"]
    view = _call(lambda: service.get_release(release_id))
    if view is None:
        raise _not_found(release_id)
    return view


@route(
    "GET", "/v1/workspaces/{workspace_id}/releases/{release_id}/validation",
    operation_id="getReleaseValidation", summary="读取 Release 的校验与绑定摘要",
    tags=(TAG,), scope="workspace", capability=CAP_READ, response=_VALIDATION,
    errors=("RELEASE_NOT_FOUND",),
)
def get_release_validation(req: V1Request) -> dict:
    release_id = req.path_params["release_id"]
    view = _call(lambda: service.release_validation(release_id))
    if view is None:
        raise _not_found(release_id)
    return view


_GRAPH_TABLE = Obj({
    "id": Str(), "name": Str(), "label": Str(), "source_id": Str(), "source_name": Str(),
    "snapshot_id": Str(), "binding_generation": Int(),
    "missing": Bool(default=False, description="幽灵表：Release 引用的表在当前快照中缺失，按断端展示"),
    "sql_parts": Arr(Str(), description="表名按数据库、表拆开的各个部分"),
    "columns": Arr(Obj({
        "id": Str(), "name": Str(), "label": Str(), "data_type": Str(), "sensitive": Bool(),
    }, additional=False)),
}, additional=False)
_RELEASE_GRAPH = Obj({
    "release_id": Str(), "workspace_id": Str(),
    "status": Str(enum=("ready", "unbound"), description="当前 Workspace 的 Binding 状态"),
    "binding_reason_detail": Str(),
    "content_digest": Str(description="内容的 SHA-256 逻辑摘要"),
    "items": Arr(Obj({
        "id": Str(), "kind": Str(enum=("term", "entity", "metric", "rule", "mapping", "example")),
        "kind_label": Str(), "label": Str(), "description": Str(),
        "details": Obj({}, additional=True, description="随类型不同：适用范围、实体结构与映射状态、口径定义等"),
    }, additional=False), description="业务节点：严格来自该 Release 的内容分节，不回退活表"),
    "edges": Arr(Obj({
        "id": Str(), "source": Str(), "target": Str(), "label": Str(), "basis": Str(),
        "revision": Int(), "cardinality": Str(), "relation_type": Str(), "usage": Str(),
        "editable": Bool(description="版本图只读：手动关系也只展示"),
        "implementation_status": Str(), "consumption": Str(),
    }, additional=True), description="业务边：概念映射、指标依赖、知识适用范围和手动关系"),
    "tables": Arr(_GRAPH_TABLE, description="当前快照里被 Release 引用到的物理表；引用缺失的表以幽灵条目返回"),
    "views": Arr(Obj({
        "id": Str(), "name": Str(), "members": Arr(Str()),
        "positions": Obj({}, additional=True), "revision": Int(),
        "unavailable_count": Int(description="已经不在该版本内容里的成员数量"),
    }, additional=False), description="发布时保存的领域视图，仅投影该版本的成员"),
    "sources": Arr(Obj({"id": Str(), "name": Str()}, additional=False)),
    "warnings": Arr(Str(), description="源无快照、引用缺失等提示"),
    "relation_types": Obj({}, additional=True, description="可选的关系类型及其适用两端"),
}, additional=False)


@route(
    "GET", "/v1/workspaces/{workspace_id}/releases/{release_id}/graph",
    operation_id="getReleaseGraph",
    summary="读取 Release 的版本图：业务内容读 Release 分节，物理底座读当前发布快照",
    tags=(TAG,), scope="workspace", capability=CAP_READ,
    response=_RELEASE_GRAPH, errors=("RELEASE_NOT_FOUND", "OBJECT_STORAGE_UNAVAILABLE"),
    description=(
        "版本图是 Release 业务内容与当前物理底座的组合视图，供 Release 页的图预览复用本体工作台的"
        "渲染组件：术语、实体、指标口径和知识只来自该 Release 的内容分节——发布之后新增的资产不出现在"
        "旧版本图里，不回退活表；物理表和列来自当前发布快照，只返回 Release 引用到的底座，引用对象缺失"
        "的表以 missing 幽灵条目返回（断端可视化，不悄悄丢边）；实体映射按当前快照标 current/unbound/"
        "stale；join 的人工确认状态取 Release 内容的覆盖层。只读，不执行业务 SQL。"
    ),
)
def get_release_graph(req: V1Request) -> dict:
    release_id = req.path_params["release_id"]
    view = _call(lambda: release_graph.read_release(release_id))
    if view is None:
        raise _not_found(release_id)
    return view
