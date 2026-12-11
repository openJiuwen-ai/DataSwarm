# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Serialize binding changes and automatic writes; fence superseded workers."""

from __future__ import annotations

import contextvars
import hashlib
import threading
import uuid
from functools import wraps
from urllib.parse import urlsplit, urlunsplit

from dataswarm.knowledge.engine.common import workspace_context

LOCK = threading.RLock()
_TARGETS: dict[str, tuple[str, str]] = {}
WORKER: contextvars.ContextVar[tuple[str, str] | None] = contextvars.ContextVar("knowledge_worker", default=None)
SOURCE_BINDING: contextvars.ContextVar[tuple[str, str, int, str] | None] = contextvars.ContextVar(
    "knowledge_source_binding", default=None)


def source_key(db_ref: str) -> str:
    """Opaque physical identity, independent of credentials and display redaction."""
    if not db_ref:
        return ""
    if db_ref.startswith("physical:"):
        return db_ref
    # Repository connection refs normally omit userinfo. Accept URI-shaped
    # inputs too, without making account/password changes a physical rebind.
    if db_ref.split(":", 1)[0] in {
        "mysql",
        "doris",
        "postgres",
        "postgresql",
        "hologres",
        "sqlserver",
        "mongodb",
        "redis",
        "hbase",
    }:
        uri = urlsplit(db_ref)
        db_ref = urlunsplit(
            (
                uri.scheme,
                uri.netloc.rsplit("@", 1)[-1],
                uri.path,
                uri.query,
                uri.fragment,
            )
        )
    normalized = workspace_context.normalize_db_ref(db_ref)
    return "physical:" + hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def select(workspace_id: str, key: str) -> str:
    with LOCK:
        old = _TARGETS.get(workspace_id)
        if old is None or old[0] != key:
            _TARGETS[workspace_id] = (key, uuid.uuid4().hex)
        return _TARGETS[workspace_id][1]


def current() -> bool:
    worker = WORKER.get()
    return worker is None or is_current(*worker)


def is_current(workspace_id: str, generation: str) -> bool:
    return _TARGETS.get(workspace_id, (None, None))[1] == generation


def target_matches(workspace_id: str, key: str) -> bool:
    return workspace_id not in _TARGETS or _TARGETS[workspace_id][0] == key


class Superseded(RuntimeError):
    """The workspace was rebound while an automatic operation was in flight."""


def check() -> None:
    if not current():
        raise Superseded("knowledge task superseded by a workspace binding change")
    binding = SOURCE_BINDING.get()
    if binding is None:
        return
    workspace_id, source_id, generation, physical_key = binding
    from ..datasource import store as source_store

    row = source_store.find_local_source(source_id, workspace_id=workspace_id)
    if not row or int(row.get("binding_generation") or 1) != generation or row.get("physical_key") != physical_key:
        raise Superseded("knowledge task source generation changed")


def serialized(function):
    @wraps(function)
    def wrapped(*args, **kwargs):
        with LOCK:
            return function(*args, **kwargs)

    return wrapped
