# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Retry worker for persisted Release Binding updates."""
from __future__ import annotations

import logging

from . import binding_store

logger = logging.getLogger(__name__)


def tick(workspace_id: str, *, limit: int = 10) -> int:
    processed = 0
    for job in binding_store.due_jobs(workspace_id, limit=limit):
        job_id = str(job["job_id"])
        try:
            binding_store.retry_invalidation(workspace_id, job)
        except Exception as exc:  # noqa: BLE001 - retain retry state for the next tick
            logger.warning("[release-binding] retry failed job=%s error=%s", job_id, type(exc).__name__)
            binding_store.mark_job(job_id, "retry", error=f"{type(exc).__name__}: {exc}")
        processed += 1
    return processed
