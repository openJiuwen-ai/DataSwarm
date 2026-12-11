# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Own in-flight workers across parent tool calls, returning completed work early."""
from __future__ import annotations

from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from contextvars import copy_context
from threading import Lock
from typing import Callable


class WorkerBatch:
    """Keep executor ownership until every submitted worker has returned."""

    def __init__(self) -> None:
        self._lock = Lock()
        self._pool: ThreadPoolExecutor | None = None
        self._pending: dict[Future, str] = {}
        self._analysis_id = ""

    def contains(self, analysis_id: str, task_id: str = "") -> bool:
        """Include finished-but-uncollected futures to avoid restarting their task."""
        with self._lock:
            return self._analysis_id == analysis_id and bool(self._pending) and (
                not task_id or task_id in self._pending.values())

    def submit(self, analysis_id: str, tasks: list[dict], concurrency: int, run: Callable[[dict], dict]) -> None:
        """Submit leases with copied workspace context, without duplicating an owner."""
        with self._lock:
            if self._pending and self._analysis_id != analysis_id:
                raise RuntimeError("collect existing analysis workers before starting another analysis")
            if not tasks:
                return
            self._analysis_id = analysis_id
            if self._pool is None:
                self._pool = ThreadPoolExecutor(max_workers=concurrency, thread_name_prefix="analysis-fetch")
            for item in tasks:
                task_id = item["task"]["task_id"]
                if task_id in self._pending.values():
                    continue
                context = copy_context()
                future = self._pool.submit(context.run, run, {
                    "analysis_id": analysis_id, "task_id": task_id, "lease": item["lease"]})
                self._pending[future] = task_id

    def collect(self, analysis_id: str, *, timeout: float = 60) -> dict:
        """Return the first available completed group; keep slower workers alive."""
        with self._lock:
            futures = list(self._pending) if self._analysis_id == analysis_id else []
        if futures and not any(f.done() for f in futures):
            wait(futures, timeout=max(0, timeout), return_when=FIRST_COMPLETED)
        with self._lock:
            done = [f for f in futures if f.done() and f in self._pending]
            pairs = [(self._pending.pop(f), f) for f in done]
            remaining = sorted(self._pending.values())
            if not self._pending and self._pool is not None:
                self._pool.shutdown(wait=False)
                self._pool = None
        results = []
        for task_id, future in pairs:
            try:
                result = future.result()
            except Exception as exc:
                result = {"ok": False, "status": "resume_task", "reason": "worker_error",
                          "detail": type(exc).__name__}
            results.append({"task_id": task_id, **result})
        return {"fetch_results": results, "pending_task_ids": remaining}
