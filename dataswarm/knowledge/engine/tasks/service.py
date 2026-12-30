# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""通用异步任务编排：Release 导入上传任务、导出任务与制品访问（G8）。

状态机（设计 02 §6 / 04 §2）：

- 导入：``awaiting_upload → queued → running → succeeded | failed | expired``。
  创建任务返回绑定 Task 的短期上传目标（token 只存摘要）；上传写 staging 对象；
  finalize 校验对象大小/摘要与 ZIP 包结构后转 queued；worker 认领并执行导入。
- 导出：``queued → running → succeeded | failed``，成功后产出带 24h 有效期的
  artifact；过期读取返回 ``ARTIFACT_EXPIRED``，下载 token 短期有效。
- 失败/过期任务不能复活；修正后必须创建新任务。首版不提供任务取消。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import os
import secrets
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote

from ..common.paths import get_user_workspace_dir
from ..common.timeutil import parse_ts
from ..release import archive, content, objects
from ..release import store as release_store
from . import store

logger = logging.getLogger(__name__)

UPLOAD_TARGET_TTL_S = 30 * 60
ARTIFACT_TTL_S = 24 * 3600
DOWNLOAD_TOKEN_TTL_S = 5 * 60
LEASE_SECONDS = 60
ORPHAN_GRACE_S = 24 * 3600
_SIGNING_ENV = "JIUWENSWARM_ARTIFACT_SIGNING_KEY"
_SIGNING_FILE = "artifact-signing.key"


class TaskNotFoundError(KeyError):
    """Task 不存在。"""


