# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""后台知识抽取任务：提交即返回，守护线程串行执行，状态写回文档 payload。

文档上传后处于「未抽取」；用户在文档管理里勾选多份提交抽取，HTTP 请求只做
入队并立即返回，避免一次 LLM 蒸馏（分钟级）把页面卡在 loading。状态机：

    （未抽取，无 status） → queued → running → complete / partial / failed

ContextVar 不会传播到新线程，worker 每次取任务都按提交时记录的 workspace_id
重新 ``set_current``；同一文档重复提交由内存去重表拦截（进程内单 worker 串行，
不会出现同文档并发写 payload）。
"""
from __future__ import annotations

import queue
import threading

from dataswarm.knowledge.engine.common import workspace_context

from . import documents
from .extraction_admission import AdmissionRequired, admit, estimate

_QUEUE: queue.Queue[tuple[str, str, str]] = queue.Queue()
_PENDING: set[tuple[str, str]] = set()
_LOCK = threading.Lock()
_WORKER: threading.Thread | None = None
_WORKER_LOCK = threading.Lock()


def _set_status(version_id: str, status: str, error: str = "") -> None:
    """把抽取状态写回文档 payload（worker 线程内调用，workspace 已设置）。"""
    document = documents.get_document(version_id)
    if not document:
        return
    extraction = document.setdefault("extraction", {})
    extraction["status"] = status
    if error:
        extraction["error"] = error
    else:
        extraction.pop("error", None)
    documents._save_extraction(document)


def _loop() -> None:
    while True:
        workspace_id, version_id, confirmation = _QUEUE.get()
        token = None
        try:
            token = workspace_context.set_current(workspace_id or None)
            _set_status(version_id, "running")
            documents.extract_candidates(version_id, estimate_fingerprint=confirmation)
        except Exception as exc:  # noqa: BLE001 — 后台任务必须吞掉异常并落状态
            try:
                error = (f"抽取范围或配置已变化，预计 {exc.result['estimated_batches']} 批，请重新提交确认或拆分文档"
                         if isinstance(exc, AdmissionRequired) else f"{type(exc).__name__}: {exc}")
                _set_status(version_id, "failed", error=error)
            except Exception:  # noqa: BLE001 — 文档可能已被删除
                pass
        finally:
            if token is not None:
                workspace_context.reset(token)
            with _LOCK:
                _PENDING.discard((workspace_id, version_id))
            _QUEUE.task_done()


def _ensure_worker() -> None:
    global _WORKER
    if _WORKER is not None and _WORKER.is_alive():
        return
    with _WORKER_LOCK:
        if _WORKER is not None and _WORKER.is_alive():
            return
        _WORKER = threading.Thread(target=_loop, name="knowledge-extraction", daemon=True)
        _WORKER.start()


def is_pending(workspace_id: str, version_id: str) -> bool:
    """该文档是否仍有排队/执行中的后台抽取任务（用于识别重启后的残留状态）。"""
    with _LOCK:
        return (workspace_id, version_id) in _PENDING


def submit_extraction(version_ids: list[str], *, workspace_id: str = "", estimate_fingerprint: str = "") -> dict:
    """提交后台抽取。

    Args:
        version_ids: 文档版本 id 列表（去重后按顺序入队）。
        workspace_id: 提交时的工作空间；缺省取当前请求上下文。

    Returns:
        {queued: [version_id...], skipped: [{version_id, reason}...]}；
        reason ∈ not_found / already_running。
    """
    workspace = workspace_id or workspace_context.current_workspace().workspace_id or "default"
    if workspace_id and workspace_id != documents.store._workspace():
        raise ValueError("workspace does not match current request")
    queued: list[str] = []
    skipped: list[dict] = []
    pending = []
    for version_id in dict.fromkeys(str(v) for v in version_ids if str(v).strip()):
        document = documents.get_document(version_id)
        if document is None:
            skipped.append({"version_id": version_id, "reason": "not_found"})
            continue
        key = (workspace, version_id)
        with _LOCK:
            if key in _PENDING:
                skipped.append({"version_id": version_id, "reason": "already_running"})
                continue
        pending.append(document)
    admission = admit(pending, estimate_fingerprint)
    for document in pending:
        version_id = document["version_id"]
        key = (workspace, version_id)
        if not any(d["version_id"] == version_id and d["estimated_batches"] for d in admission["documents"]):
            skipped.append({"version_id": version_id, "reason": "already_complete"})
            continue
        with _LOCK:
            if key in _PENDING:
                skipped.append({"version_id": version_id, "reason": "already_running"})
                continue
            _PENDING.add(key)
        _set_status(version_id, "queued")
        # An accepted combined submission grants each exact document estimate;
        # execution revalidates that document's configuration and checkpoint.
        confirmation = estimate([document])["estimate_fingerprint"]
        _QUEUE.put((workspace, version_id, confirmation))
        queued.append(version_id)
    if queued:
        _ensure_worker()
    return {"queued": queued, "skipped": skipped}
