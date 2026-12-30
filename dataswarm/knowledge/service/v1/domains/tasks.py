# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""/v1 的通用异步任务与制品接口（G8）：查询 Task、上传包 finalize、读取 Artifact。

设计见《02-EDKE接口与执行上下文》§2.4/§6 与《04-存储与异步任务》§2。
上传目标凭证只绑定 Task 且短期有效，不能替代 EDKE capability 授权；finalize 需要
幂等键。导出下载需要单独的 ``release:export`` 能力，不因消费权自动获得。
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from ....engine.release import archive
from ....engine.tasks import service as task_service
from ..errors import (
    ACCESS_DENIED,
    ARTIFACT_EXPIRED,
    ARTIFACT_NOT_FOUND,
    OBJECT_STORAGE_UNAVAILABLE,
    TASK_NOT_FINALIZABLE,
    TASK_NOT_FOUND,
    VALIDATION_FAILED,
    ApiError,
)
from ..mapping import translated
from ..request import V1Request
from ..router import route
from ..schema import Int, Obj, Str

TAG = "tasks"
CAP_TASK_READ = "release:read"
CAP_IMPORT = "release:import"
CAP_EXPORT = "release:export"

TASK_VIEW = Obj({
    "task_id": Str(),
    "task_type": Str(enum=("release_import", "release_export"),
                     description="release_import 导入上传任务；release_export 导出任务"),
    "workspace_id": Str(),
    "status": Str(enum=("awaiting_upload", "queued", "running", "succeeded", "failed", "expired"),
                  description="awaiting_upload → queued → running → succeeded/failed/expired"),
    "created_at": Str(),
    "updated_at": Str(),
    "progress": Obj({}, additional=True, description="可选进度提示；终态以 status/result_ref/error 为准"),
    "result_ref": Str(nullable=True, description="结果引用：Release 编号或 Artifact 编号"),
    "result_kind": Str(nullable=True, enum=("release", "artifact"),
                       description="result_ref 指向的资源类型"),
    "error": Obj({"code": Str(), "message": Str()}, additional=False, nullable=True,
                 description="失败后的脱敏错误摘要；成功时为 null"),
    "principal_id": Str(),
    "input_bytes": Int(),
    "declared_bytes": Int(),
    "upload_expires_at": Str(nullable=True, description="导入上传目标的失效时间；finalize 后为 null"),
}, additional=False)

UPLOAD_TARGET = Obj({
    "task_id": Str(),
    "url": Str(description="绑定了当前 Task 的受控上传地址"),
    "token": Str(description="上传目标凭证；只用于上传绑定，不能替代 EDKE 授权"),
    "expires_at": Str(),
    "max_bytes": Int(),
}, additional=False)

_ARTIFACT_DOWNLOAD = Obj({
    "token": Str(description="短期受控下载凭证，由服务代理/内部下载接口校验"),
    "expires_at": Str(),
    "content_type": Str(),
    "size_bytes": Int(),
    "sha256": Str(),
}, additional=False)

_ARTIFACT = Obj({
    "artifact_id": Str(),
    "workspace_id": Str(),
    "task_id": Str(nullable=True),
    "kind": Str(),
    "content_type": Str(),
    "size_bytes": Int(),
    "sha256": Str(),
    "status": Str(enum=("ready", "expired")),
    "expires_at": Str(),
    "created_by": Str(),
    "created_at": Str(),
    "expired_at": Str(nullable=True),
    "download": _ARTIFACT_DOWNLOAD,
}, additional=False)


def _task_call(action: Callable[[], Any]) -> Any:
    try:
        with translated():
            return action()
    except task_service.TaskNotFoundError as exc:
        raise ApiError(TASK_NOT_FOUND.code, f"任务 {exc.args[0]!r} 不存在") from exc
    except task_service.TaskStateError as exc:
        raise ApiError(exc.code or TASK_NOT_FINALIZABLE.code, str(exc)) from exc
    except task_service.TaskFinalizeError as exc:
        raise ApiError(exc.code or VALIDATION_FAILED.code, str(exc), {"issues": exc.issues}) from exc
    except task_service.ArtifactNotFoundError as exc:
        raise ApiError(ARTIFACT_NOT_FOUND.code, f"制品 {exc.args[0]!r} 不存在") from exc
    except task_service.ArtifactExpiredError as exc:
        raise ApiError(ARTIFACT_EXPIRED.code, "制品已过期，需要重新导出") from exc


