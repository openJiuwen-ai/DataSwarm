# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Release 发布、安装、绑定和 active 选择。"""
from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from typing import Any

from ..common import workspace_context
from ..common.meta_db import _connect, _exec, _fetch_dicts, _fetch_one_dict, _is_sqlite_conn
from . import binding, content, install_store, objects, protocol, store

_write_lock = threading.Lock()
logger = logging.getLogger(__name__)

#: working-copy 摘要里取「最后修改时间」的列（各内容表实际存在的时间戳列）
_TS_COLUMNS: tuple[tuple[str, str], ...] = (
    ("dw_ontology_terms", "updated_at"),
    ("dw_physical_associations", "updated_at"),
    ("dw_ontology_workbench", "updated_at"),
    ("dw_semantic_join_status", "confirmed_at"),
    ("dw_metric_defs", "updated_at"),
    ("dw_metric_revisions", "created_at"),
    ("dw_metric_bindings", "created_at"),
    ("dw_metric_concept_map", "created_at"),
    ("dw_business_knowledge", "updated_at"),
)


class ContentValidationError(ValueError):
    """内容或包校验失败；``issues`` 是给人看的问题清单。"""

    def __init__(self, issues: list[str]) -> None:
        super().__init__("; ".join(issues))
        self.issues = list(issues)


class ReleaseStrictError(ValueError):
    """This instance (DATASWARM_REQUIRE_RELEASE) forbids release-less live consumption."""

    def __init__(self, detail: str) -> None:
        super().__init__(detail)
        self.detail = detail


class ReleaseBindingUnavailable(ValueError):
    """Release is installed but its local physical Binding is not ready."""

    def __init__(self, release_id: str, reason_code: str = "") -> None:
        super().__init__(f"Release {release_id} 当前无法绑定" + (f"：{reason_code}" if reason_code else ""))
        self.release_id = release_id
        self.reason_code = reason_code


class TaskFenceLost(RuntimeError):
    """A task worker lost its lease/fencing generation; its result must not commit."""


def _workspace_id() -> str:
    return workspace_context.current_workspace().workspace_id


def _tx(apply: Callable[[Any], None]) -> None:
    """Run ``apply`` inside one metadata transaction (BEGIN IMMEDIATE / START TRANSACTION)."""
    with _write_lock:
        conn = _connect()
        try:
            _exec(conn, "BEGIN IMMEDIATE" if _is_sqlite_conn(conn) else "START TRANSACTION")
            apply(conn)
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()


def working_copy_summary() -> dict[str, Any]:
    """Return the working-copy view: per-section counts, last modification and the active release."""
    store._ensure()
    workspace_id = _workspace_id()
    try:
        counts = _counts(content.build_release_content(workspace_id))
    except (ValueError, TypeError):
        # A broken draft must not block browsing, exporting or rebinding existing installations.
        counts = {}
    last_modified = ""
    conn = _connect()
    try:
        for table, column in _TS_COLUMNS:
            rows = _fetch_dicts(conn, f"SELECT MAX({column}) AS m FROM {table}")
            value = str(rows[0].get("m") or "") if rows else ""
            last_modified = max(last_modified, value)
    finally:
        conn.close()
    active_id = (store.get_active(workspace_id) or {}).get("release_id")
    return {
        "workspace_id": workspace_id,
        "asset_counts": counts,
        "last_modified": last_modified,
        "active_release_id": active_id,
    }


def _warm_glossary_vectors(workspace_id: str, release_id: str) -> None:
    """Best-effort build of the release-scoped term vector index; never blocks/fails publish."""
    try:
        from ..glossary import release_vectors

        release_vectors.build_release_vectors(workspace_id, release_id)
    except Exception as exc:  # noqa: BLE001 - 派生索引失败不影响 Release
        logger.warning("[release] 版本内术语向量构建跳过 release=%s: %s", release_id, type(exc).__name__)


def _finish_import_task(conn: Any, task: dict[str, Any] | None, release_id: str) -> None:
    if task is None:
        return
    from ..tasks import store as task_store

    updated = task_store.finish_claimed_task(
        conn, task["task_id"], owner=task["owner"], fencing_generation=task["fencing_generation"],
        status=task_store.STATUS_SUCCEEDED, result_kind="release", result_ref=release_id,
        progress={"phase": "succeeded", "percent": 100}, now=task.get("now"),
    )
    if updated == 0:
        raise TaskFenceLost(task["task_id"])


def _install(document: dict[str, Any], *, created_by: str, publish: bool,
             task: dict[str, Any] | None = None) -> dict[str, Any]:
    workspace_id = _workspace_id()
    protocol.validate_document(document)
    digest = protocol.logical_digest(document)
    release_id = protocol.RELEASE_PREFIX + digest
    data = protocol.canonical_bytes(document)
    store.ensure_schema()
    objects.write_object(digest, data)

    def apply(conn: Any) -> None:
        install_store.insert(conn, workspace_id=workspace_id, release_id=release_id, content_digest=digest,
                             protocol_version=protocol.FORMAT_VERSION, content_bytes=len(data),
                             counts=_counts(document), created_by=created_by)
        existing = _locked_binding(conn, workspace_id, release_id)
        result = existing or binding.bind_in_transaction(document, release_id, workspace_id, conn)
        if publish and result["status"] == binding.READY:
            store.set_active(conn, workspace_id, release_id, set_by=created_by)
        _finish_import_task(conn, task, release_id)

    _tx(apply)
    _warm_glossary_vectors(workspace_id, release_id)
    view = get_release(release_id)
    if view is None:
        raise RuntimeError("Release 安装记录创建后无法读取")
    return view


