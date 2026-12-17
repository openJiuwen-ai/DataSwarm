# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Expose the installed worker extension only inside the current analysis tool event."""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

_ops: ContextVar[Any] = ContextVar("analysis_extension_ops", default=None)


@contextmanager
def bind_worker_ops(ops: Any, batch_type: type, *, structured_jobs: bool = False) -> Any:
    """Keep plugin routing out of model-supplied arguments."""
    if not structured_jobs:
        # Installed 1.0 plugins expect pre-rendered jobs and use start() for dependent tasks too.
        from dataswarm.extension.analysis_worker.worker_context import legacy_batch

        batch_type = legacy_batch(batch_type)
    token = _ops.set((ops, batch_type))
    try:
        yield
    finally:
        _ops.reset(token)


def current_ops(session_id: str) -> Any:
    """Return ops only for a matching parent tool invocation."""
    binding = _ops.get()
    if not binding:
        return None
    ops, _ = binding
    if ops and ops.session_context and ops.session_context.session_id == session_id:
        return binding
    return None