class TaskStateError(ValueError):
    """Task 当前状态不允许该操作；``code`` 是稳定错误码。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class TaskFinalizeError(ValueError):
    """finalize 校验失败（任务同时置 failed，调用方须新建任务重试）。"""

    def __init__(self, message: str, *, issues: list[str] | None = None, code: str = "VALIDATION_FAILED") -> None:
        super().__init__(message)
        self.code = code
        self.issues = list(issues or [])


class ArtifactNotFoundError(KeyError):
    """Artifact 不存在。"""


class ArtifactExpiredError(ValueError):
    """Artifact 已过期。"""


class ReleaseMissingError(LookupError):
    """导出请求引用的 Release 不存在或不属于当前工作空间。"""


def _workspace_id() -> str:
    from ..common import workspace_context

    return workspace_context.current_workspace().workspace_id


def _locate_row_workspace(lookup: Callable[[], dict[str, Any] | None], missing: Exception) -> str:
    """scope=none 的任务/制品查询跨工作空间定位行所属空间。

    每个工作空间一张元库，``task_id``/``artifact_id`` 全局唯一：先按当前上下文
    （单空间形态自动选中）查找，没有上下文或多空间未选中时逐空间主键查找，
    都未命中抛 ``missing``。找不到任务与找不到空间是两种失败，不在此合并。
    """
    from ..common import workspace_context

    def _hit() -> str | None:
        row = lookup()
        if row is not None and row.get("workspace_id"):
            return str(row["workspace_id"])
        return None

    try:
        found = _hit()
        if found:
            return found
    except workspace_context.WorkspaceContextError:
        pass
    try:
        contexts = list(workspace_context.list_workspaces())
    except workspace_context.WorkspaceContextError:
        # 登记表本身不可读时无法跨空间扫描：按「当前上下文未命中」报告 not-found，
        # 不把定位失败伪装成空间上下文错误。
        contexts = []
    for context in contexts:
        token = workspace_context.set_current(context.workspace_id)
        try:
            found = _hit()
            if found:
                return found
        finally:
            workspace_context.reset(token)
    raise missing


@contextmanager
def _row_workspace_scope(lookup: Callable[[], dict[str, Any] | None], missing: Exception) -> Iterator[None]:
    """定位任务/制品所属工作空间，并在该空间上下文内执行块内逻辑。"""
    from ..common import workspace_context

    workspace_id = _locate_row_workspace(lookup, missing)
    token = workspace_context.set_current(workspace_id)
    try:
        yield
    finally:
        workspace_context.reset(token)


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _upload_target(task_id: str, token: str, expires_at: str) -> dict[str, Any]:
    return {
        "task_id": task_id,
        "url": f"/v1/tasks/{task_id}:upload?token={quote(token)}",
        "token": token,
        "expires_at": expires_at,
        "max_bytes": archive.MAX_PACKAGE_BYTES,
    }


def create_import_task(
    *, principal_id: str = "", declared_bytes: int = 0, declared_digest: str = "",
    idempotency_key: str = "", request_digest: str = "", now: datetime | None = None,
) -> dict[str, Any]:
    """Create an awaiting_upload import task and return the task plus its upload target."""
    store._ensure()
    workspace_id = _workspace_id()
    moment = now or datetime.now().astimezone()
    token = secrets.token_urlsafe(32)
    task_id = store.new_task_id()
    expires_at = store.future(UPLOAD_TARGET_TTL_S, now=moment)
    row = {
        "task_id": task_id,
        "workspace_id": workspace_id,
        "task_type": store.TASK_IMPORT,
        "principal_id": principal_id,
        "request_digest": request_digest,
        "idempotency_key": idempotency_key,
        "status": store.STATUS_AWAITING_UPLOAD,
        "declared_bytes": int(declared_bytes or 0),
        "declared_digest": declared_digest,
        "upload_token_hash": _hash_token(token),
        "upload_expires_at": expires_at,
        "progress": {"phase": "awaiting_upload", "percent": 0},
        "created_at": store.timestamp(moment),
        "updated_at": store.timestamp(moment),
    }
    with store.transaction() as conn:
        store.insert_task(conn, row)
    stored = store.get_task(task_id)
    return {"task": store.task_view(stored or row), "upload": _upload_target(task_id, token, expires_at)}


def create_export_task(release_id: str, *, principal_id: str = "", now: datetime | None = None) -> dict[str, Any]:
    """Create a queued export task for one existing Release (does not change active)."""
    store._ensure()
    release_store.ensure_schema()
    workspace_id = _workspace_id()
    release = release_store.get_release(workspace_id, release_id)
    if release is None:
        raise ReleaseMissingError(release_id)
    moment = now or datetime.now().astimezone()
    task_id = store.new_task_id()
    row = {
        "task_id": task_id,
        "workspace_id": workspace_id,
        "task_type": store.TASK_EXPORT,
        "principal_id": principal_id,
        "status": store.STATUS_QUEUED,
        "input_ref": release_id,
        "progress": {"phase": "queued", "percent": 0},
        "created_at": store.timestamp(moment),
        "updated_at": store.timestamp(moment),
    }
    with store.transaction() as conn:
        store.insert_task(conn, row)
    return store.task_view(store.get_task(task_id) or row)


def _require_task(task_id: str) -> dict[str, Any]:
    row = store.get_task(task_id)
    if row is None:
        raise TaskNotFoundError(task_id)
    return row


def _expired(row: dict[str, Any], now: datetime) -> bool:
    expires = parse_ts(row.get("upload_expires_at"))
    return expires is not None and now >= expires


def _fail_awaiting(task_id: str, message: str, *, code: str = "VALIDATION_FAILED",
                   now: datetime | None = None) -> None:
    moment = now or datetime.now().astimezone()
    store.transition_task(
        task_id,
        from_statuses=(store.STATUS_AWAITING_UPLOAD,),
        fields={
            "status": store.STATUS_FAILED,
            "error_code": code,
            "error_message": message[:1000],
            "finished_at": store.timestamp(moment),
        },
        now=moment,
    )


def upload_package(task_id: str, token: str, data: bytes, *, now: datetime | None = None) -> dict[str, Any]:
    """Store an uploaded ZIP at the task-bound staging object (before finalize).

    Raises:
        TaskNotFoundError: Unknown task.
        TaskStateError: Task is not awaiting an upload (or target expired).
        PermissionError: Upload token does not bind to this task.
        ValueError: Uploaded bytes fail declared size / empty checks.
    """
    with _row_workspace_scope(lambda: store.get_task(task_id), TaskNotFoundError(task_id)):
        row = _require_task(task_id)
        if row["task_type"] != store.TASK_IMPORT:
            raise TaskStateError("TASK_NOT_FINALIZABLE", "这个任务不接受上传")
        stored_hash = str(row.get("upload_token_hash") or "")
        if not token or not stored_hash or not hmac.compare_digest(stored_hash, _hash_token(token)):
            raise PermissionError("上传目标凭证无效")
        moment = now or datetime.now().astimezone()
        if row["status"] != store.STATUS_AWAITING_UPLOAD:
            raise TaskStateError("TASK_NOT_FINALIZABLE", "任务当前的状态不允许上传")
        if _expired(row, moment):
            store.mark_expired(task_id, reason="上传目标已过期，请重新创建导入任务", now=moment)
            raise TaskStateError("TASK_NOT_FINALIZABLE", "上传目标已过期，请重新创建导入任务")
        if not data:
            raise TaskFinalizeError("上传的 Release 包为空")
        if len(data) > archive.MAX_PACKAGE_BYTES:
            raise ValueError(f"上传包超过大小上限（{archive.MAX_PACKAGE_BYTES} 字节）")
        declared = int(row.get("declared_bytes") or 0)
        if declared > 0 and len(data) != declared:
            raise TaskFinalizeError(f"上传包大小与声明不一致（声明 {declared}，实际 {len(data)}）")
        digest = hashlib.sha256(data).hexdigest()
        objects.write_object(digest, data)
        updated = store.set_uploaded(task_id, digest=digest, size=len(data), now=moment)
        if updated is None:
            raise TaskStateError("TASK_NOT_FINALIZABLE", "任务当前的状态不允许上传")
        view = store.task_view(updated)
        view["package_manifest"] = archive.read_manifest(data)
        return view


def finalize_task(task_id: str, *, now: datetime | None = None) -> dict[str, Any]:
    """Validate the uploaded ZIP and move the import task from awaiting_upload to queued.

    Raises:
        TaskNotFoundError: Unknown task.
        TaskStateError: Not an import task, wrong state, or upload target expired.
        TaskFinalizeError: Uploaded bytes fail archive/size/digest validation (task marked failed).
        objects.ObjectStoreError: Object storage unavailable (retryable; task remains awaiting_upload).
    """
    with _row_workspace_scope(lambda: store.get_task(task_id), TaskNotFoundError(task_id)):
        row = _require_task(task_id)
        moment = now or datetime.now().astimezone()
        if row["task_type"] != store.TASK_IMPORT:
            raise TaskStateError("TASK_NOT_FINALIZABLE", "只有导入任务支持 finalize")
        if row["status"] != store.STATUS_AWAITING_UPLOAD:
            raise TaskStateError("TASK_NOT_FINALIZABLE", "任务当前的状态不允许完成提交")
        if _expired(row, moment):
            store.mark_expired(task_id, reason="上传目标已过期，请重新创建导入任务", now=moment)
            raise TaskStateError("TASK_NOT_FINALIZABLE", "上传目标已过期，请重新创建导入任务")
        digest = str(row.get("input_digest") or "")
        size = int(row.get("input_bytes") or 0)
        if not digest or size <= 0:
            message = "尚未上传 Release 包"
            _fail_awaiting(task_id, message, now=moment)
            raise TaskFinalizeError(message)
        data = objects.read_object(digest)
        if len(data) != size or hashlib.sha256(data).hexdigest() != digest:
            message = "上传对象与登记内容不一致"
            _fail_awaiting(task_id, message, now=moment)
            raise TaskFinalizeError(message)
        declared = int(row.get("declared_bytes") or 0)
        if declared > 0 and len(data) != declared:
            message = f"上传包大小与声明不一致（声明 {declared}，实际 {len(data)}）"
            _fail_awaiting(task_id, message, now=moment)
            raise TaskFinalizeError(message)
        try:
            package = archive.unpack_release(data)
        except archive.PackageFormatError as exc:
            message = "; ".join(exc.issues)
            _fail_awaiting(task_id, message, now=moment)
            raise TaskFinalizeError(message, issues=exc.issues) from exc
        actual_digest = content.logical_digest(package)
        declared_digest = str(row.get("declared_digest") or "")
        if declared_digest and declared_digest != actual_digest:
            message = "声明的摘要与包内容不一致"
            _fail_awaiting(task_id, message, now=moment)
            raise TaskFinalizeError(message)
        updated = store.transition_task(
            task_id,
            from_statuses=(store.STATUS_AWAITING_UPLOAD,),
            fields={
                "status": store.STATUS_QUEUED,
                "upload_expires_at": None,
                "progress": {"phase": "queued", "percent": 0},
                "error_code": "",
                "error_message": "",
            },
            now=moment,
        )
        if updated is None:
            raise TaskStateError("TASK_NOT_FINALIZABLE", "任务当前的状态不允许完成提交")
        return store.task_view(updated)


def get_task(task_id: str) -> dict[str, Any]:
    """Return one task view; raise :class:`TaskNotFoundError` when absent."""
    with _row_workspace_scope(lambda: store.get_task(task_id), TaskNotFoundError(task_id)):
        return store.task_view(_require_task(task_id))


def _signing_key() -> bytes:
    configured = os.environ.get(_SIGNING_ENV, "").strip()
    if configured:
        return configured.encode("utf-8")
    path = Path(get_user_workspace_dir()) / "config" / _SIGNING_FILE
    try:
        existing = path.read_text(encoding="utf-8").strip()
        if existing:
            return existing.encode("utf-8")
    except FileNotFoundError:
        pass
    path.parent.mkdir(parents=True, exist_ok=True)
    generated = secrets.token_urlsafe(32)
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        existing = path.read_text(encoding="utf-8").strip()
        if existing:
            return existing.encode("utf-8")
        raise
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        stream.write(generated)
        stream.flush()
        os.fsync(stream.fileno())
    return generated.encode("utf-8")


def _download_token(artifact_id: str, now: datetime) -> tuple[str, str]:
    expires_epoch = int(now.timestamp()) + DOWNLOAD_TOKEN_TTL_S
    payload = f"{artifact_id}:{expires_epoch}".encode()
    signature = hmac.new(_signing_key(), payload, hashlib.sha256).hexdigest()
    token = base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=") + "." + signature
    expires_at = datetime.fromtimestamp(expires_epoch, tz=now.tzinfo).isoformat(timespec="seconds")
    return token, expires_at


def _verify_download_token(token: str, artifact_id: str, now: datetime) -> None:
    encoded, _, signature = str(token or "").partition(".")
    if not encoded or not signature:
        raise PermissionError("下载凭证无效")
    try:
        payload = base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)).decode("ascii")
        token_artifact, expires_text = payload.rsplit(":", 1)
        expires_epoch = int(expires_text)
    except (ValueError, UnicodeDecodeError):
        raise PermissionError("下载凭证无效") from None
    expected = hmac.new(_signing_key(), payload.encode("ascii"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(signature, expected) or token_artifact != artifact_id:
        raise PermissionError("下载凭证无效")
    if now.timestamp() >= expires_epoch:
        raise PermissionError("下载凭证已过期，请重新获取")


def _expire_row(row: dict[str, Any], now: datetime) -> dict[str, Any]:
    updated = store.mark_artifact_expired(row["artifact_id"], now=now)
    return updated or row


def _is_expired(row: dict[str, Any], now: datetime) -> bool:
    if row.get("status") == store.ARTIFACT_EXPIRED:
        return True
    expires = parse_ts(row.get("expires_at"))
    return expires is not None and now >= expires


def get_artifact(artifact_id: str, *, now: datetime | None = None) -> dict[str, Any]:
    """Return artifact metadata plus a short-lived controlled download token.

    Raises:
        ArtifactNotFoundError: Unknown artifact.
        ArtifactExpiredError: Artifact expired (row marked expired).
    """
    with _row_workspace_scope(lambda: store.get_artifact_row(artifact_id),
                              ArtifactNotFoundError(artifact_id)):
        row = store.get_artifact_row(artifact_id)
        if row is None:
            raise ArtifactNotFoundError(artifact_id)
        moment = now or datetime.now().astimezone()
        if _is_expired(row, moment):
            _expire_row(row, moment)
            raise ArtifactExpiredError(artifact_id)
        token, token_expires_at = _download_token(artifact_id, moment)
        view = store.artifact_view(row)
        view["download"] = {
            "token": token,
            "expires_at": token_expires_at,
            "content_type": row.get("content_type") or "application/zip",
            "size_bytes": int(row.get("size_bytes") or 0),
            "sha256": row.get("sha256") or "",
        }
        return view


def verify_artifact_download(artifact_id: str, token: str, *, now: datetime | None = None) -> bytes:
    """Validate a short-lived download token and return the artifact bytes.

    Raises:
        PermissionError: Invalid, mismatched or expired download token.
        ArtifactNotFoundError: Unknown artifact.
        ArtifactExpiredError: Artifact itself expired.
        objects.ObjectStoreError: Object missing/corrupted/unavailable.
    """
    moment = now or datetime.now().astimezone()
    _verify_download_token(token, artifact_id, moment)
    with _row_workspace_scope(lambda: store.get_artifact_row(artifact_id),
                              ArtifactNotFoundError(artifact_id)):
        row = store.get_artifact_row(artifact_id)
        if row is None:
            raise ArtifactNotFoundError(artifact_id)
        if _is_expired(row, moment):
            _expire_row(row, moment)
            raise ArtifactExpiredError(artifact_id)
        data = objects.read_object(str(row.get("object_key") or ""))
        if hashlib.sha256(data).hexdigest() != str(row.get("sha256") or ""):
            raise objects.ObjectStoreError("Artifact 内容与登记摘要不一致")
        return data


def _metadata_refs() -> list[str]:
    """Return the metadata DB refs that may reference shared object-store entries."""
    from ..common import workspace_context

    refs: list[str] = []
    try:
        contexts = list(workspace_context.list_workspaces())
    except Exception:  # noqa: BLE001 - 无多工作空间登记时退回当前上下文
        contexts = []
    try:
        current = workspace_context.current_workspace()
    except Exception:  # noqa: BLE001 - 连当前上下文都不可读时由调用方 fail-closed
        current = None
    if current is not None and all(item.workspace_id != current.workspace_id for item in contexts):
        contexts.append(current)
    for context in contexts:
        ref = str(context.metadata_db_ref)
        if ref not in refs:
            refs.append(ref)
    return refs


def _global_object_referenced(object_key: str, *, exclude_artifact_id: str = "") -> bool:
    """Check shared-object references across every workspace metadata DB (fail closed)."""
    from ..common.meta_db import _connect

    if not object_key:
        return False
    refs = _metadata_refs()
    if not refs:
        return True
    for ref in refs:
        conn = _connect(ref)
        try:
            if store.object_referenced(conn, object_key, exclude_artifact_id=exclude_artifact_id):
                return True
        except Exception:  # noqa: BLE001 - 任一元库不可读时不回收共享对象
            logger.warning("[tasks] shared object reference check unavailable, keep object")
            return True
        finally:
            conn.close()
    return False


def _global_referenced_keys() -> set[str] | None:
    """Return referenced object keys across workspaces; ``None`` means the check is unavailable."""
    from ..common.meta_db import _connect

    refs = _metadata_refs()
    if not refs:
        return None
    keys: set[str] = set()
    for ref in refs:
        conn = _connect(ref)
        try:
            keys |= store.referenced_object_keys(conn)
        except Exception:  # noqa: BLE001 - 元库不可读时本轮清理放弃
            logger.warning("[tasks] referenced-key scan unavailable, skip orphan cleanup")
            return None
        finally:
            conn.close()
    return keys


def expire_artifacts(*, now: datetime | None = None) -> dict[str, Any]:
    """Mark expired artifacts and reclaim their object when no workspace still references it."""
    store._ensure()
    moment = now or datetime.now().astimezone()
    expired = 0
    deleted = 0
    for row in store.list_expired_artifacts(now=moment):
        _expire_row(row, moment)
        expired += 1
        if not row.get("object_key"):
            continue
        try:
            if not _global_object_referenced(str(row["object_key"]), exclude_artifact_id=row["artifact_id"]):
                objects.delete_object(str(row["object_key"]))
                deleted += 1
        except (objects.ObjectStoreError, NotImplementedError) as exc:
            logger.warning("[tasks] artifact 对象回收失败 artifact=%s: %s", row["artifact_id"], type(exc).__name__)
    return {"expired": expired, "deleted_objects": deleted}


def cleanup_orphan_objects(*, grace_seconds: int = ORPHAN_GRACE_S, now: datetime | None = None) -> dict[str, Any]:
    """Reclaim unreferenced object-store entries older than the grace period."""
    store._ensure()
    moment = now or datetime.now().astimezone()
    try:
        entries = objects.list_objects()
    except NotImplementedError:
        return {"status": "skipped", "reason": "object_store_list_unsupported", "deleted": 0, "kept": 0}
    referenced = _global_referenced_keys()
    if referenced is None:
        return {"status": "skipped", "reason": "metadata_unavailable", "deleted": 0, "kept": len(entries)}
    cutoff = moment.timestamp() - max(0, int(grace_seconds))
    deleted = 0
    kept = 0
    failed = 0
    for key, mtime in entries:
        if key in referenced or float(mtime) > cutoff:
            kept += 1
            continue
        try:
            objects.delete_object(key)
            deleted += 1
        except (objects.ObjectStoreError, NotImplementedError):
            failed += 1
    return {"status": "ok", "deleted": deleted, "kept": kept, "failed": failed}