def _locked_binding(conn: Any, workspace_id: str, release_id: str) -> dict | None:
    return _fetch_one_dict(conn, "SELECT status,reason_code FROM dw_workspace_release_bindings "
                           "WHERE workspace_id=? AND release_id=?" + ("" if _is_sqlite_conn(conn) else " FOR UPDATE"),
                           (workspace_id, release_id))


def import_release(package: dict[str, Any], *, created_by: str = "",
                   task: dict[str, Any] | None = None) -> dict[str, Any]:
    """Repeated imports preserve the existing binding and never move active."""
    return _install(package, created_by=created_by, publish=False, task=task)


def get_release(release_id: str) -> dict[str, Any] | None:
    """Return one installed Release of the current Workspace."""
    row = store.get_release(_workspace_id(), release_id)
    return store.row_view(row) if row else None


def list_releases(*, status: str | None = None, limit: int = 50, offset: int = 0) -> tuple[list[dict], int]:
    return store.list_releases(_workspace_id(), status=status, limit=limit, offset=offset)


def release_validation(release_id: str) -> dict[str, Any] | None:
    view = get_release(release_id)
    if view is None:
        return None
    return {key: view[key] for key in ("release_id", "workspace_id", "status", "binding_status",
            "binding_reason_code", "binding_reason_detail", "asset_counts", "content_digest")}


def activate(release_id: str, *, set_by: str = "") -> dict[str, Any] | None:
    workspace_id = _workspace_id()
    if not install_store.get(workspace_id, release_id):
        return None

    def apply(conn: Any) -> None:
        row = _locked_binding(conn, workspace_id, release_id)
        if not row or row["status"] != binding.READY:
            raise ReleaseBindingUnavailable(release_id, (row or {}).get("reason_code", ""))
        store.set_active(conn, workspace_id, release_id, set_by=set_by)

    _tx(apply)
    return get_release(release_id)


def clear(*, set_by: str = "") -> dict[str, Any]:
    """Clear the current workspace's active-release pointer (back to "never set").

    Afterwards new sessions stop binding a Release automatically and unbound sessions
    consume the Working Copy live. Idempotent: clearing an already-empty pointer
    succeeds. Instances running with ``DATASWARM_REQUIRE_RELEASE`` refuse — their
    sessions must always carry a pinned Release, so the pointer must stay set.

    Args:
        set_by: Principal recorded for the audit trail.

    Returns:
        ``{"workspace_id", "active_release_id": None}``.

    Raises:
        ReleaseStrictError: When this instance requires explicit releases.
    """
    from . import context as release_context

    store._ensure()
    if release_context.require_release():
        raise ReleaseStrictError("本实例已开启 DATASWARM_REQUIRE_RELEASE：会话必须固定语义版本，不能清空生效版本")
    workspace_id = _workspace_id()
    _tx(lambda conn: store.clear_active(conn, workspace_id))
    return {"workspace_id": workspace_id, "active_release_id": None}


def load_release_content(release_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """Load and verify an installed Release content object."""
    workspace_id = _workspace_id()
    installed = install_store.get(workspace_id, release_id)
    if installed is None:
        raise KeyError(release_id)
    try:
        parsed = content.load_content(objects.read_object(str(installed["content_digest"])))
    except (TypeError, ValueError) as exc:
        raise objects.ObjectStoreError("Release 内容对象损坏") from exc
    if content.logical_digest(parsed) != installed["content_digest"] or protocol.release_id(parsed) != release_id:
        raise objects.ObjectStoreError("Release 内容对象与登记摘要不一致（内容损坏）")
    return parsed, installed


def bind_release(release_id: str) -> dict[str, Any] | None:
    """Synchronously rebind a Release to the current Workspace Snapshot."""
    workspace_id = _workspace_id()
    try:
        parsed, _ = load_release_content(release_id)
    except KeyError:
        return None
    return binding.bind(parsed, release_id, workspace_id)


def binding_status(release_id: str) -> dict[str, Any] | None:
    """Return the local Binding without falling back to Release status."""
    workspace_id = _workspace_id()
    installed = install_store.get(workspace_id, release_id)
    if installed is None:
        return None
    from . import binding_store

    return binding_store.get(workspace_id, release_id)


def _counts(document: dict) -> dict[str, int]:
    counts = {key: len(document[key]) for key in protocol.TOP_LEVEL_KEYS[2:-1]}
    counts["physical_sources"] = len(document["physical_contract"]["sources"])
    return counts


def validate_working_copy() -> dict[str, Any]:
    """Validate semantic v2 content without querying a business database."""
    workspace_id = _workspace_id()
    try:
        document = content.build_release_content(workspace_id)
        protocol.validate_document(document)
    except (ValueError, TypeError) as exc:
        return {"workspace_id": workspace_id, "ok": False, "issues": [str(exc)], "asset_counts": {}}
    counts = _counts(document)
    formal = sum(counts[key] for key in ("terms", "entities", "relations", "joins", "metrics", "knowledge"))
    if formal == 0:
        return {"workspace_id": workspace_id, "ok": False, "issues": ["工作空间没有任何正式语义资产，不能发布空的 Release"],
                "asset_counts": counts}
    return {"workspace_id": workspace_id, "ok": True, "issues": [], "asset_counts": counts}


def publish(*, created_by: str = "") -> dict[str, Any]:
    try:
        document = content.build_release_content(_workspace_id())
        protocol.validate_document(document)
    except (ValueError, TypeError) as exc:
        raise ContentValidationError([str(exc)]) from exc
    if not any(document[key] for key in protocol.TOP_LEVEL_KEYS[2:-2]):
        raise ContentValidationError(["工作空间没有任何正式语义资产，不能发布空的 Release"])
    return _install(document, created_by=created_by, publish=True)