@route(
    "GET", "/v1/tasks/{task_id}", operation_id="getTask",
    summary="查询导入、导出等通用异步任务的权威状态", tags=(TAG,), scope="none",
    capability=CAP_TASK_READ, response=TASK_VIEW, errors=("TASK_NOT_FOUND",),
    description="任务状态与 result_ref/error 以持久化记录为准；progress 只是提示。",
)
def get_task(req: V1Request) -> dict:
    return _task_call(lambda: task_service.get_task(req.path_params["task_id"]))


_PACKAGE_MANIFEST = Obj({
    "format_version": Int(), "package_kind": Str(),
    "content_digest": Str(description="包内 manifest 声明的内容逻辑摘要；finalize 时与重算值核对"),
    "release_id": Str(description="由内容摘要派生的 Release 编号"),
}, additional=False, nullable=True,
   description="包内 manifest.json 的元数据预览；结构不可读时为 null（严格校验在 finalize 执行）")
_UPLOAD_RESPONSE = Obj({**TASK_VIEW.properties, "package_manifest": _PACKAGE_MANIFEST}, additional=False)

@route(
    "POST", "/v1/tasks/{task_id}:upload", operation_id="uploadTaskPackage",
    summary="把 Release ZIP 包上传到任务绑定的受控 staging 对象", tags=(TAG,), scope="none",
    capability=CAP_IMPORT, side_effects=True, body=None, binary_media_type="application/zip",
    max_body_bytes=archive.MAX_PACKAGE_BYTES, success_status=200, response=_UPLOAD_RESPONSE,
    query={"token": Str(required=True, max_length=512, description="创建导入任务时返回的上传目标凭证")},
    errors=("TASK_NOT_FOUND", "TASK_NOT_FINALIZABLE", "VALIDATION_FAILED", "ACCESS_DENIED",
            "OBJECT_STORAGE_UNAVAILABLE"),
    description=(
        "上传目标凭证只绑定当前 Task 且短期有效；仍需调用方具备 release:import 能力。"
        "上传成功后调用 finalize 触发校验与导入；未 finalize 前可重复上传覆盖 staging 对象。"
        "响应附 package_manifest（包内溯源元数据）：用户在 finalize 前确认「这是哪个版本导出的包」；"
        "结构不可读时为 null，严格校验仍以 finalize 为准。"
    ),
)
def upload_task_package(req: V1Request) -> dict:
    payload = req.body if isinstance(req.body, (bytes, bytearray)) else b""
    return _task_call(lambda: task_service.upload_package(
        req.path_params["task_id"], req.params["token"], bytes(payload)))


@route(
    "POST", "/v1/tasks/{task_id}:finalize", operation_id="finalizeTask",
    summary="finalize 已上传的 Release 包：校验对象与 ZIP 结构后转 queued", tags=(TAG,), scope="none",
    capability=CAP_IMPORT, side_effects=True, success_status=202,
    body=Obj({}, additional=False), response=TASK_VIEW,
    errors=("TASK_NOT_FOUND", "TASK_NOT_FINALIZABLE", "VALIDATION_FAILED", "OBJECT_STORAGE_UNAVAILABLE"),
    description=(
        "只允许 awaiting_upload 状态的导入任务；校验上传对象大小、摘要、ZIP 安全边界与内容"
        "逻辑 digest 后进入 queued，由持久化 worker 执行目标侧物理兼容校验与原子导入。"
        "校验失败任务置 failed，修正后必须创建新的导入任务。"
    ),
)
def finalize_task(req: V1Request) -> dict:
    return _task_call(lambda: task_service.finalize_task(req.path_params["task_id"]))


@route(
    "GET", "/v1/artifacts/{artifact_id}", operation_id="getArtifact",
    summary="读取导出制品元数据并获取短期受控下载凭证", tags=(TAG,), scope="none",
    capability=CAP_EXPORT, response=_ARTIFACT,
    errors=("ARTIFACT_NOT_FOUND", "ARTIFACT_EXPIRED"),
    description=(
        "需要单独的 release:export 能力，不因知识消费权自动获得导出权。过期制品返回 "
        "410 ARTIFACT_EXPIRED；下载凭证短期有效，不暴露对象存储地址或凭据。"
    ),
)
def get_artifact(req: V1Request) -> dict:
    return _task_call(lambda: task_service.get_artifact(req.path_params["artifact_id"]))


__all__ = [
    "ACCESS_DENIED",
    "CAP_EXPORT",
    "CAP_IMPORT",
    "CAP_TASK_READ",
    "OBJECT_STORAGE_UNAVAILABLE",
    "TAG",
    "TASK_VIEW",
    "UPLOAD_TARGET",
]
