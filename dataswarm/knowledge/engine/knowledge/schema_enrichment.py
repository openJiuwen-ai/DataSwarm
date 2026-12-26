# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""知识派生后台任务：schema 正则派生（L1）+ LLM 深化（L2），带超时与状态跟踪。

绑定业务库即触发；数据源列表经 ``derivation_status`` 展示进度（派生中
x/y、N 条候选 / 已深化 M、失败或超时可重试）。

普通文本列不建 L1 占位：L2 从实时表结构筛出候选列交给模型，模型给出定义
才创建候选；提示词超字符预算时按列拆成多批调用，不丢弃列。

治理不变量：深化只改写「未被人工碰过」的候选（status=candidate 且
revision==1 且未深化过）。已评审 / 已编辑 / 已发布的候选绝不被覆盖。

超时：``KNOWLEDGE_SCHEMA_ENRICH_TIMEOUT_S``（默认 600 秒）为任务级
deadline（表间检查，到达后不再启动新表），``KNOWLEDGE_SCHEMA_TABLE_TIMEOUT_S``
（默认 120 秒）为单表单次等待的硬预算。超时保留已完成部分——深化幂等
（source.enriched 标记），重试自动从断点续跑。

单表超时用显式创建的 ``ThreadPoolExecutor(max_workers=1)`` +
``future.result(timeout=budget)`` 实现抢占：超时表记失败后立即继续下一张
表，挂起线程靠客户端超时收敛（``shutdown(wait=False)``，不 join 等待）。

状态：全部成功 complete；部分表失败 partial；全部失败 failed；任务级超时
timeout；取消 cancelled；连续同类持久错误触发熔断 failed。``failed_tables``
保留表名 + 分类原因。状态每变一次同步写入元库（``derivation_job_store``），
进程重启后读回最后状态；重启前未跑完的任务读回时记为 failed 并注明已中断。

重试（RH2）：瞬时错误（超时 / 连接 / 429 / 5xx）按
``KNOWLEDGE_SCHEMA_RETRY_MAX_ATTEMPTS``（默认 3）重试，退避
``min(CAP, BASE * 2**(n-1)) * (0.5 + random())``（``KNOWLEDGE_SCHEMA_RETRY_BASE_S``
默认 1s / ``_CAP_S`` 默认 30s）；瞬时重试与既有格式反馈重试共享
``KNOWLEDGE_SCHEMA_TABLE_MAX_CALLS``（默认 4）。每次重试前检查剩余单表
预算，不足即失败（reason=timeout）；退避等待计入预算。

熔断（RH2）：连续 ``KNOWLEDGE_SCHEMA_BREAKER_THRESHOLD``（默认 5）张表同类
持久错误（权限/连接等，输出格式类除外）提前终止，状态 failed。

