# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Workspace-scoped structures and view references; definitions keep their authority."""

from __future__ import annotations

import hashlib
import json
import unicodedata
import uuid

from ..common import workspace_context
from ..common.meta_db import _connect, _exec, _fetch_dicts, _fetch_one_dict, _now
from ..common.schema.ensure import ensure_system_schema


class RevisionConflict(ValueError):
    """The caller edited an older saved revision."""


def workspace() -> str:
    """Return the request workspace, whose connection supplies physical isolation."""
    return workspace_context.current_workspace().workspace_id or "default"


_ensured_refs: set[str] = set()


def ensure() -> None:
    """Ensure additive tables once per metadata database.

    Reads run on every recall, so the deployed schema is checked the first time a
    workspace is touched in this process (as the knowledge and glossary stores do),
    not on each read.
    """
    ref = workspace_context.current_workspace().metadata_db_ref
    if ref in _ensured_refs:
        return
    ensure_system_schema(ref)
    _ensured_refs.add(ref)


def records(kind: str) -> list[dict]:
    """Read saved entity structures, relations or views through one row source."""
    from ..release import reader

    def live_rows() -> list[dict]:
        ensure()
        conn = _connect()
        try:
            return _fetch_dicts(
                conn,
                "SELECT * FROM dw_ontology_workbench WHERE workspace_id=? AND record_kind=? ORDER BY created_at,record_id",
                (workspace(), kind),
            )
        finally:
            conn.close()

    rows = [dict(row) for row in reader.current_rows("ontology_workbench", live_rows)
            if row.get("record_kind") == kind]
    rows.sort(key=lambda row: (str(row.get("created_at") or ""), str(row.get("record_id") or "")))
    return [_decode(row) for row in rows]


def _decode(row: dict) -> dict:
    return {
        **json.loads(row["body_json"]),
        "id": row["record_id"],
        "revision": row.get("revision", 0),
        "created_at": row.get("created_at") or "",
        "updated_at": row.get("updated_at") or "",
    }


def remove(kind: str, identity: str, expected_revision: int) -> dict:
    """Remove a view/manual relation with optimistic concurrency and append history atomically."""
    if (
        kind not in {"view", "relation"}
        or isinstance(expected_revision, bool)
        or not isinstance(expected_revision, int)
    ):
        raise ValueError("请选择有效视图或手动关系及修订号")
    ensure()
    conn = _connect()
    try:
        deleted = _exec(
            conn,
            "DELETE FROM dw_ontology_workbench WHERE workspace_id=? AND record_kind=? AND record_id=? AND revision=?",
            (workspace(), kind, identity, expected_revision),
        )
        if deleted.rowcount != 1:
            raise RevisionConflict("条目已变化或已移除，请刷新后重试")
        from .workbench_actions import record

        record(
            identity,
            kind + "_remove",
            "移除领域视图" if kind == "view" else "移除手动关系",
            expected_revision,
            conn=conn,
        )
        conn.commit()
        return {"id": identity, "removed": True}
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def save(kind: str, identity: str, body: dict, expected_revision: int, *, conn=None) -> dict:
    """Compare-and-save one structure without last-writer-wins overwrites.

    Args:
        kind: entity, relation or view.
        identity: Stable record ID, or empty for a new generated ID.
        body: Validated metadata, never a second term/metric definition.
        expected_revision: Zero for create, otherwise the last read revision.
        conn: Optional caller transaction for atomic authority/model changes.
    Raises:
        RevisionConflict: A concurrent writer changed this record.
    """
    if kind not in {"entity", "relation", "view"}:
        raise ValueError("unsupported workbench record")
    if isinstance(expected_revision, bool) or not isinstance(expected_revision, int) or expected_revision < 0:
        raise ValueError("revision must be a nonnegative integer")
    ensure()
    own = conn is None
    conn = conn or _connect()
    identity = identity or f"ow_{uuid.uuid4().hex}"
    now = _now()
    try:
        previous = _fetch_one_dict(
            conn,
            "SELECT revision FROM dw_ontology_workbench WHERE workspace_id=? AND record_kind=? AND record_id=?",
            (workspace(), kind, identity),
        )
        if int((previous or {}).get("revision", 0)) != expected_revision:
            raise RevisionConflict("内容已被更新，请刷新后重试")
        payload = json.dumps(body, ensure_ascii=False, allow_nan=False)
        if kind == "view":
            name = " ".join(unicodedata.normalize("NFKC", str(body.get("name") or "")).casefold().split())
        elif kind == "relation":
            label = " ".join(unicodedata.normalize("NFKC", str(body.get("label") or "")).casefold().split())
            name = json.dumps([body.get("source"), label, body.get("target")], ensure_ascii=False)
        else:
            name = identity
        name_key = hashlib.sha256(name.encode("utf-8")).hexdigest()
        duplicate = _fetch_one_dict(
            conn,
            "SELECT record_id FROM dw_ontology_workbench WHERE workspace_id=? "
            "AND record_kind=? AND name_key=? AND record_id<>?",
            (workspace(), kind, name_key, identity),
        )
        if duplicate:
            raise RevisionConflict("同名视图或关系已存在，请刷新后编辑原条目")
        if previous:
            changed = _exec(
                conn,
                "UPDATE dw_ontology_workbench SET body_json=?,name_key=?,revision=revision+1,updated_at=? "
                "WHERE workspace_id=? AND record_kind=? AND record_id=? AND revision=?",
                (payload, name_key, now, workspace(), kind, identity, expected_revision),
            )
            if changed.rowcount != 1:
                raise RevisionConflict("内容已被更新，请刷新后重试")
        else:
            try:
                _exec(
                    conn,
                    "INSERT INTO dw_ontology_workbench "
                    "(workspace_id,record_kind,record_id,name_key,body_json,revision,created_at,updated_at) "
                    "VALUES (?,?,?,?,?,1,?,?)",
                    (workspace(), kind, identity, name_key, payload, now, now),
                )
            except Exception:
                # The unique key is the cross-process create race boundary.
                conn.rollback()
                if _fetch_one_dict(
                    conn,
                    "SELECT revision FROM dw_ontology_workbench WHERE workspace_id=? AND record_kind=? AND record_id=?",
                    (workspace(), kind, identity),
                ):
                    raise RevisionConflict("同一条目已被创建，请刷新后重试") from None
                raise
        if own:
            conn.commit()
        return {**body, "id": identity, "revision": expected_revision + 1, "updated_at": now}
    except Exception:
        conn.rollback()
        raise
    finally:
        if own:
            conn.close()
