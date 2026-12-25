# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""巡检的业务接口：发起巡检、读取批次和产物、检索发现的问题、准备修复方案、保存结果。

这里的函数不依赖 HTTP 处理器，由 ``/v1`` 的巡检接口（``service/v1/domains/inspection.py``）直接调用。
按契约拒绝或失败时抛出 :class:`InspectionError`，带上稳定错误码；对应的 HTTP 状态由接口层登记。

巡检本身由产品技能 ``dw-inspection-orchestrator`` 的脚本执行，修复方案由 ``dw-anomaly-fixer`` 的脚本生成；
这里负责启动脚本、读取结果文件，并把结果存进元数据库。

产品对用户的数据库只读：这里没有「执行修复」。

巡检查的对象原本是 ETL 任务。数据开发删除之后它暂时没有可检查的对象，代码先保留。
"""

from __future__ import annotations

import importlib
import json
import logging
import os
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from types import ModuleType
from typing import Any

from ..access import db_connector
from ..access.connectors.errors import ConnectorError
from ..common import timeutil, workspace_context
from ..common.atomic_json import write_json_atomic
from ..common.finding_identity import db_identity
from ..common.paths import get_user_workspace_dir, product_skills_dir
from . import inspection_service

logger = logging.getLogger(__name__)

#: 生成修复方案时等待脚本的时间上限（秒）
FIX_PLAN_TIMEOUT_SECONDS = 120
#: 一次请求里最多处理的 finding 数量
MAX_FINDING_UIDS = 200
#: 训练用的示例数据库所在的目录（仓库里的产品资源）
INSPECTION_DATA_ROOT = (Path(__file__).resolve().parents[3] / "resources" / "data").resolve()

#: 各维度的结果文件名前缀；读取时取这个前缀里最新的一份
ARTIFACT_PREFIXES = {
    "schema": "schema_",
    "data": "data_",
    "zscore": "zscore_",
    "lineage": "lineage_",
    "column-lineage": "column_lineage_",
    "root-cause": "root_cause_",
    "metric": "metric_",
    "task": "task_",
}

# 读取 finding 明细时跳过的文件：它们不是某个维度的发现列表
_NON_FINDING_PREFIXES = ("manifest", "summary", "fix_plan", "fix_execution")

# 汇总文件里各个维度的发现列表放在哪个文件
_FINDING_INDEX_KEYS = (
    "schema_findings",
    "data_findings",
    "zscore_findings",
    "lineage_findings",
    "column_lineage_findings",
    "root_cause_findings",
    "metric_findings",
    "task_findings",
)

#: 这个进程启动的巡检子进程，按批次号登记
inspection_processes: dict[str, subprocess.Popen] = {}
#: 发起巡检时「检查有没有在跑的巡检、登记新进程」整体持有的锁
inspection_lock = threading.Lock()


class ErrorCode:
    """巡检的稳定错误码。每个码对应的 HTTP 状态和默认说明在 ``/v1`` 的巡检域里登记。"""

    INVALID_RUN_ID = "INSPECTION_INVALID_RUN_ID"
    METADATA_DB_NOT_CONFIGURED = "INSPECTION_METADATA_DB_NOT_CONFIGURED"
    BASELINE_DB_REQUIRED = "INSPECTION_BASELINE_DB_REQUIRED"
    BASELINE_DB_NOT_ALLOWED = "INSPECTION_BASELINE_DB_NOT_ALLOWED"
    DB_NOT_ALLOWED = "INSPECTION_DB_NOT_ALLOWED"
    SOURCE_UNAVAILABLE = "INSPECTION_SOURCE_UNAVAILABLE"
    RUN_NOT_FOUND = "INSPECTION_RUN_NOT_FOUND"
    SUMMARY_NOT_FOUND = "INSPECTION_SUMMARY_NOT_FOUND"
    ARTIFACT_NOT_FOUND = "INSPECTION_ARTIFACT_NOT_FOUND"
    FINDING_NOT_FOUND = "INSPECTION_FINDING_NOT_FOUND"
    FIX_PLAN_NOT_FOUND = "INSPECTION_FIX_PLAN_NOT_FOUND"
    NO_FINDINGS = "INSPECTION_NO_FINDINGS"
    ALREADY_RUNNING = "INSPECTION_ALREADY_RUNNING"
    PIPELINE_START_FAILED = "INSPECTION_PIPELINE_START_FAILED"
    RUNS_QUERY_FAILED = "INSPECTION_RUNS_QUERY_FAILED"
    SESSION_BINDING_FAILED = "INSPECTION_SESSION_BINDING_FAILED"
    SCHEMA_VERSION_UNSUPPORTED = "INSPECTION_SCHEMA_VERSION_UNSUPPORTED"
    UNKNOWN_PERSIST_KIND = "INSPECTION_UNKNOWN_PERSIST_KIND"
    PERSIST_FAILED = "INSPECTION_PERSIST_FAILED"
    FIX_PLAN_TIMEOUT = "INSPECTION_FIX_PLAN_TIMEOUT"
    FIX_PLAN_FAILED = "INSPECTION_FIX_PLAN_FAILED"
    FIX_PLAN_NO_JSON = "INSPECTION_FIX_PLAN_NO_JSON"
    FIX_PLAN_BAD_JSON = "INSPECTION_FIX_PLAN_BAD_JSON"


class InspectionError(Exception):
    """巡检按契约拒绝或失败。

    Attributes:
        code: 稳定错误码，见 :class:`ErrorCode`；对应的 HTTP 状态和默认说明由接口层登记。
        details: 调用方可见的补充信息，例如批次号。
    """

    def __init__(self, code: str, **details: Any) -> None:
        super().__init__(code, *(f"{key}={value!r}" for key, value in details.items()))
        self.code = code
        self.details = details


# ---------------------------------------------------------------------------
# 位置与基础读写
# ---------------------------------------------------------------------------


def project_root() -> Path:
    """返回数据目录（与宿主平台共用）。"""
    return get_user_workspace_dir()


def inspection_root() -> Path:
    """返回巡检结果和基线的根目录。"""
    return project_root() / "artifact" / "inspection"


def safe_run_id(value: str) -> bool:
    """判断 ``value`` 能不能当批次号用：只允许字母、数字、连字符和下划线。"""
    return bool(value) and all(ch.isalnum() or ch in "-_" for ch in value)


def _clean_run_id(run_id: str) -> str:
    """去掉批次号的空白并校验它。"""
    run_id = str(run_id or "").strip()
    if not run_id or not safe_run_id(run_id):
        raise InspectionError(ErrorCode.INVALID_RUN_ID)
    return run_id


def run_dir(run_id: str) -> Path | None:
    """返回批次 ``run_id`` 的结果目录。

    Returns:
        结果目录；批次号不合法，或者目录会落到巡检结果目录之外时返回 ``None``。
    """
    if not safe_run_id(run_id):
        return None
    root = inspection_root().resolve()
    target = (root / "runs" / run_id).resolve()
    try:
        if os.path.commonpath([str(root), str(target)]) != str(root):
            return None
    except ValueError:
        return None
    return target


def read_json(path: Path | None) -> dict | list | None:
    """读取 JSON 文件；文件不存在或内容损坏时返回 ``None``。"""
    if path is None or not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def refresh_processes() -> None:
    """回收已经退出的巡检子进程。

    这里只回收登记、不判断状态：批次状态以元数据库为准。
    """
    with inspection_lock:
        finished = [rid for rid, process in inspection_processes.items() if process.poll() is not None]
        for rid in finished:
            inspection_processes.pop(rid, None)


# ---------------------------------------------------------------------------
# 元数据库与被巡检数据库的解析
# ---------------------------------------------------------------------------


def meta_ref(workspace_id: str | None = None) -> tuple[str | None, str | None]:
    """解析巡检结果所在的元数据库（多工作空间：指定工作空间的元库，缺省是当前工作空间）。

    Args:
        workspace_id: 工作空间编号；``None`` 表示当前工作空间。

    Returns:
        ``(元库引用, None)``，或者 ``(None, 原因码)``。没有选定工作空间时原因是
        ``WORKSPACE_CONTEXT_REQUIRED``，不静默兜底；没有配置元数据库时原因是
        ``INSPECTION_METADATA_DB_NOT_CONFIGURED``。
    """
    try:
        ref = workspace_context.metadata_db_ref(workspace_id)
        if ref:
            return ref, None
    except workspace_context.WorkspaceContextRequired as exc:
        return None, exc.code
    except Exception as exc:  # noqa: BLE001 —— 工作空间元库解析不了时回退到全局元库
        logger.debug("[inspection] 工作空间元库解析失败 workspace_id=%s，回退全局元库: %s", workspace_id, exc)
    try:
        fallback = db_connector.metadata_db_ref()
    except Exception:  # noqa: BLE001 —— 没有可用的元库时由调用方按原因码处理
        fallback = None
    return (fallback, None) if fallback else (None, ErrorCode.METADATA_DB_NOT_CONFIGURED)


def db_allowed(path: Path) -> bool:
    """判断本地 SQLite 文件能不能被巡检。

    只允许 ``.db``/``.sqlite``/``.sqlite3`` 文件，并且位于巡检结果目录、agent 工作目录或
    产品自带的示例数据目录之下。
    """
    if path.suffix.lower() not in {".db", ".sqlite", ".sqlite3"}:
        return False
    allowed_roots = (inspection_root().resolve(), (project_root() / "agent").resolve(), INSPECTION_DATA_ROOT)
    for root in allowed_roots:
        try:
            if os.path.commonpath([str(root), str(path.resolve())]) == str(root):
                return True
        except ValueError:
            continue
    return False


def _local_path(ref: str) -> Path | None:
    """返回本地 SQLite 引用对应的文件路径；其他数据库返回 ``None``。"""
    if not ref.startswith("sqlite://"):
        return None
    return Path(db_connector.parse_db_ref(ref)["path"]).expanduser().resolve()


def resolve_db(raw: str, workspace_id: str | None = None, source_id: str = "") -> str:
    """解析被巡检的数据库：先解析已登记的数据源，再做巡检的业务访问。

    Args:
        raw: 数据库引用，或者本地文件路径（按 ``sqlite://<路径>`` 理解）。
        workspace_id: 数据源所属的工作空间。
        source_id: 已登记的数据源编号。

    Returns:
        数据库引用；本地 SQLite 文件返回解析后的文件路径。

    Raises:
        InspectionError: ``DB_NOT_ALLOWED`` 本地文件不存在或不在允许的目录里；
            ``SOURCE_UNAVAILABLE`` 解析时出现了没有错误码的异常。
        ConnectorError、WorkspaceContextError: 数据源登记层拒绝了这个请求，原样抛出。
    """
    from ..datasource.access import resolve_source

    try:
        requested = f"sqlite://{raw}" if raw and "://" not in raw else raw
        ref = str(resolve_source(source_id, requested, workspace_id).row["db_ref"])
        local = _local_path(ref)
    except (ConnectorError, workspace_context.WorkspaceContextError):
        raise  # 数据源登记层的业务异常带着稳定的类型和错误码，由接口层翻译
    except Exception as exc:  # 登记数据缺字段之类的异常没有错误码，按数据源不可用处理
        raise InspectionError(ErrorCode.SOURCE_UNAVAILABLE) from exc
    if local is None:
        return ref
    if not local.is_file() or not db_allowed(local):
        raise InspectionError(ErrorCode.DB_NOT_ALLOWED)
    return str(local)


# ---------------------------------------------------------------------------
# 读取批次与产物
# ---------------------------------------------------------------------------


def list_runs(meta_ref: str, workspace_id: str | None = None) -> list[dict]:
    """返回元数据库里登记的巡检批次，与批次 manifest 同形，开始时间倒序。

    批次状态以 ``dw_inspection_runs`` 为准：``queued``/``running`` 超过时限的批次在读的时候
    收敛为失败（由服务层完成）。

    Args:
        meta_ref: 元数据库引用。
        workspace_id: 只返回这个工作空间的批次；``None`` 表示全部。

    Raises:
        InspectionError: ``RUNS_QUERY_FAILED`` 元数据库查询失败。
    """
    try:
        return inspection_service.list_runs(meta_ref, workspace_id=workspace_id or None)
    except Exception as exc:  # 元库不可用时明确报错，不静默返回空列表
        raise InspectionError(ErrorCode.RUNS_QUERY_FAILED, detail=str(exc)[:300]) from exc


def _run_document(run_id: str, filename: str) -> dict | list:
    """读取批次的一个结果文件（``summary.json`` 或 ``manifest.json``）。"""
    directory = run_dir(run_id)
    if directory is None:
        raise InspectionError(ErrorCode.INVALID_RUN_ID)
    payload = read_json(directory / filename)
    if payload is None:
        raise InspectionError(ErrorCode.RUN_NOT_FOUND, run_id=run_id)
    return payload


def run_summary(run_id: str) -> dict | list:
    """读取批次的 ``summary.json``。

    Raises:
        InspectionError: ``INVALID_RUN_ID`` 批次号不合法；``RUN_NOT_FOUND`` 批次不存在。
    """
    return _run_document(run_id, "summary.json")


def run_manifest(run_id: str) -> dict | list:
    """读取批次的 ``manifest.json``。

    Raises:
        InspectionError: ``INVALID_RUN_ID`` 批次号不合法；``RUN_NOT_FOUND`` 批次不存在。
    """
    return _run_document(run_id, "manifest.json")


def _existing_run_dir(run_id: str) -> Path:
    """返回已存在批次的结果目录；批次号不合法或者目录不存在，都按批次不存在处理。"""
    directory = run_dir(run_id)
    if directory is None or not directory.is_dir():
        raise InspectionError(ErrorCode.RUN_NOT_FOUND, run_id=run_id)
    return directory


def _latest(candidates: list[Path]) -> Path | None:
    """按修改时间取最新的一份结果文件（不能按文件名排序：重试之后文件名会带后缀）。"""
    return max(candidates, key=lambda path: path.stat().st_mtime) if candidates else None


def run_artifact(run_id: str, dimension: str) -> dict | list:
    """读取批次某个维度最新的结果文件。

    Args:
        run_id: 批次号。
        dimension: 维度，见 :data:`ARTIFACT_PREFIXES`。

    Raises:
        InspectionError: ``RUN_NOT_FOUND`` 批次不存在；``ARTIFACT_NOT_FOUND`` 维度不存在，
            或者这个批次还没有这个维度的结果。
    """
    directory = _existing_run_dir(run_id)
    prefix = ARTIFACT_PREFIXES.get(dimension)
    target = _latest(list(directory.glob(f"{prefix}*.json"))) if prefix else None
    payload = read_json(target) if target else None
    if payload is None:
        raise InspectionError(ErrorCode.ARTIFACT_NOT_FOUND, dimension=dimension, run_id=run_id)
    return payload


def search_findings(
    meta_ref: str, run_id: str, *, keyword: str | None = None, selector: str | None = None, limit: int = 20,
) -> list[dict]:
    """检索批次里发现的问题，结果与结果文件里的 finding 同形。

    Args:
        meta_ref: 元数据库引用。
        run_id: 批次号。
        keyword: 模糊检索关键词，匹配摘要、表、列和类别。
        selector: ``finding_uid`` 或原始编号，精确定位。
        limit: 返回条数上限。
    """
    return inspection_service.query_findings(meta_ref, run_id, selector=selector, keyword=keyword, limit=limit)


def _finding_detail(meta_ref: str | None, run_id: str, directory: Path, uid: str) -> dict | None:
    """读取一条 finding：优先读元数据库，读不到时回退扫描这个批次的结果文件。"""
    if meta_ref:
        try:
            row = inspection_service.get_finding_detail(meta_ref, run_id, uid)
            if row:
                return {"run_id": run_id, "source": "db", "dimension": row.get("dimension"), "finding": row}
        except Exception as exc:  # noqa: BLE001 —— 库读不到时回退到产物文件
            logger.warning("[findings] db read failed (%s), fallback to file", exc)
    for artifact in sorted(directory.glob("*_*.json")):
        if any(artifact.name.startswith(prefix) for prefix in _NON_FINDING_PREFIXES):
            continue
        payload = read_json(artifact)
        if not isinstance(payload, dict):
            continue
        dimension = artifact.name.split("_")[0]
        for item in payload.get("findings") or []:
            if isinstance(item, dict) and item.get("finding_uid") == uid:
                return {"run_id": run_id, "source": "file", "dimension": dimension, "finding": item}
    return None


def finding_detail(meta_ref: str | None, run_id: str, uid: str) -> dict:
    """读取一条 finding 的明细。

    Args:
        meta_ref: 元数据库引用；没有配置元数据库时传 ``None``，只读批次的结果文件。
        run_id: 批次号。
        uid: ``finding_uid``。

    Raises:
        InspectionError: ``RUN_NOT_FOUND`` 批次不存在；``FINDING_NOT_FOUND`` 没有这条 finding。
    """
    directory = _existing_run_dir(run_id)
    detail = _finding_detail(meta_ref, run_id, directory, uid)
    if detail is None:
        raise InspectionError(ErrorCode.FINDING_NOT_FOUND, run_id=run_id, uid=uid)
    return detail


def fix_plan(run_id: str) -> dict | list:
    """读取批次最新的一份修复方案。

    Raises:
        InspectionError: ``RUN_NOT_FOUND`` 批次不存在；``FIX_PLAN_NOT_FOUND`` 还没有修复方案。
    """
    directory = _existing_run_dir(run_id)
    target = _latest(list(directory.glob("fix_plan_*.json")))
    payload = read_json(target) if target else None
    if payload is None:
        raise InspectionError(ErrorCode.FIX_PLAN_NOT_FOUND, run_id=run_id)
    return payload


# ---------------------------------------------------------------------------
# 发起巡检
# ---------------------------------------------------------------------------


def _register_run(manifest: dict, status: str) -> None:
    """把批次登记到元数据库。登记失败只告警，不影响发起。

    批次列表以 ``dw_inspection_runs`` 为准，所以起跑时写一行 ``queued``，启动失败时写终态；
    巡检流程起来之后会把这一行覆盖成 running 和终态。
    """
    result: dict[str, Any] = {
        "meta": {
            "run_id": manifest["run_id"],
            "db": manifest["db"],
            "run_at": manifest["started_at"],
            "session_id": manifest["session_id"],
            "workspace_id": manifest["workspace_id"],
            "artifact_dir": manifest["artifact_dir"],
        },
        "status": status,
    }
    if manifest.get("finished_at"):
        result["finished_at"] = manifest["finished_at"]
        result["errors"] = manifest["errors"]
    try:
        ref, reason = meta_ref(manifest["workspace_id"] or None)
        if reason or not ref:
            raise RuntimeError(reason)
        inspection_service.persist_run(result, meta_db_ref=ref)
    except Exception as exc:  # noqa: BLE001 —— 登记失败仅告警
        logger.warning("[inspection][warn] 批次登记失败 run=%s: %s", manifest["run_id"], exc)


def start_run(
    *,
    db: str,
    workspace_id: str = "",
    source_id: str = "",
    baseline_db: str = "",
    session_id: str = "",
    ai: bool = True,
) -> dict:
    """发起一次巡检：登记批次，并启动产品技能里的巡检流程。

    请求立即返回；巡检流程在子进程里运行，把进度写进批次目录和元数据库。

    Args:
        db: 被巡检的数据库：数据库引用或本地文件路径；为空时用 ``source_id`` 登记的引用。
        workspace_id: 批次所属的工作空间。
        source_id: 已登记的数据源编号。
        baseline_db: 本地 SQLite 的一份干净基线库，第一次巡检时必须提供。
        session_id: 发起巡检的会话，用来追溯来源。
        ai: 是否让巡检流程用模型解读结果。

    Returns:
        批次号、排队状态和展示这个批次的治理页面地址。

    Raises:
        InspectionError: ``DB_NOT_ALLOWED``、``SOURCE_UNAVAILABLE``、``BASELINE_DB_NOT_ALLOWED``、
            ``BASELINE_DB_REQUIRED``、``ALREADY_RUNNING``、``PIPELINE_START_FAILED``。
        ConnectorError、WorkspaceContextError: 数据源登记层拒绝了这个请求。
    """
    source_id = str(source_id or "").strip()
    db_ref = resolve_db(db, workspace_id or None, source_id)
    session_id = str(session_id or "").strip()
    baseline: Path | None = None
    # 仅本地 sqlite 需要干净基线（doris/mysql 由 schema_inspect 自举基线快照）
    if "://" not in db_ref:
        raw = str(baseline_db or "").strip()
        baseline = Path(raw).expanduser().resolve() if raw else None
        if baseline is not None and (not baseline.is_file() or not db_allowed(baseline)):
            raise InspectionError(ErrorCode.BASELINE_DB_NOT_ALLOWED)
        saved = inspection_root() / "baselines" / f"{Path(db_ref).stem}.json"
        if baseline is None and not saved.is_file():
            raise InspectionError(ErrorCode.BASELINE_DB_REQUIRED)

    refresh_processes()
    # 整体进锁：「检查有没有在跑的巡检、生成批次号、写 manifest、启动并登记进程」一次完成，
    # 否则两个并发请求会同时通过检查、同时起进程（同一时间只允许一个巡检）。
    with inspection_lock:
        active = [rid for rid, process in inspection_processes.items() if process.poll() is None]
        if active:
            raise InspectionError(ErrorCode.ALREADY_RUNNING, run_id=active[0])
        run_id = time.strftime("%Y%m%d_%H%M%S") + "_" + uuid.uuid4().hex[:8]
        directory = run_dir(run_id)
        assert directory is not None  # 生成的批次号只含数字、字母和下划线
        directory.mkdir(parents=True, exist_ok=False)
        started_at = timeutil.now_iso()
        governance_url = f"/governance/overview?run_id={run_id}"
        manifest: dict[str, Any] = {
            "run_id": run_id,
            "status": "queued",
            "db": db_ref,
            "source_id": source_id,
            "workspace_id": workspace_id,
            "started_at": started_at,
            "artifact_dir": str(directory),
            "governance_url": governance_url,
            "session_id": session_id,
            "errors": [],
        }
        write_json_atomic(directory / "manifest.json", manifest)
        _register_run(manifest, "queued")

        pipeline = product_skills_dir() / "dw-inspection-orchestrator" / "scripts" / "run_pipeline.py"
        cmd = [
            sys.executable,
            str(pipeline),
            "--db",
            db_ref,
            "--run-id",
            run_id,
            "--artifact-root",
            str(inspection_root()),
            "--zscore-no-scan-all",
        ]
        # 用模型解读结果默认开启（与巡检流程脚本的默认值一致）
        if not ai:
            cmd.append("--no-ai-report")
        if session_id:
            cmd += ["--session-id", session_id]
        if workspace_id:
            cmd += ["--workspace-id", workspace_id]
        if baseline is not None:
            cmd += ["--baseline-db", str(baseline)]
        child_env = os.environ.copy()
        if session_id:
            child_env["JIUWENSWARM_SESSION_ID"] = session_id
        if workspace_id:
            child_env["JIUWENSWARM_WORKSPACE_ID"] = workspace_id
        stdout_file = (directory / "stdout.log").open("w", encoding="utf-8")
        stderr_file = (directory / "stderr.log").open("w", encoding="utf-8")
        try:
            process = subprocess.Popen(
                cmd,
                stdout=stdout_file,
                stderr=stderr_file,
                cwd=str(project_root()),
                env=child_env,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except Exception as exc:
            # 启动失败：把 manifest 改成 failed，不留一个永远排队的批次（元数据库同步收敛，
            # 否则要等超时才从 queued 翻面）
            manifest["status"] = "failed"
            manifest["finished_at"] = timeutil.now_iso()
            manifest["errors"] = [f"failed to start pipeline: {exc}"]
            write_json_atomic(directory / "manifest.json", manifest)
            _register_run(manifest, "failed")
            raise InspectionError(ErrorCode.PIPELINE_START_FAILED, run_id=run_id, detail=str(exc)) from exc
        finally:
            stdout_file.close()
            stderr_file.close()
        inspection_processes[run_id] = process
    return {"run_id": run_id, "status": "queued", "session_id": session_id, "governance_url": governance_url}


# ---------------------------------------------------------------------------
# 会话绑定与结果保存
# ---------------------------------------------------------------------------


def bind_session(*, meta_ref: str | None, run_id: str, session_id: str) -> dict:
    """记下发起批次的会话，用来追溯巡检来源。

    先改批次目录里的 manifest，再同步元数据库；同步失败只告警，因为 manifest 已经落盘。

    Args:
        meta_ref: 元数据库引用；没有配置元数据库时传 ``None``，只改 manifest。
        run_id: 批次号。
        session_id: 发起巡检的会话。

    Returns:
        批次号和会话编号。

    Raises:
        InspectionError: ``INVALID_RUN_ID`` 批次号不合法；``RUN_NOT_FOUND`` 批次不存在。
    """
    run_id = _clean_run_id(run_id)
    manifest_path = _existing_run_dir(run_id) / "manifest.json"
    manifest = read_json(manifest_path)
    if not isinstance(manifest, dict):
        raise InspectionError(ErrorCode.RUN_NOT_FOUND, run_id=run_id)
    manifest["session_id"] = session_id
    write_json_atomic(manifest_path, manifest)
    if meta_ref:
        try:
            inspection_service.bind_session(meta_ref, run_id, session_id)
        except Exception as exc:  # noqa: BLE001 —— 补绑落库失败不阻塞查看
            logger.warning("[inspection][warn] 会话补绑落库失败 run=%s: %s", run_id, exc)
    return {"run_id": run_id, "session_id": session_id}


def _session_binding(action: Callable[..., dict], meta_ref: str, run_id: str, session_id: str) -> dict:
    """执行一条会话绑定；服务层报告失败时抛错，成功时去掉结果里的 ``status``。"""
    run_id = _clean_run_id(run_id)
    outcome = action(meta_ref, run_id, session_id)
    if outcome.get("status") != "ok":
        raise InspectionError(ErrorCode.SESSION_BINDING_FAILED, detail=str(outcome.get("reason", "")))
    return {key: value for key, value in outcome.items() if key != "status"}


def bind_assistant_session(*, meta_ref: str, run_id: str, session_id: str) -> dict:
    """记下修复批次所用的治理助手会话（每个批次一个）。

    Raises:
        InspectionError: ``INVALID_RUN_ID`` 批次号不合法；``SESSION_BINDING_FAILED`` 保存失败。
    """
    return _session_binding(inspection_service.bind_assistant_session, meta_ref, run_id, session_id)


def mark_origin_session_deleted(*, meta_ref: str, run_id: str, session_id: str) -> dict:
    """发起巡检的会话已被删除：批次保留，清空发起会话并记下删除时间。

    Raises:
        InspectionError: ``INVALID_RUN_ID`` 批次号不合法；``SESSION_BINDING_FAILED`` 保存失败。
    """
    return _session_binding(inspection_service.mark_origin_session_deleted, meta_ref, run_id, session_id)


def _persisted(outcome: dict) -> dict:
    """返回存储层的成功结果；它报告失败时抛错（存储层自己不抛异常）。"""
    if outcome.get("status") != "ok":
        raise InspectionError(ErrorCode.PERSIST_FAILED, reason=str(outcome.get("reason", "")))
    return outcome


def persist_result(*, meta_ref: str, kind: str, schema_version: int, payload: dict) -> dict:
    """把一次巡检的完整结果存进元数据库。

    Args:
        meta_ref: 元数据库引用。
        kind: 结果的种类，目前只有 ``run``。
        schema_version: 结果格式版本，目前只有 ``1``。
        payload: 巡检流程输出的完整结果。

    Returns:
        存储层的结果：写入的批次数、finding 数等。

    Raises:
        InspectionError: ``SCHEMA_VERSION_UNSUPPORTED``、``UNKNOWN_PERSIST_KIND``、``PERSIST_FAILED``。
    """
    if schema_version != 1:
        raise InspectionError(ErrorCode.SCHEMA_VERSION_UNSUPPORTED, supported=[1])
    if kind != "run":
        raise InspectionError(ErrorCode.UNKNOWN_PERSIST_KIND, kind=kind)
    return _persisted(inspection_service.persist_run(payload, meta_db_ref=meta_ref))


def persist_fixes(*, meta_ref: str, schema_version: int, fixes: list[list[Any]]) -> dict:
    """把修复记录存进元数据库。

    Args:
        meta_ref: 元数据库引用。
        schema_version: 记录格式版本，目前只有 ``1``。
        fixes: 修复记录，每条按 ``dw_inspection_fixes`` 的列顺序排列。

    Returns:
        存储层的结果：写入的记录数。

    Raises:
        InspectionError: ``SCHEMA_VERSION_UNSUPPORTED``、``PERSIST_FAILED``。
    """
    if schema_version != 1:
        raise InspectionError(ErrorCode.SCHEMA_VERSION_UNSUPPORTED, supported=[1])
    return _persisted(inspection_service.persist_fixes(meta_ref, [tuple(row) for row in fixes]))


# ---------------------------------------------------------------------------
# 修复方案
# ---------------------------------------------------------------------------


def _summary(directory: Path, run_id: str) -> dict:
    """读取批次的 ``summary.json``；还没有汇总时抛错。"""
    payload = read_json(directory / "summary.json")
    if not isinstance(payload, dict):
        raise InspectionError(ErrorCode.SUMMARY_NOT_FOUND, run_id=run_id)
    return payload


def _run_db(raw: str, directory: Path) -> str:
    """解析一个已有批次的数据库：按 manifest 里记的工作空间和数据源。"""
    manifest = read_json(directory / "manifest.json")
    manifest = manifest if isinstance(manifest, dict) else {}
    workspace_id = str(manifest.get("workspace_id") or "") or None
    return resolve_db(raw, workspace_id, str(manifest.get("source_id") or ""))


def create_fix_plan(run_id: str, *, db: str = "", finding_uids: list[str] | None = None) -> dict | list:
    """为一个批次生成修复方案：运行修复技能的 ``plan`` 动作，把方案写进批次目录并返回。

    这个动作是只读的、同步等待的。

    Args:
        run_id: 批次号。
        db: 数据库引用或本地文件路径；为空时用这个批次巡检的数据库。
        finding_uids: 只为这些 finding 生成方案（最多 :data:`MAX_FINDING_UIDS` 条）；为空时是全部。

    Returns:
        修复技能输出的方案。

    Raises:
        InspectionError: ``INVALID_RUN_ID``、``RUN_NOT_FOUND``、``SUMMARY_NOT_FOUND``、``NO_FINDINGS``、
            ``DB_NOT_ALLOWED``、``SOURCE_UNAVAILABLE``、``FIX_PLAN_TIMEOUT``、``FIX_PLAN_FAILED``、
            ``FIX_PLAN_NO_JSON``、``FIX_PLAN_BAD_JSON``。
        ConnectorError、WorkspaceContextError: 数据源登记层拒绝了这个请求。
    """
    run_id = _clean_run_id(run_id)
    directory = _existing_run_dir(run_id)
    summary = _summary(directory, run_id)
    schema_findings = summary.get("schema_findings")
    data_findings = summary.get("data_findings")
    if not schema_findings and not data_findings:
        raise InspectionError(ErrorCode.NO_FINDINGS, run_id=run_id)
    # 调用方传的数据库优先，否则用批次汇总里记的数据库
    db_raw = str(db or "").strip() or str(summary.get("meta", {}).get("db", ""))
    db_ref = _run_db(db_raw, directory)
    fix_script = product_skills_dir() / "dw-anomaly-fixer" / "scripts" / "fix.py"
    cmd = [
        sys.executable,
        str(fix_script),
        "--action",
        "plan",
        "--schema-findings",
        str(schema_findings or ""),
        "--data-findings",
        str(data_findings or ""),
        "--db",
        db_ref,
        "--run-id",
        run_id,
    ]
    if finding_uids:
        cmd += ["--finding-uids", ",".join(str(uid) for uid in list(finding_uids)[:MAX_FINDING_UIDS])]
    # 修复脚本把方案写进 JIUWENSWARM_INSPECTION_ARTIFACT_DIR 指向的目录，这里指向这个批次的目录
    child_env = {**os.environ, "JIUWENSWARM_INSPECTION_ARTIFACT_DIR": str(directory)}
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            check=False,
            text=True,
            encoding="utf-8",
            cwd=str(project_root()),
            env=child_env,
            timeout=FIX_PLAN_TIMEOUT_SECONDS,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except subprocess.TimeoutExpired as exc:
        raise InspectionError(ErrorCode.FIX_PLAN_TIMEOUT, run_id=run_id) from exc
    if proc.returncode != 0:
        raise InspectionError(ErrorCode.FIX_PLAN_FAILED, run_id=run_id, detail=proc.stderr.strip()[:500])
    # 修复脚本输出的不只有结果 JSON（方案里带路径时有多行），取最外层的一对花括号
    out = proc.stdout.strip()
    start, end = out.find("{"), out.rfind("}")
    if start < 0 or end < 0:
        raise InspectionError(ErrorCode.FIX_PLAN_NO_JSON, run_id=run_id, stdout=out[:500])
    try:
        return json.loads(out[start : end + 1])
    except json.JSONDecodeError as exc:
        raise InspectionError(ErrorCode.FIX_PLAN_BAD_JSON, run_id=run_id) from exc


def _skill_capability() -> ModuleType:
    """返回产品技能公共库里的 ``capability`` 模块，用来探测表的写能力。"""
    scripts = str(product_skills_dir() / "_dw_common" / "scripts")
    if scripts not in sys.path:
        sys.path.insert(0, scripts)
    return importlib.import_module("capability")


def fix_context(run_id: str, *, finding_uids: list[str]) -> dict:
    """准备勾选的 finding 的修复上下文：涉及的表和它们的写能力、每条 finding 的要点。

    Args:
        run_id: 批次号。
        finding_uids: 要放进上下文的 finding（最多 :data:`MAX_FINDING_UIDS` 条）。

    Returns:
        数据库的类型和标识、涉及的表、每条 finding 的要点，以及没有找到的 ``finding_uid``。

    Raises:
        InspectionError: ``INVALID_RUN_ID``、``SUMMARY_NOT_FOUND``、``DB_NOT_ALLOWED``、``SOURCE_UNAVAILABLE``。
        ConnectorError、WorkspaceContextError: 数据源登记层拒绝了这个请求。
        ValueError: ``finding_uids`` 为空。
    """
    run_id = _clean_run_id(run_id)
    uids = [str(uid) for uid in finding_uids][:MAX_FINDING_UIDS]
    if not uids:
        raise ValueError("finding_uids 不能为空")
    directory = _existing_run_dir(run_id)
    summary = _summary(directory, run_id)
    want = set(uids)
    items: list[dict] = []
    tables: list[str] = []
    for key in _FINDING_INDEX_KEYS:
        index_path = summary.get(key)
        if not index_path:
            continue
        payload = read_json(Path(index_path))
        if not isinstance(payload, dict):
            continue
        for finding in payload.get("findings") or []:
            if not isinstance(finding, dict) or finding.get("finding_uid") not in want:
                continue
            obj = finding.get("object") or {}
            table = obj.get("table")
            if table and table not in tables:
                tables.append(table)
            hint = finding.get("fix_hint") or {}
            items.append({
                "finding_uid": finding.get("finding_uid"),
                "source_finding_id": finding.get("source_finding_id") or finding.get("id"),
                "dimension": key[: -len("_findings")],
                "severity": finding.get("severity"),
                "category": finding.get("category"),
                "summary": (finding.get("summary") or "")[:100],
                "strategy": hint.get("strategy"),
                "risk": hint.get("risk"),
                "subject": {"table": table, "column": obj.get("column")},
            })
    db_ref = _run_db(str(summary.get("meta", {}).get("db", "")), directory)
    spec = db_connector.parse_db_ref(db_ref) if "://" in db_ref else {"type": "sqlite"}
    try:
        identity = db_identity(db_ref)
    except Exception as exc:  # noqa: BLE001 —— 探测不到库标识时不影响上下文
        logger.warning("[fix-context] finding_identity 探测失败 db_ref=%s: %s", db_ref, exc)
        identity = ""
    capabilities: dict[str, dict] = {}
    try:
        capability = _skill_capability()
        for table in tables[:30]:
            probe = capability.compute_capability(db_ref, table)
            capabilities[table] = {
                "key_model": (((probe.get("ops") or {}).get("update") or {}).get("evidence") or {}).get("key_model"),
                "ops": {name: value["state"] for name, value in (probe.get("ops") or {}).items()},
            }
    except Exception as exc:  # noqa: BLE001 —— 能力探测失败时上下文仍然可用，只是不带能力
        logger.warning("[fix-context] capability probe failed: %s", exc)
    return {
        "run_id": run_id,
        "db_type": spec.get("type", "sqlite"),
        "db_identity": identity,
        "tables": [{"name": name, **capabilities.get(name, {})} for name in tables],
        "items": items,
        "missing_uids": sorted(want - {item["finding_uid"] for item in items}),
    }