取消：``cancel`` 置 cooperative 标志，逐表检查生效（正在深化的表跑完
后停止）；语义同超时——已完成部分保留，重试从断点续跑。
"""

from __future__ import annotations

import copy
import json
import logging
import os
import random
import threading
import time
import contextvars
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from concurrent.futures import TimeoutError as FutureTimeoutError
from typing import Any

from pydantic import BaseModel, Field

from dataswarm.knowledge.engine.common import timeutil

from . import derivation_job_store
from . import store
from . import lifecycle

logger = logging.getLogger(__name__)


class EnrichedColumn(BaseModel):
    column: str
    definition: str = ""
    zh_name: str = ""
    synonyms: list[str] = Field(default_factory=list)
    metric_hint: str = ""


class EnrichmentResult(BaseModel):
    columns: list[EnrichedColumn]


_JOBS: dict[str, dict] = {}
_LOCK = threading.Lock()
# 串行化落盘：快照在这把锁内取，最后一次写入的总是最新状态
_PERSIST_LOCK = threading.Lock()
_ACTIVE_SOURCE: contextvars.ContextVar[str] = contextvars.ContextVar("knowledge_source_id", default="")
# 任务内表结构反射缓存（表名 → 原始列定义）；L1 派生、L2 发现与深化共用，避免重复反射
_SCHEMA_CACHE: contextvars.ContextVar[dict[str, list[dict]] | None] = contextvars.ContextVar(
    "knowledge_schema_columns_cache", default=None
)


def _job_key(workspace_id: str, source_id: str) -> str:
    return f"{workspace_id}\0{source_id}" if source_id else workspace_id


def _now_iso() -> str:
    return timeutil.now_iso()


def _persist(workspace_id: str, source_id: str) -> None:
    """把任务当前状态写进元库；数据库读写在 ``_LOCK`` 之外做，不阻塞状态查询。"""
    with _PERSIST_LOCK:
        with _LOCK:
            job = _JOBS.get(_job_key(workspace_id, source_id))
            snapshot = dict(job) if job else None
        if snapshot is not None:
            derivation_job_store.save(workspace_id, source_id, snapshot)


def _update(workspace_id: str, **fields: Any) -> None:
    source_id = _ACTIVE_SOURCE.get()
    with lifecycle.LOCK, _LOCK:
        if not lifecycle.current():
            return
        job = _JOBS.setdefault(
            _job_key(workspace_id, source_id),
            {
                "status": "idle",
                "phase": "",
                "tables_done": 0,
                "tables_total": 0,
                "failed_tables": [],
                "verdict_failed": [],
                "error": "",
                "started_at": "",
                "finished_at": "",
                "cancel_requested": False,
            },
        )
        job.update(fields)
    _persist(workspace_id, source_id)


def job_status(workspace_id: str, source_id: str = "") -> dict | None:
    """当前任务快照；本进程没有该任务时读回元库里的最后状态（都没有返回 None）。"""
    fenced = False
    with lifecycle.LOCK, _LOCK:
        job = _JOBS.get(_job_key(workspace_id, source_id))
        if (
            job
            and job.get("generation")
            and job.get("status") in {"queued", "running"}
            and not lifecycle.is_current(_job_key(workspace_id, job.get("source_id", "")), job["generation"])
        ):
            job.update(
                status="cancelled",
                error="数据源绑定已变更，旧派生任务已停止",
                finished_at=_now_iso(),
            )
            fenced = True
        snapshot = dict(job) if job else None
    if snapshot is None:
        return derivation_job_store.load(workspace_id, source_id)
    if fenced:
        _persist(workspace_id, str(snapshot.get("source_id", source_id)))
    return snapshot


def derivation_status(workspace_id: str, source_id: str = "") -> dict:
    """数据源列表用的合并视图：任务状态 + 候选/深化计数（都以元库为准，重启不丢）。

    任务状态在 ``dw_knowledge_derivation_jobs`` 有持久副本，重启后仍显示上次的
    结果和失败原因；重启前没跑完的任务显示为失败（已中断），可重试。计数从知识库读。
    """
    from dataswarm.knowledge.engine.common import workspace_context

    status: dict[str, Any] = {
        "status": "idle",
        "phase": "",
        "tables_done": 0,
        "tables_total": 0,
        "failed_tables": [],
        "verdict_failed": [],
        "error": "",
        "candidates": 0,
        "enriched": 0,
        "started_at": "",
        "finished_at": "",
        "cancel_requested": False,
    }
    job = job_status(workspace_id, source_id)
    if job and (not source_id or job.get("source_id") == source_id):
        status.update(
            {
                key: job.get(key, status[key])
                for key in (
                    "status",
                    "phase",
                    "tables_done",
                    "tables_total",
                    "failed_tables",
                    "verdict_failed",
                    "error",
                    "started_at",
                    "finished_at",
                    "cancel_requested",
                )
            }
        )
    token = None
    try:
        token = workspace_context.set_current(workspace_id or None)
        for asset in store.list_assets():
            source = asset.get("source") or {}
            if source.get("origin") != "schema_auto":
                continue
            if source_id and source_id not in ((asset.get("scope") or {}).get("source_ids") or []):
                continue
            status["candidates"] += 1
            if source.get("enriched"):
                status["enriched"] += 1
    except Exception:  # noqa: BLE001 — 计数失败不影响列表
        pass
    finally:
        if token is not None:
            workspace_context.reset(token)
    return status


def timeout_seconds() -> int:
    """任务级 deadline；非法值回退 600，<=0 视为禁用并回退 600。"""
    try:
        return max(1, int(os.environ.get("KNOWLEDGE_SCHEMA_ENRICH_TIMEOUT_S", "600")))
    except (TypeError, ValueError):
        return 600


def table_timeout_seconds() -> float:
    """单表深化预算（秒）；非法值或 <=0 回退 120。

    允许小数以支持短预算场景（如 0.1s 的抢占验证）；生产默认 120s。
    """
    try:
        value = float(os.environ.get("KNOWLEDGE_SCHEMA_TABLE_TIMEOUT_S", "120"))
    except (TypeError, ValueError):
        return 120.0
    return value if value > 0 else 120.0


def table_max_calls() -> int:
    """单批 LLM 调用额度上限（瞬时重试与格式反馈重试共享）；多批表按批调用，总耗时受单表预算约束。非法值回退 4。"""
    try:
        return max(1, int(os.environ.get("KNOWLEDGE_SCHEMA_TABLE_MAX_CALLS", "4")))
    except (TypeError, ValueError):
        return 4


def remaining_budget(deadline: float) -> float:
    """距任务 deadline 的剩余秒数（可为负）；<=0 即任务级超时，不再启动新表。"""
    return deadline - time.monotonic()


def retry_base_seconds() -> float:
    """指数退避基数（秒）；非法值回退 1。"""
    try:
        value = float(os.environ.get("KNOWLEDGE_SCHEMA_RETRY_BASE_S", "1"))
    except (TypeError, ValueError):
        return 1.0
    return value if value > 0 else 1.0


def retry_cap_seconds() -> float:
    """指数退避上限（秒）；非法值回退 30。"""
    try:
        value = float(os.environ.get("KNOWLEDGE_SCHEMA_RETRY_CAP_S", "30"))
    except (TypeError, ValueError):
        return 30.0
    return value if value > 0 else 30.0


def retry_max_attempts() -> int:
    """单表瞬时重试总尝试次数（含首次）；非法值回退 3。"""
    try:
        return max(1, int(os.environ.get("KNOWLEDGE_SCHEMA_RETRY_MAX_ATTEMPTS", "3")))
    except (TypeError, ValueError):
        return 3


def breaker_threshold() -> int:
    """连续同类持久错误熔断阈值（表数）；非法值回退 5。"""
    try:
        return max(1, int(os.environ.get("KNOWLEDGE_SCHEMA_BREAKER_THRESHOLD", "5")))
    except (TypeError, ValueError):
        return 5


def enrich_parallelism() -> int:
    """表级 worker 并发度；默认 1（串行），非法值回退 1。"""
    try:
        return max(1, int(os.environ.get("KNOWLEDGE_SCHEMA_ENRICH_PARALLELISM", "1")))
    except (TypeError, ValueError):
        return 1


def prompt_max_chars() -> int:
    """深化提示词字符预算；默认 12000，非法或 <=0 回退 12000。"""
    try:
        value = int(os.environ.get("KNOWLEDGE_SCHEMA_PROMPT_MAX_CHARS", "12000"))
    except (TypeError, ValueError):
        return 12000
    return value if value > 0 else 12000


def submit(workspace_id: str, *, db_ref: str = "", source_id: str = "") -> dict:
    """提交知识派生任务；同源任务去重，换源后新任务替代旧任务。

    Args:
        workspace_id: 目标工作空间。
        db_ref: 可选连接一致性检查，不作为源选择器。
        source_id: 当前工作空间的必需数据源身份。

    Returns:
        {status: queued|already_running|superseded|not_applicable}。
    """
    from ..datasource.access import resolve_source
    from dataswarm.knowledge.engine.common import workspace_context

    # 先校验工作空间，再按 source_id 解析其注册源；多源空间不再有默认业务库绑定。
    workspace_context.resolve(workspace_id)
    registered = resolve_source(source_id, db_ref, workspace_id).row
    db_ref = str(registered["db_ref"])
    binding_generation = int(registered.get("binding_generation") or 1)
    physical_key = str(registered.get("physical_key") or lifecycle.source_key(db_ref))
    with lifecycle.LOCK:
        key = lifecycle.source_key(db_ref)
        job_key = _job_key(workspace_id, source_id)
        generation = lifecycle.select(job_key, key)
        with _LOCK:
            job = _JOBS.get(job_key) or _JOBS.get(workspace_id)
            if job and job.get("status") in {"queued", "running"} and job.get("generation") == generation:
                return {"status": "already_running"}
            _JOBS[job_key] = {
                "source_id": source_id,
                "status": "queued",
                "phase": "",
                "tables_done": 0,
                "tables_total": 0,
                "failed_tables": [],
                "error": "",
                "started_at": "",
                "finished_at": "",
                "cancel_requested": False,
                "generation": generation,
            }
            _JOBS[workspace_id] = _JOBS[job_key]
    _persist(workspace_id, source_id)
    threading.Thread(
        target=_run,
        args=(workspace_id, db_ref, source_id, generation, binding_generation, physical_key),
        name="knowledge-derive",
        daemon=True,
    ).start()
    return {"status": "queued"}


def cancel(workspace_id: str, source_id: str = "") -> dict:
    """请求取消运行中的知识派生任务（cooperative：当前表完成后停止）。

    与超时同语义——已完成部分保留（深化幂等），重试从断点续跑。

    Args:
        workspace_id: 目标工作空间。

    Returns:
        {status: cancelling}（已标记，等当前表跑完）或 {status: not_running}。
    """
    with _LOCK:
        job = _JOBS.get(_job_key(workspace_id, source_id))
        if source_id and job and job.get("source_id") != source_id:
            return {"status": "not_running"}
        if not job or job.get("status") not in {"queued", "running"}:
            return {"status": "not_running"}
        job["cancel_requested"] = True
        return {"status": "cancelling"}


def _cancel_requested(workspace_id: str) -> bool:
    with _LOCK:
        return bool(_JOBS.get(_job_key(workspace_id, _ACTIVE_SOURCE.get()), {}).get("cancel_requested"))


def _run(workspace_id: str, db_ref: str, source_id: str, generation: str,
         binding_generation: int = 1, physical_key: str = "") -> None:
    from dataswarm.knowledge.engine.common import workspace_context

    token = None
    worker_token = lifecycle.WORKER.set((_job_key(workspace_id, source_id), generation))
    binding_token = lifecycle.SOURCE_BINDING.set(
        (workspace_id, source_id, binding_generation, physical_key or lifecycle.source_key(db_ref)))
    source_token = _ACTIVE_SOURCE.set(source_id)
    try:
        token = workspace_context.set_current(workspace_id or None)
        lifecycle.check()
        _run_inner(workspace_id, db_ref, source_id)
    except lifecycle.Superseded:
        pass  # The replacement worker owns the current job status.
    except Exception as exc:  # noqa: BLE001 — 任务级失败落状态，不冒泡到绑定
        _update(
            workspace_id,
            status="failed",
            error=_public_error(exc),
            finished_at=_now_iso(),
        )
        logger.warning("知识派生任务失败: %s", _public_error(exc))
    finally:
        lifecycle.SOURCE_BINDING.reset(binding_token)
        _ACTIVE_SOURCE.reset(source_token)
        lifecycle.WORKER.reset(worker_token)
        if token is not None:
            workspace_context.reset(token)


_FAILURE_REASONS = {
    "timeout": "timeout：操作超时，请检查连接或稍后重试",
    "permission_denied": "permission_denied：请检查数据源权限和认证配置",
    "connection_failed": "connection_failed：请检查数据源连接",
    "invalid_output": "invalid_output：数据或模型输出格式无效",
    "operation_failed": "operation_failed：派生失败，请核对数据源和模型配置",
}

# 瞬时错误标记（R2）：超时/连接/429/5xx 可重试；权限与输出格式不重试
_TRANSIENT_MARKERS = (
    "timeout",
    "timed out",
    "connection",
    "connect",
    "network",
    "429",
    "rate limit",
    "too many requests",
    "500",
    "502",
    "503",
    "504",
    "server error",
    "unavailable",
    "overloaded",
)


def _failure_category(exc: Exception) -> str:
    """失败分类标签（稳定枚举，不含驱动/模型原文）。"""
    if getattr(exc, "code", "") in {"invalid_output", "empty_output"}:
        return "invalid_output"
    message = str(exc).lower()
    if isinstance(exc, TimeoutError) or "timeout" in message or "timed out" in message:
        return "timeout"
    if isinstance(exc, PermissionError) or any(
        word in message for word in ("permission", "denied", "authentication")
    ):
        return "permission_denied"
    if isinstance(exc, ConnectionError) or any(word in message for word in ("connection", "connect", "network")):
        return "connection_failed"
    if isinstance(exc, (ValueError, TypeError)):
        return "invalid_output"
    return "operation_failed"


def _public_error(exc: Exception) -> str:
    """Expose a stable failure category without arbitrary driver/model text."""
    return f"{type(exc).__name__}: {_FAILURE_REASONS[_failure_category(exc)]}"


def _is_transient(exc: Exception) -> bool:
    """是否瞬时错误（可重试）：超时 / 连接 / 429 / 5xx，权限与格式错误除外。"""
    if isinstance(exc, (TimeoutError, ConnectionError)):
        return True
    if _failure_category(exc) in {"permission_denied", "invalid_output"}:
        return False
    message = str(exc).lower()
    return any(marker in message for marker in _TRANSIENT_MARKERS)


def _backoff_delay(attempt: int) -> float:
    """第 ``attempt`` 次失败后的退避：min(cap, base*2**(n-1)) * (0.5+random)。"""
    raw = min(retry_cap_seconds(), retry_base_seconds() * (2 ** max(0, attempt - 1)))
    return raw * (0.5 + random.random())


def _attempt_call_allowance(attempt: int, attempts: int, max_calls: int) -> int:
    """把单表总调用上限均分到各次瞬时尝试（两层重试共享预算）。

    每次尝试交给 provider 的 ``max_retries`` 即该尝试可用的格式反馈重试
    额度；各次额度之和 <= ``max_calls``，避免「瞬时重试 × 格式重试」叠乘。
    """
    base, extra = divmod(max_calls, max(1, attempts))
    share = max(1, base + (1 if attempt <= extra else 0))
    # 格式反馈层沿用既有上限 2 次；共享预算只做上限约束、不放宽
    return min(_DEFAULT_CALL_ALLOWANCE, share)


def _failed_display(failed: list[tuple[str, str]]) -> list[str]:
    """failed_tables 展示形态：表名 + 异常（截断），失败原因对用户可见。"""
    return [f"{table}: {message}"[:200] for table, message in failed]


_CLIENT_TIMEOUT_S = 300.0
_MIN_ATTEMPT_BUDGET_S = 1.0

# 单次尝试可用的 provider 调用额度（格式反馈重试与瞬时重试共享上限）
_CALL_ALLOWANCE = threading.local()
_DEFAULT_CALL_ALLOWANCE = 2


def _enrich_table_attempt(provider, db_ref: str, table: str, assets: list[dict], allowance: int) -> list[str]:
    """带调用额度的单表深化入口；额度经线程局部变量传给 ``_enrich_table``。"""
    _CALL_ALLOWANCE.value = allowance
    try:
        return _enrich_table(provider, db_ref, table, assets)
    finally:
        _CALL_ALLOWANCE.value = 0


def _shrink_client_timeout(provider, seconds: float) -> tuple[bool, float | None]:
    """把 provider 的单请求超时收缩到剩余预算；不支持的 provider 返回未修改。"""
    original = getattr(provider, "timeout_s", None)
    if not isinstance(original, (int, float)):
        return False, None
    try:
        provider.timeout_s = max(1.0, min(float(original), seconds))
    except (AttributeError, TypeError):
        return False, None
    return True, float(original)


def _restore_client_timeout(provider, original: float | None) -> None:
    if original is None:
        return
    try:
        provider.timeout_s = original
    except (AttributeError, TypeError):
        pass


def _enrich_table_with_budget(provider, db_ref: str, table: str, assets: list[dict], budget: float) -> list[str]:
    """在独立线程里跑单表深化，带瞬时重试/退避；单表总耗时受 ``budget`` 约束。

    每次尝试显式创建 executor 并 ``shutdown(wait=False)``：``with`` 退出时
    隐式 join 会把超时抢占退化成阻塞等待。挂起线程不会取消，靠 LLM 客户端
    超时自然收敛（深化幂等，超时表未落 enriched 标记，重试可续跑）。

    预算规则（R1）：每次尝试前检查剩余单表预算；瞬时失败后若剩余不足
    ``max(退避延迟, 1s)`` 不再重试；退避等待计入预算；单次等待与客户端
    超时都收缩到 min(剩余, 300s)。重试总次数与 provider 额度共享
    ``KNOWLEDGE_SCHEMA_TABLE_MAX_CALLS``。

    Args:
        provider: 已构建的 LLM provider。
        db_ref: 业务库指针。
        table: 物理表名。
        assets: 该表的候选 asset 列表。
        budget: 单表等待预算（秒）；任务级 deadline 在表间检查。

    Returns:
        深化实际应用了定义的候选 asset_id 列表。

    Raises:
        TimeoutError: 预算耗尽仍未完成（含 ``_enrich_table`` 自身抛超时）。
    """
    # 并行 worker 共享 provider：带可写 timeout_s 的 provider 复制一份再收缩，
    # 避免原地修改共享对象（真实 provider 的 completions 也随副本隔离）
    if isinstance(getattr(provider, "timeout_s", None), (int, float)):
        provider = copy.copy(provider)
    deadline = time.monotonic() + budget
    max_calls = table_max_calls()
    attempts = min(retry_max_attempts(), max_calls)
    for attempt in range(1, attempts + 1):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError(f"timeout: 单表深化超过 {budget:.1f}s 预算（{table}）")
        wait = min(remaining, _CLIENT_TIMEOUT_S)
        executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="knowledge-enrich")
        timeout_shrunk, original_timeout = _shrink_client_timeout(provider, wait)
        allowance = _attempt_call_allowance(attempt, attempts, max_calls)
        # ThreadPool 不继承 ContextVar：把工作空间/lifecycle 上下文带进 worker
        future = executor.submit(
            contextvars.copy_context().run,
            _enrich_table_attempt, provider, db_ref, table, assets, allowance,
        )
        try:
            return future.result(timeout=wait)
        except lifecycle.Superseded:
            raise
        except FutureTimeoutError as exc:
            if future.done():
                failure: Exception = exc  # 表内真实超时（如采样超时），按瞬时错误重试
            else:
                failure = TimeoutError(f"timeout: 单表深化超过 {budget:.1f}s 预算（{table}）")
                failure.__cause__ = exc
        except Exception as exc:  # noqa: BLE001 — 分类后决定是否重试
            failure = exc
        finally:
            executor.shutdown(wait=False)
            if timeout_shrunk:
                _restore_client_timeout(provider, original_timeout)
        if attempt >= attempts or not _is_transient(failure):
            raise failure
        delay = _backoff_delay(attempt)
        if deadline - time.monotonic() <= max(delay, _MIN_ATTEMPT_BUDGET_S):
            raise TimeoutError(f"timeout: 剩余单表预算不足以重试（{table}）") from failure
        logger.info(
            "知识深化瞬时失败重试: %s 第 %d/%d 次，%.2fs 后重试（%s）",
            table,
            attempt,
            attempts,
            delay,
            type(failure).__name__,
        )
        time.sleep(delay)
    raise TimeoutError(f"timeout: 单表深化重试耗尽（{table}）")  # pragma: no cover — 循环内必返回/抛出


_CLAIM_LOST = object()


def _physical_table(group_key: str, assets: list[dict]) -> str:
    """领取身份：候选的物理表 ``source.schema.table``（不是 ``_pending_tables`` 的 group key）。"""
    for asset in assets:
        table = str(((asset.get("source") or {}).get("schema") or {}).get("table") or "")
        if table:
            return table
    return group_key


def _enrich_claimed(
    claimed: set[str],
    claim_lock: threading.Lock,
    provider,
    db_ref: str,
    physical_table: str,
    group_key: str,
    assets: list[dict],
    budget: float,
):
    """worker 入口：开始一张表前原子领取；未领取到返回 ``_CLAIM_LOST``。

    领取身份是物理表而不是 group key——快照副本（同一物理表挂在两个 group
    下）只会发生一次 LLM 调用（NFR-T11b）。领取后无论成功/失败/超时都保留
    在集合里（单任务内不重复派发）。
    """
    with claim_lock:
        if physical_table in claimed:
            return _CLAIM_LOST
        claimed.add(physical_table)
    table = physical_table or group_key
    return _enrich_table_with_budget(provider, db_ref, table, assets, budget)


def _run_inner(workspace_id: str, db_ref: str, source_id: str) -> None:
    """任务入口：建立任务内表结构反射缓存，并在执行结束后恢复上下文。"""
    schema_cache: dict[str, list[dict]] = {}
    token = _SCHEMA_CACHE.set(schema_cache)
    try:
        _run_job(workspace_id, db_ref, source_id, schema_cache)
    finally:
        _SCHEMA_CACHE.reset(token)


def _run_job(
    workspace_id: str,
    db_ref: str,
    source_id: str,
    schema_cache: dict[str, list[dict]],
) -> None:
    ref = db_ref
    lifecycle.check()
    _update(
        workspace_id,
        status="running",
        phase="derive",
        started_at=_now_iso(),
        tables_done=0,
        tables_total=0,
        failed_tables=[],
        verdict_failed=[],
        error="",
    )
    # L1：正则派生（瞬时、幂等——新表补齐，已有指纹跳过）；表级实体候选跟随数据源开关
    from .schema_candidates import derive_candidates

    flags = _source_flags(workspace_id, ref, source_id)
    derive_candidates(
        ref,
        source_id=source_id,
        table_entities=flags.get("derive_entities", True),
        schema_cache=schema_cache,
    )
    lifecycle.check()
    # L2：LLM 深化（蒸馏通道；只碰未被人工动过的候选）
    from .extraction_llm import build_default_provider

    provider = build_default_provider()

    # 深化开关关：只保留 L1 正则派生，候选保留「疑似…」原文案留人工评审（不调 LLM）
    auto_publish = flags["auto_publish"]
    deadline = time.monotonic() + timeout_seconds()
    groups = (
        _pending_tables(
            lifecycle.source_key(ref),
            ref,
            deadline=deadline,
            stop=lambda: _cancel_requested(workspace_id),
            schema_cache=schema_cache,
        )
        if flags["auto_enrich"]
        else {}
    )
    _update(workspace_id, phase="enrich", tables_total=len(groups), tables_done=0)
    table_budget = table_timeout_seconds()
    breaker_limit = breaker_threshold()
    workers = min(enrich_parallelism(), max(1, len(groups)))
    failed: list[tuple[str, str]] = []
    verdict_failed: list[tuple[str, str]] = []
    consecutive_category = ""
    consecutive_count = 0
    claimed: set[str] = set()
    claim_lock = threading.Lock()
    stopped = ""
    if _cancel_requested(workspace_id):
        stopped = "cancelled"
    elif remaining_budget(deadline) <= 0:
        stopped = "timeout"
    processed = 0
    pending = iter(groups.items())
    in_flight: dict[Any, tuple[str, list[dict]]] = {}
    executor = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="knowledge-enrich-job")
    try:
        while True:
            # 提交阶段：任务 deadline / 取消在「表间」检查（软预算，不抢占在跑的表）
            while not stopped and len(in_flight) < workers:
                try:
                    group_key, assets = next(pending)
                except StopIteration:
                    break
                lifecycle.check()
                if _cancel_requested(workspace_id):
                    stopped = "cancelled"
                    break
                if remaining_budget(deadline) <= 0:
                    stopped = "timeout"
                    break
                physical = _physical_table(group_key, assets)
                future = executor.submit(
                    contextvars.copy_context().run,
                    _enrich_claimed,
                    claimed,
                    claim_lock,
                    provider,
                    ref,
                    physical,
                    group_key,
                    assets,
                    table_budget,
                )
                in_flight[future] = (group_key, assets)
            if not in_flight:
                break
            completed, _ = wait(in_flight, return_when=FIRST_COMPLETED)
            for future in completed:
                group_key, assets = in_flight.pop(future)
                try:
                    applied = future.result()
                except lifecycle.Superseded:
                    raise
                except Exception as exc:  # noqa: BLE001 — 单表失败隔离，不中断整体
                    table = _physical_table(group_key, assets) or group_key
                    failure = _public_error(exc)
                    failed.append((table, failure))
                    processed += 1
                    logger.warning("知识深化单表失败: %s (%s)", table, failure)
                    _update(workspace_id, tables_done=processed, failed_tables=_failed_display(failed))
                    # 熔断（R7）：连续同类持久错误提前终止；输出格式类不计入
                    category = _failure_category(exc)
                    if category != "invalid_output":
                        if category == consecutive_category:
                            consecutive_count += 1
                        else:
                            consecutive_category, consecutive_count = category, 1
                        if consecutive_count >= breaker_limit:
                            _update(
                                workspace_id,
                                status="failed",
                                tables_done=processed,
                                error=(
                                    f"连续 {consecutive_count} 张表出现 {category}，疑似凭证/连接问题，"
                                    "已熔断，请检查数据源配置后重试"
                                ),
                                failed_tables=_failed_display(failed),
                                finished_at=_now_iso(),
                            )
                            logger.warning("知识深化熔断: 连续 %d 张表出现 %s", consecutive_count, category)
                            stopped = "breaker"
                            break
                    continue
                if applied is _CLAIM_LOST:
                    continue  # 快照重复：物理表已被领取，跳过且不计进度
                processed += 1
                consecutive_category, consecutive_count = "", 0
                # 自动发布只消费本表深化成功的候选；开关关闭或无 applied 时零开销
                if auto_publish and applied:
                    verdict_failed.extend(_auto_publish(applied))
                _update(
                    workspace_id,
                    tables_done=processed,
                    failed_tables=_failed_display(failed),
                    verdict_failed=_failed_display(verdict_failed),
                )
            if stopped == "breaker":
                break
    finally:
        executor.shutdown(wait=False, cancel_futures=True)
    if stopped == "breaker":
        return  # 状态已在熔断点写入
    if stopped == "cancelled":
        _update(
            workspace_id,
            status="cancelled",
            error=f"深化已取消（完成 {processed}/{len(groups)} 张表），已完成部分保留，可重试续跑",
            failed_tables=_failed_display(failed),
            verdict_failed=_failed_display(verdict_failed),
            finished_at=_now_iso(),
        )
        return
    if stopped == "timeout":
        _update(
            workspace_id,
            status="timeout",
            error=f"深化超过 {timeout_seconds()}s 未完成（{processed}/{len(groups)} 张表），可重试续跑",
            failed_tables=_failed_display(failed),
            verdict_failed=_failed_display(verdict_failed),
            finished_at=_now_iso(),
        )
        return
    # 收尾补判定：进程重启等打断自动发布循环时，已深化候选会停在「无判定、无原因」
    # 的孤儿状态，且 enriched 标记使后续重跑不再覆盖它们。任务正常收尾时扫一遍孤儿
    # 补齐判定（预算超时/取消/熔断路径不扫——下次任务收尾时继续自愈）。
    if auto_publish:
        orphans = _orphan_candidates()
        if orphans:
            _update(workspace_id, phase="reverify")
            verdict_failed.extend(_auto_publish(orphans))
            # 同一候选可能在表内循环与收尾补判定各失败一次：上报去重，状态里不重复计数
            verdict_failed = list(dict.fromkeys(verdict_failed))
    if groups and len(failed) == len(groups):
        _update(
            workspace_id,
            status="failed",
            error=f"所有表深化失败：{', '.join(table for table, _ in failed[:3])}",
            failed_tables=_failed_display(failed),
            verdict_failed=_failed_display(verdict_failed),
            finished_at=_now_iso(),
        )
    elif failed:
        _update(
            workspace_id,
            status="partial",
            error=f"部分表深化失败（{len(failed)}/{len(groups)} 张），已完成部分保留，可重试续跑",
            failed_tables=_failed_display(failed),
            verdict_failed=_failed_display(verdict_failed),
            finished_at=_now_iso(),
        )
    else:
        _update(
            workspace_id,
            status="complete",
            error="",
            failed_tables=_failed_display(failed),
            verdict_failed=_failed_display(verdict_failed),
            finished_at=_now_iso(),
        )


def _reflect_raw_columns(
    db_ref: str,
    table: str,
    *,
    cache: dict[str, list[dict]] | None = None,
) -> list[dict] | None:
    """反射表列定义；命中任务内缓存时直接返回，失败返回 None 且不写缓存。"""
    if cache is not None and table in cache:
        return cache[table]
    from ..common import db as _da_db

    try:
        raw = _da_db.db_connector.schema(db_ref, table)
        columns = list((raw or {}).get("columns") or [])
    except Exception:  # noqa: BLE001 — 反射失败不写缓存，调用方决定是否跳过
        return None
    if cache is not None:
        cache[table] = columns
    return columns


def _discover_schema_tables(
    db_ref: str,
    known_tables: set[str],
    groups: dict[str, list[dict]],
    *,
    deadline: float | None = None,
    stop=None,
    schema_cache: dict[str, list[dict]] | None = None,
) -> None:
    """发现还没有任何 schema_auto 候选、但有可深化列的表，加入深化清单。

    普通文本列不再由 L1 生成占位候选后，这类表只能从实时表结构被发现；
    已有候选（含已深化）的表不在此新增，避免重复送模型。逐表检查生命周期、
    取消与任务预算，避免发现阶段脱离超时预算阻塞。
    """
    from ..common import db as _da_db
    from . import schema_candidates

    raw = _da_db.db_connector.tables(db_ref)
    entries = raw.get("tables", []) if isinstance(raw, dict) else list(raw or [])
    names = [
        entry if isinstance(entry, str) else str(entry.get("table_name") or entry.get("name") or "")
        for entry in entries
    ]
    for name in names:
        lifecycle.check()
        if stop is not None and stop():
            break
        if deadline is not None and remaining_budget(deadline) <= 0:
            break
        if not name or name in known_tables:
            continue
        columns = _reflect_raw_columns(db_ref, name, cache=schema_cache)
        if columns is None:
            continue
        try:
            eligible = schema_candidates.candidate_columns(db_ref, columns)
        except Exception:  # noqa: BLE001 — 单表发现失败不阻断其他表
            continue
        if eligible:
            groups[name] = []


def _pending_tables(
    source_key: str = "",
    db_ref: str = "",
    *,
    deadline: float | None = None,
    stop=None,
    schema_cache: dict[str, list[dict]] | None = None,
) -> dict[str, list[dict]]:
    """待深化清单：未深化候选按表分组，另发现仅有表结构的待深化表。

    Args:
        source_key: 物理源身份；非空时只取该源的候选与表发现。
        db_ref: 业务库指针；提供时对尚无候选的表做一次表结构发现。
        deadline: 任务级 deadline；发现阶段逐表检查剩余预算。
        stop: 可选取消检查回调；返回 True 时停止发现。
        schema_cache: 可选任务内列定义缓存，命中时不重复反射。

    Returns:
        表名 → 待深化候选列表（没有既有候选的新表为空列表），按表名排序。
    """
    groups: dict[str, list[dict]] = {}
    known_tables: set[str] = set()
    for asset in store.list_assets():
        if source_key and asset.get("source_ref") != source_key:
            continue
        source = asset.get("source") or {}
        if source.get("origin") != "schema_auto":
            continue
        table = str((source.get("schema") or {}).get("table") or "")
        if not table:
            continue
        known_tables.add(table)
        if source.get("enriched"):
            continue
        if asset["status"] != "candidate" or int(asset.get("revision") or 1) != 1:
            continue
        groups.setdefault(table, []).append(asset)
    if db_ref:
        try:
            _discover_schema_tables(
                db_ref,
                known_tables | set(groups),
                groups,
                deadline=deadline,
                stop=stop,
                schema_cache=schema_cache,
            )
        except lifecycle.Superseded:
            raise
        except Exception:  # noqa: BLE001 — 表枚举不可用时保留既有候选清单
            pass
    # list_assets 按秒级 updated_at + 随机 asset_id 排序，同秒批量派生时表序随机；
    # 按表名排序使深化/超时续跑顺序确定
    return dict(sorted(groups.items()))


def _sample_rows(db_ref: str, table: str, limit: int = 5) -> dict[str, list[str]]:
    """每列取至多 limit 个样例值（LLM 定义的证据锚，防幻觉）。

    统一走 db_connector.sample_rows 能力分流：sampled 引擎源（redis/mongo）
    的逻辑表名不是合法 SQL 标识符（如 ``hash:order:*``，裸拼进 SELECT
    sqlglot 直接解析失败），走 scan 通道；SQL 引擎才拼 ``SELECT *``。
    """
    from ..common import db as _da_db

    result = _da_db.db_connector.sample_rows(db_ref, table, limit=limit)
    columns = [str(name) for name in result.get("columns") or []]
    samples: dict[str, list[str]] = {name: [] for name in columns}
    for row in result.get("rows") or []:
        for name, value in zip(columns, row):
            text = "NULL" if value is None else str(value)
            if len(text) > 40:
                text = text[:37] + "..."
            if len(samples[name]) < limit:
                samples[name].append(text)
    return samples


_PROMPT_TRUNCATED_MARKER = "[truncated] prompt reduced to fit KNOWLEDGE_SCHEMA_PROMPT_MAX_CHARS"
_MAX_PROMPT_NAME_CHARS = 64
_MAX_PROMPT_TYPE_CHARS = 48


def _prompt_lines(
    columns: list[dict],
    samples: dict[str, list[str]],
    *,
    name_limit: int | None = None,
    type_limit: int | None = None,
    sample_limit: int | None = None,
) -> list[str]:
    """渲染列清单行；按需截断列名/类型与每列样本数（样本仍按原名查表）。"""
    lines = []
    for column in columns:
        original = str(column["column"])
        if column.get("table_entity"):
            context = ""
            if column.get("comment"):
                context += f" — source comment: {column['comment']}"
            if column.get("table_context"):
                context += " — table context: " + json.dumps(column["table_context"], ensure_ascii=False, default=str)
            lines.append(f"- {original} [TABLE]{context}")
            continue
        name = original
        if name_limit is not None and len(name) > name_limit:
            name = name[: max(0, name_limit - 3)] + "..."
        ctype = str(column["column_type"])
        if type_limit is not None and len(ctype) > type_limit:
            ctype = ctype[: max(0, type_limit - 3)] + "..."
        values = list(samples.get(original) or [])
        if sample_limit is not None:
            values = values[:sample_limit]
        anchor = f" — samples: {'; '.join(values)}" if values else ""
        if column.get("comment"):
            anchor += f" — source comment: {column['comment']}"
        if column.get("profile"):
            anchor += " — observed profile: " + json.dumps(column["profile"], ensure_ascii=False, default=str)
        if column.get("table_context"):
            anchor += " — table context: " + json.dumps(column["table_context"], ensure_ascii=False, default=str)
        if column.get("constraints"):
            anchor += " — constraints: " + json.dumps(column["constraints"], ensure_ascii=False)
        lines.append(f"- {name} {ctype}{anchor}")
    return lines


def _render_prompt_header(table: str, has_table_entity: bool) -> str:
    """深化提示词的固定头部（列清单之前）。"""
    header = (
        "Enrich schema-derived business knowledge candidates for ONE table. "
        "For each column decide FIRST whether it carries a real business concept. "
        "SKIP columns that are purely technical plumbing — audit/system timestamps, "
        "row bookkeeping, opaque flags — and omit them from the output entirely; "
        "never force a definition for such columns. "
        "For the remaining columns write a concise business definition grounded ONLY in the table name, "
        "column name, column type, source comments and observed profiles/sample values. "
        "Profiles describe the stated sample, not necessarily the population. Never invent facts beyond these signals; "
        "leave zh_name and synonyms empty when unclear. "
        "Write the definition in Simplified Chinese (简体中文). "
        "zh_name is the standard Chinese business name for the column, qualified with the table's "
        "business entity so the same column name never collides across tables "
        "(e.g. 客户手机号 in a customer table vs 商家联系电话 in a seller table — never a bare 手机号); "
        "Leave synonyms empty: unqualified aliases are unsafe in the global glossary namespace. "
        "metric_hint: only for numeric columns that plausibly aggregate, "
        "e.g. 'SUM(order_count)，按天聚合，过滤条件与口径需人工确认'; empty otherwise. "
    )
    if has_table_entity:
        header += (
            "A line marked [TABLE] stands for the table itself, not for a column. "
            "Decide whether the rows of this table are business objects worth naming, such as a customer, "
            "an order or a contract. If they are, give that object's zh_name and a definition of what one "
            "row represents; if the table is only plumbing (a staging copy, a pure link table, a log), "
            "omit that line from the output. "
        )
    return header + f"Output ONLY JSON.\nTable: {table}\nColumns:\n"


def _render_prompt_footer() -> str:
    return "\nJSON schema:\n" + json.dumps(EnrichmentResult.model_json_schema(), ensure_ascii=False)


def _assemble_prompt(
    table: str,
    columns: list[dict],
    samples: dict[str, list[str]],
    *,
    name_limit: int | None = None,
    type_limit: int | None = None,
    sample_limit: int | None = None,
    truncated: bool = False,
) -> str:
    header = _render_prompt_header(table, any(column.get("table_entity") for column in columns))
    lines = _prompt_lines(
        columns,
        samples,
        name_limit=name_limit,
        type_limit=type_limit,
        sample_limit=sample_limit,
    )
    note = f"\n{_PROMPT_TRUNCATED_MARKER}\n" if truncated else ""
    return header + "\n".join(lines) + note + _render_prompt_footer()


def _prompt_batches(table: str, columns: list[dict], samples: dict[str, list[str]]) -> list[list[dict]]:
    """把列拆成若干批，使每批（完整样例时）不超过字符预算；不丢弃任何列。

    以完整渲染的列清单行长度做贪心装箱；单列行本身超过预算时仍单独成批，
    由 ``_build_prompt`` 在批内降级样例/截断列名类型，而不是把列从提示词里
    悄悄丢掉。

    Args:
        table: 物理表名。
        columns: 待深化列定义（表级实体候选可排在最前）。
        samples: 列名 → 样例值列表。

    Returns:
        按原列序切分的批次列表；无列时返回 ``[[]]``。
    """
    if not columns:
        return [[]]
    budget = prompt_max_chars()
    footer_len = len(_render_prompt_footer())
    header_len_plain = len(_render_prompt_header(table, False))
    header_len_entity = len(_render_prompt_header(table, True))
    lines = _prompt_lines(columns, samples)
    batches: list[list[dict]] = []
    current: list[dict] = []
    current_len = 0
    current_has_entity = False
    for column, line in zip(columns, lines):
        is_entity = bool(column.get("table_entity"))
        header_len = header_len_entity if (current_has_entity or is_entity) else header_len_plain
        addition = len(line) + (1 if current else 0)
        if current and header_len + footer_len + current_len + addition > budget:
            batches.append(current)
            current = []
            current_len = 0
            current_has_entity = False
            header_len = header_len_entity if is_entity else header_len_plain
            addition = len(line)
        current.append(column)
        current_len += addition
        current_has_entity = current_has_entity or is_entity
    if current:
        batches.append(current)
    return batches


def _build_prompt(table: str, columns: list[dict], samples: dict[str, list[str]]) -> str:
    """拼装单批深化提示词，超 ``KNOWLEDGE_SCHEMA_PROMPT_MAX_CHARS`` 时批内降级。

    降级顺序（R4）：减少每列样本 → 去掉样本 → 截断列名/类型 → 压缩过长行锚点；
    不丢弃列（列超预算由 ``_prompt_batches`` 拆成多批）。任一降级发生后输出
    文本含大小写不敏感的 ``truncated`` 标记，便于日志/审计识别。

    Args:
        table: 物理表名。
        columns: 本批 ``[{column, column_type}]`` 列定义。
        samples: 列名 → 样例值列表。

    Returns:
        不超过字符预算的提示词文本。
    """
    budget = prompt_max_chars()
    prompt = _assemble_prompt(table, columns, samples)
    if len(prompt) <= budget:
        return prompt
    for name_limit, type_limit, sample_limit in (
        (None, None, 2),
        (None, None, 0),
        (_MAX_PROMPT_NAME_CHARS, _MAX_PROMPT_TYPE_CHARS, 0),
    ):
        prompt = _assemble_prompt(
            table,
            columns,
            samples,
            name_limit=name_limit,
            type_limit=type_limit,
            sample_limit=sample_limit,
            truncated=True,
        )
        if len(prompt) <= budget:
            return prompt
    # 兜底：批内单列锚点（超长注释/画像等）或预算极小仍超限——压缩行尾锚点，
    # 保留每列的开头（列名/类型），不丢列。
    header = _render_prompt_header(table, any(column.get("table_entity") for column in columns))
    footer = _render_prompt_footer()
    note = f"\n{_PROMPT_TRUNCATED_MARKER}\n"
    available = budget - len(header) - len(footer) - len(note)
    if available <= 0:
        return (header + note + footer)[:budget]
    lines = _prompt_lines(
        columns,
        samples,
        name_limit=_MAX_PROMPT_NAME_CHARS,
        type_limit=_MAX_PROMPT_TYPE_CHARS,
        sample_limit=0,
    )
    joined = "\n".join(lines)
    if len(joined) > available:
        excess = len(joined) - available
        per_line_cut = (excess + len(lines) - 1) // max(1, len(lines))
        lines = [line[: max(32, len(line) - per_line_cut)] for line in lines]
        joined = "\n".join(lines)
        if len(joined) > available:
            joined = joined[:available]
    return header + joined + note + footer


def _live_schema_columns(db_ref: str, table: str) -> list[dict]:
    """反射表结构并筛出可深化的候选列；命中任务内缓存时不重复反射。

    失败时调用方回退到候选资产自带的列清单，不让一次反射异常拖垮深化。
    """
    from . import schema_candidates

    columns = _reflect_raw_columns(db_ref, table, cache=_SCHEMA_CACHE.get())
    if columns is None:
        return []
    try:
        return schema_candidates.candidate_columns(db_ref, columns)
    except Exception:  # noqa: BLE001 — 方言解析失败沿用候选自带列清单
        return []


def _enrich_table(provider, db_ref: str, table: str, assets: list[dict]) -> list[str]:
    """一表一次深化（列多时按预算拆成多批 LLM 调用）：样例值锚定的定义 + 实体消歧中文名 + 口径提示。

    普通文本列不再由 L1 生成占位候选：深化时从实时表结构筛出候选列送给模型，
    模型给出定义时才创建候选（模型负责业务选择）；已经深化或人工处理过的列
    不再送模型、不被覆盖。LLM 判定无业务概念的列会从输出省略——已存在的
    占位候选按已处理标记深化（幂等），保留 L1 原始描述且不再重试，不硬编定义。

    Returns:
        深化实际应用了定义的候选 asset_id 列表（自动发布的消费面）；
        被 LLM 跳过且保留 L1 模板文案的已有候选不包含在内。
    """
    from . import schema_candidates
    from ..semantic import repository as semantic_repository

    source_id = _ACTIVE_SOURCE.get()
    identity = lifecycle.source_key(db_ref)
    pending_ids = {asset["asset_id"] for asset in assets}
    existing_by_column: dict[str, dict] = {}
    for asset in assets:
        schema = asset["source"].get("schema") or {}
        column = str(schema.get("column") or "")
        if column:
            existing_by_column[column] = asset
    try:
        all_assets = store.list_assets()
    except Exception:  # noqa: BLE001 — 无法预读既有候选时仍应完成本次深化
        all_assets = []
    for asset in all_assets:
        source = asset.get("source") or {}
        if source.get("origin") != "schema_auto":
            continue
        schema = source.get("schema") or {}
        if str(schema.get("table") or "") != table:
            continue
        key = str(schema.get("source_key") or asset.get("source_ref") or "")
        if key != identity:
            continue
        column = str(schema.get("column") or "")
        if column and column not in existing_by_column:
            existing_by_column[column] = asset

    columns: list[dict[str, Any]] = []
    specs_by_column: dict[str, dict] = {}
    seen: set[str] = set()
    entity_asset = next(
        (
            asset
            for asset in assets
            if not ((asset["source"].get("schema") or {}).get("column"))
        ),
        None,
    )
    if entity_asset is not None:
        schema = entity_asset["source"].get("schema") or {}
        columns.append(
            {
                "column": str(entity_asset["title"]),
                "column_type": str(schema.get("column_type") or ""),
                "table_entity": True,
            }
        )
    # 实时表结构中的候选列：无既有候选的列交给模型判断是否值得建术语；
    # 已有候选只继续深化本次领取的未深化条目（已深化/人工触碰过的列不重送）。
    for spec in _live_schema_columns(db_ref, table):
        column = spec["column"]
        if column in seen:
            continue
        existing = existing_by_column.get(column)
        if existing is not None and existing["asset_id"] not in pending_ids:
            continue
        columns.append({"column": column, "column_type": spec["column_type"]})
        specs_by_column[column] = spec
        seen.add(column)
    # 候选自带但不在实时结构中的列（历史占位 / 反射不可用时的回退）
    for asset in assets:
        schema = asset["source"].get("schema") or {}
        column = str(schema.get("column") or "")
        if not column or column in seen:
            continue
        columns.append({"column": column, "column_type": str(schema.get("column_type") or "")})
        specs_by_column.setdefault(
            column,
            {
                "column": column,
                "column_type": str(schema.get("column_type") or ""),
                "rule": str(schema.get("rule") or "dimension"),
            },
        )
        seen.add(column)

    # Prefer the existing sampled snapshot; it already applies sensitive-column exclusions.
    samples: dict[str, list[str]] = {}
    source_ids = {sid for asset in assets for sid in asset.get("scope", {}).get("source_ids", [])}
    if source_id:
        source_ids.add(source_id)
    for sid in source_ids:
        snapshot = semantic_repository.latest_published_snapshot(sid)
        if snapshot is None:
            continue
        physical = next((t for t in snapshot.tables if t.name == table), None)
        if physical is None:
            continue
        joins = [j.node_id for j in snapshot.joins if physical.node_id in {j.left_table_id, j.right_table_id}][:8]
        for item in columns:
            if item.get("table_entity"):
                # 表级候选没有对应的列，把表注释和表间关系作为它的依据
                item["comment"] = physical.comment
                item["table_context"] = {"relationships": joins}
                continue
            column = next((c for c in physical.columns if c.name == item["column"]), None)
            if column is None:
                continue
            item["comment"] = column.comment
            item["table_context"] = {"comment": physical.comment, "relationships": joins}
            item["constraints"] = {"nullable": column.nullable, "key": column.column_key,
                                    "indexed": column.is_indexed}
            item["profile"] = {"null_ratio": column.null_ratio, "sample_distinct": column.distinct_count,
                               "snapshot_id": snapshot.snapshot_id}
            if not column.is_sensitive:
                samples[column.name] = [str(v.get("value"))[:40] for v in column.top_k[:5]]

    # 格式反馈重试额度：由重试循环按“瞬时 × 格式共享 table_max_calls”分配
    allowance = getattr(_CALL_ALLOWANCE, "value", 0) or _DEFAULT_CALL_ALLOWANCE
    by_column: dict[str, EnrichedColumn] = {}
    table_results: list[EnrichedColumn] = []
    truncated_keys: set[str] = set()
    for batch in _prompt_batches(table, columns, samples):
        prompt = _build_prompt(table, batch, samples)
        if "truncated" in prompt.lower():
            for entry in batch:
                truncated_keys.add("<table>" if entry.get("table_entity") else str(entry["column"]))
        result = provider.generate_typed(
            prompt,
            EnrichmentResult,
            temperature=0,
            max_retries=max(1, int(allowance)),
        )
        batch_columns = {str(entry["column"]) for entry in batch if not entry.get("table_entity")}
        has_entity_batch = any(entry.get("table_entity") for entry in batch)
        for item in result.columns:
            if item.column in batch_columns:
                by_column[item.column] = item
            elif has_entity_batch and not table_results:
                # 表级候选按位置对应：不属于本批任何已知列的结果就是它。
                # 模型回写这一行的名称并不稳定（可能带 [TABLE] 标记、只写标记或只写表名）。
                table_results.append(item)

    # 列按模型回写的名称对应。表级候选按位置对应。
    applied: list[str] = []
    for asset in assets:
        schema = asset["source"].get("schema") or {}
        column = str(schema.get("column") or asset["title"])
        enriched = by_column.get(column) if schema.get("column") else (table_results[0] if table_results else None)
        source = dict(asset["source"])
        # 该列的采样值随深化落库：判定（judge_instance_evidence 读 source.samples）
        # 与评审对比视图同源，缺了样例的字段对比只剩限定名/类型，没有判断增量
        column_samples = samples.get(column) or []
        if column_samples:
            source["samples"] = {column: column_samples}
        content = asset["content"]
        title = asset["title"]
        key = str(schema.get("column") or "<table>")
        if key in truncated_keys:
            source["truncated"] = True
        if enriched is not None:
            business_title = enriched.zh_name.strip()
            if 0 < len(business_title) <= 512:
                title = business_title
            if enriched.definition:
                content = enriched.definition
                if enriched.metric_hint:
                    content = f"{content}\n口径建议：{enriched.metric_hint}"
        # 无论 LLM 给出多少（含判定跳过的技术列）：标记已深化（幂等），
        # 跳过列保留 L1 原始描述，重试不重复送审
        source["enriched"] = {
            "model": getattr(provider, "model", ""),
            "at": _now_iso(),
            "version": "schema-enricher-v2",
            # 深化写回后的 revision（更新候选 +1；L2 新建候选保持 1），孤儿补判定据此区分人工后续编辑
            "applied_revision": int(asset["revision"]) + 1,
        }
        payload = {"source": source}
        if title != asset["title"]:
            payload["title"] = title
        if content != asset["content"]:
            payload["content"] = content
        updated = store.update_candidate(asset["asset_id"], payload, expected_revision=int(asset["revision"]))
        # 更新成功（无并发人工编辑）且 LLM 真给出了定义 → 进入自动发布消费面
        if updated is not None and enriched is not None and enriched.definition:
            applied.append(asset["asset_id"])

    # 模型为没有既有候选的文本列给出定义时创建候选（模型负责业务选择）
    for entry in columns:
        if entry.get("table_entity"):
            continue
        column = str(entry["column"])
        if column in existing_by_column:
            continue
        enriched = by_column.get(column)
        definition = str(enriched.definition or "").strip() if enriched is not None else ""
        if not definition:
            continue
        spec = specs_by_column.get(column) or {
            "column": column,
            "column_type": str(entry.get("column_type") or ""),
            "rule": "dimension",
        }
        business_title = enriched.zh_name.strip()
        content = definition
        if enriched.metric_hint:
            content = f"{content}\n口径建议：{enriched.metric_hint}"
        data = schema_candidates.column_candidate_data(
            table,
            column,
            str(spec.get("column_type") or entry.get("column_type") or ""),
            str(spec.get("rule") or "dimension"),
            source_id=source_id,
            identity=identity,
            db_ref=db_ref,
            content=content,
            title=business_title if 0 < len(business_title) <= 512 else None,
        )
        source = data["source"]
        column_samples = samples.get(column) or []
        if column_samples:
            source["samples"] = {column: column_samples}
        if column in truncated_keys:
            source["truncated"] = True
        source["enriched"] = {
            "model": getattr(provider, "model", ""),
            "at": _now_iso(),
            "version": "schema-enricher-v2",
            "applied_revision": 1,
        }
        candidate = store.create_candidate(data)
        candidate["conflicts"] = store.conflicts(candidate)
        applied.append(candidate["asset_id"])
    return applied


_BEHAVIOR_FLAGS = ("auto_enrich", "auto_publish", "derive_entities")


def _source_flags(workspace_id: str, db_ref: str, source_id: str) -> dict[str, bool]:
    """读数据源 config 行为开关（auto_enrich / auto_publish）；缺失或解析失败默认 True。

    绑定触发时带 source_id 直查；重试入口无 source_id，按工作空间源列表
    匹配 db_ref。
    """
    from ..datasource import store as source_store

    config: dict = {}
    try:
        source = None
        if source_id:
            source = source_store.find_source(source_id, workspace_id=workspace_id or None)
        if source is None:
            source = next(
                (item for item in source_store.list_sources(workspace_id=workspace_id or None) if item.get("db_ref") == db_ref),
                None,
            )
        config = (source or {}).get("config") or {}
    except Exception:  # noqa: BLE001 — 开关解析失败按默认开处理，不阻断派生
        config = {}
    return {key: bool(config.get(key, True)) for key in _BEHAVIOR_FLAGS}


def _verdicts_payload(asset: dict, verdicts: list) -> list[dict]:
    """把 ``RelationVerdict`` 序列化为 ``source["conflict_verdicts"]``（八字段）。

    ``tier`` 一并落库：人工发布路径（``publication._cached_verdicts``）按完整
    字段重建判定，缺失即回退重新判定（会重复 LLM 终审，违背 R3 成本约束）。
    ``degraded`` 落库供评审视图区分「判定不可用」与「判不同留审」。
    ``judged_revision`` = 判定时资产的 revision（缓存版本标记，设计 §4-L1）：
    自动发布的缓存写路径走 ``store.merge_candidate_source``（revision 不动），
    judged_revision 与发布时当前 revision 一致 → 发布直接复用，不再终审。
    """
    revision = int(asset.get("revision") or 1)
    return [
        {
            "other_id": verdict.other_id,
            "tier": verdict.tier,
            "relation": verdict.relation,
            "confidence": verdict.confidence,
            "action": verdict.action,
            "reason": verdict.reason,
            "degraded": bool(verdict.degraded),
            "judged_revision": revision,
        }
        for verdict in verdicts
    ]


def _alignment_suggestion(verdicts: list) -> list[dict]:
    """alert/block 判定的评审建议（字段契约同 ``publication._alignment_suggestion``）。

    ``tier`` 随行透传：评审视图据此把「名字撞档判不同」（同名结构性歧义，
    不渲染合并选项）与语义档建议区分开。
    """
    return [
        {
            "other_id": verdict.other_id,
            "relation": verdict.relation,
            "confidence": verdict.confidence,
            "action": verdict.action,
            "reason": verdict.reason,
            "tier": verdict.tier,
            "degraded": bool(verdict.degraded),
        }
        for verdict in verdicts
        if verdict.action in {"alert", "block"}
    ]


def _active_glossary_term(term_id: str) -> dict | None:
    """按 ID 取 active 术语；不存在/已停用/术语库不可用返回 None。"""
    if not term_id:
        return None
    try:
        from ..glossary import db as glossary_db

        term = glossary_db.get_term(term_id)
    except Exception:  # noqa: BLE001 — 术语库不可用按「不可对齐」保守降级
        return None
    if term and str(term.get("status") or "active") == "active":
        return term
    return None


def _candidate_aliases(asset: dict) -> list[str]:
    """候选别名（仅记录用）：标题 + 来源侧已记录的同义词 + 物理列名。"""
    source = asset.get("source") or {}
    schema = source.get("schema") or {}
    aliases = [str(asset.get("title") or "")]
    for key in ("synonyms", "aliases"):
        values = source.get(key)
        if isinstance(values, (list, tuple)):
            aliases.extend(str(value) for value in values)
    aliases.append(str(schema.get("column") or ""))
    return [alias for alias in dict.fromkeys(aliases) if alias.strip()]


def _candidate_display(asset: dict) -> str:
    """失败上报用的候选标识：物理 ``表.列``（评审侧可直接定位），缺 schema 元数据回退标题。"""
    schema = (asset.get("source") or {}).get("schema") or {}
    table, column = schema.get("table"), schema.get("column")
    if table and column:
        return f"{table}.{column}"
    return str(asset.get("title") or asset.get("asset_id") or "")


def _orphan_candidates() -> list[str]:
    """深化已落库但自动发布判定结果缺失的孤儿候选（进程重启等打断判定循环的残留）。

    判据全部为机器写入痕迹，人工触碰即排除：

    - ``origin=schema_auto`` + ``source.enriched`` 置位：深化已写入；
    - ``revision == 深化写回时的 revision``（``source.enriched.applied_revision``；
      旧记录缺该字段时按 2 兼容）：L1 占位经深化更新为 2、L2 新建候选为 1，
      人工再编辑会再 +1（治理不变量：不碰人工碰过的候选）；
    - ``conflict_verdicts`` 键缺失：判定结果先于发布动作落库，缺失即判定
      循环未完成（空列表是合法的「已判定无命中」，不算孤儿）；
    - 内容非 L1 模板原文：LLM 判定跳过的列保留模板文案留人工，不属于
      自动发布消费面（发布它们等于制造「需人工确认」的垃圾术语）。

    Returns:
        孤儿候选 asset_id 列表。
    """
    from .schema_candidates import is_l1_template

    orphans: list[str] = []
    for asset in store.list_assets(status="candidate"):
        source = asset.get("source") or {}
        if source.get("origin") != "schema_auto" or not source.get("enriched"):
            continue
        enriched = source.get("enriched") if isinstance(source.get("enriched"), dict) else {}
        expected_revision = int(enriched.get("applied_revision") or 2)
        if int(asset.get("revision") or 1) != expected_revision or "conflict_verdicts" in source:
            continue
        if is_l1_template(asset["content"]):
            continue
        orphans.append(asset["asset_id"])
    return orphans


def _auto_publish(asset_ids: list[str]) -> list[tuple[str, str]]:
    """自动发布已深化出定义且无歧义的候选；单条失败跳过并返回跳过清单，留人工评审。

    与人工点「发布」同一入口（``store.transition``）：先用现成 ``conflicts()``
    做确定性同名门禁，再跑 ``conflict_judge.evaluate`` 做三档 × 六类关系 ×
    三档动作判定，并按动作分流（方案 §3.3 第 4 条「自动」）：

    - ``block`` / ``alert``：不发布，把判定建议写入 ``source.alignment_suggestion``
      留评审；
    - ``allow`` 且 ``exact_match`` 指向 active 术语：写
      ``source.alignment_ref = "term:<id>"`` 并把候选别名并入 ``source.synonyms``
      （仅记录，生效属 M6）；
    - 其余 ``allow``（含无判定）：注入 ``create_new_term`` 后发布。

    判定结果随候选 ``source.conflict_verdicts`` 落库（经
    ``store.merge_candidate_source`` 写回，revision 不推进，``judged_revision``
    与发布时当前 revision 一致），``store.transition`` 的人工/自动发布门禁按
    版本校验复用缓存，不再重复 LLM 终审（每候选恰好一次判定）。
    actor 固定 ``knowledge-auto-publish`` 供评审侧区分来源。

    Returns:
        跳过清单 ``[(表.列 或 标题, 稳定失败分类), ...]``——判定中断、门禁拒绝
        等导致候选停留待审核的情况，随任务状态上报（替代仅写日志的静默跳过）。
    """
    from . import conflict_judge

    skips: list[tuple[str, str]] = []
    for asset_id in asset_ids:
        display = asset_id
        try:
            asset = store.get_asset(asset_id)
            if not asset or asset["status"] != "candidate":
                continue
            if (asset.get("source") or {}).get("clarify_done"):
                # 人工决策完成的候选退出自动消费面，发布走显式人工动作
                continue
            display = _candidate_display(asset)
            legacy_conflicts = store.conflicts(asset)
            if legacy_conflicts:
                # 旧门禁命中仍要跑一次语义判定并落拆分/对齐建议：
                # 否则同名异义候选只有「被拦下」没有「怎么改」，P1-U2 断链。
                verdicts = conflict_judge.evaluate(asset)
                suggestions = _alignment_suggestion(
                    [verdict for verdict in verdicts if verdict.action in {"alert", "block"}]
                )
                if not suggestions:
                    suggestions = [
                        {
                            "other_id": str(item.get("asset_id") or ""),
                            "tier": "exact",
                            "relation": "conflict",
                            "confidence": 0.0,
                            "action": "block",
                            "reason": str(item.get("kind") or "conflict"),
                        }
                        for item in legacy_conflicts
                    ]
                # 判定缓存走 merge（revision 不推进）：judged_revision 与发布时的
                # 当前 revision 一致，人工发布复用缓存不再终审（R3）；merge 返回
                # None = 并发人工编辑，留评审不覆盖。
                store.merge_candidate_source(
                    asset_id,
                    {
                        "conflict_verdicts": _verdicts_payload(asset, verdicts),
                        "alignment_suggestion": suggestions,
                    },
                    expected_revision=int(asset["revision"]),
                )
                continue
            verdicts = conflict_judge.evaluate(asset)
            # 判定结果先落库：transition → publish_authority_asset 直接复用，
            # 不再对同一候选重复 LLM 终审（R3 成本约束）。缓存走 merge（revision
            # 不推进）→ judged_revision 与发布时当前 revision 一致，版本校验通过。
            fields: dict[str, Any] = {"conflict_verdicts": _verdicts_payload(asset, verdicts)}
            blocking = [verdict for verdict in verdicts if verdict.action in {"block", "alert"}]
            if blocking:
                fields["alignment_suggestion"] = _alignment_suggestion(blocking)
                store.merge_candidate_source(
                    asset_id, fields, expected_revision=int(asset["revision"])
                )
                continue
            aligned_term = next(
                (
                    term
                    for verdict in verdicts
                    if verdict.action == "allow" and verdict.relation == "exact_match"
                    for term in (_active_glossary_term(verdict.other_id),)
                    if term is not None
                ),
                None,
            )
            if aligned_term is not None:
                fields["alignment_ref"] = f"term:{aligned_term['term_id']}"
                synonyms = list((asset.get("source") or {}).get("synonyms") or [])
                synonyms.extend(alias for alias in _candidate_aliases(asset) if alias not in synonyms)
                fields["synonyms"] = synonyms
            else:
                fields["alignment_decision"] = "create_new_term"
            if store.merge_candidate_source(
                asset_id, fields, expected_revision=int(asset["revision"])
            ) is None:
                continue  # 并发人工编辑：留评审，不覆盖
            store.transition(
                asset_id,
                "publish",
                actor="knowledge-auto-publish",
                resolution="auto-publish: 深化定义已应用且无命名/定义冲突",
            )
        except lifecycle.Superseded:
            raise
        except Exception as exc:  # noqa: BLE001 — 门禁拒绝/并发人工编辑 → 留人工评审，不阻断任务
            logger.warning("自动发布知识候选未完成 %s: %s: %s", display, type(exc).__name__, exc)
            skips.append((display, _public_error(exc)))
    return skips
