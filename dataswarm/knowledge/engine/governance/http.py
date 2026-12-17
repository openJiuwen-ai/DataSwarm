# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""巡检的 HTTP 接口（``/api/inspection/*``），由数据知识引擎的进程提供。

这部分代码从接口服务（``jiuwenswarm/channels/web/app_web.py``）原样搬来。
它是一个处理方法的集合：宿主处理器要提供 ``_write_json``、``_parse_query``、``_query_arg``、
``_read_body_json``（见 ``service/handler_base.py``）。

有两点和接口服务里不同：

- 查找产品技能脚本（运行巡检、生成修复方案）改用引擎自己的 ``product_skills_dir()``：
  先找运行目录里同步过去的技能，没有再用仓库里的。
- 产品对用户的数据库只读，引擎不提供「执行修复」（``fix/execute``）。请求会得到说明；
  原来的实现保留为 ``_run_fix_execute``，不再被调用。

巡检查的对象原本是 ETL 任务。数据开发删除之后它暂时没有可检查的对象，代码先保留。
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

from ..access import db_connector
from ..common import timeutil, workspace_context
from ..common.atomic_json import write_json_atomic
from ..common.paths import get_user_workspace_dir, product_skills_dir

logger = logging.getLogger(__name__)


class InspectionHandlerMixin:
    """巡检接口的处理方法，由引擎的请求处理器混入。"""

    project_root = get_user_workspace_dir()
    workspace_root = project_root / "agent"
    inspection_root = project_root / "artifact" / "inspection"
    # 训练用的示例数据库所在的目录（仓库里的产品资源）
    inspection_data_root = (Path(__file__).resolve().parents[3] / "resources" / "data").resolve()
    inspection_processes: dict[str, subprocess.Popen] = {}
    inspection_lock = threading.Lock()
    # 按数据库文件名查找训练基线。目前没有配置任何基线。
    _TRAINING_BASELINE_NAMES: dict[str, str] = {}

    @staticmethod
    def _safe_run_id(value: str) -> bool:
        return bool(value) and all(ch.isalnum() or ch in "-_" for ch in value)

    def _inspection_run_dir(self, run_id: str) -> Path | None:
        if not self._safe_run_id(run_id):
            return None
        root = self.inspection_root.resolve()
        target = (root / "runs" / run_id).resolve()
        try:
            if os.path.commonpath([str(root), str(target)]) != str(root):
                return None
        except ValueError:
            return None
        return target

    def _read_inspection_json(self, path: Path) -> dict | list | None:
        if not path.is_file():
            return None
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None

    @staticmethod
    def _write_inspection_json(path: Path, payload: dict) -> None:
        write_json_atomic(path, payload)

    def _refresh_inspection_processes(self) -> None:
        """回收已退出的 web 侧巡检子进程（只防僵尸/占位，不判状态：状态看元数据库）。"""
        with self.inspection_lock:
            finished = [run_id for run_id, process in self.inspection_processes.items() if process.poll() is not None]
            for run_id in finished:
                self.inspection_processes.pop(run_id, None)

    def _inspection_runs(self, meta_ref: str, workspace_id: str | None = None) -> list[dict]:
        """巡检批次列表：dw_inspection_runs 为状态真相源（running 超时由服务层收敛）。

        此前按 manifest 目录扫描 + 「不在本服务进程表里即孤儿」改写状态，会把
        对话触发的巡检（Agent 的 bash 子进程，不归本服务跟踪）误标 failed，
        终态 manifest 落地后又变成功——即状态漂移的那次 bug，故一并移除。
        """
        from dataswarm.knowledge.engine.governance import inspection_service

        return inspection_service.list_runs(meta_ref, workspace_id=workspace_id or None)

    def _handle_run_session_binding_post(self, parsed, path: str) -> None:
        """写批次的会话绑定：治理助手会话，或标记发起会话已删除。"""
        parts = path.split("/")
        run_id = parts[4] if len(parts) == 6 else ""
        if not run_id or not self._safe_run_id(run_id):
            self._write_json(400, {"error": "invalid_run_id"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0") or "0")
            body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
        except ValueError:
            self._write_json(400, {"error": "invalid_json"})
            return
        sid = str(body.get("session_id", "") if isinstance(body, dict) else "").strip()
        if not sid:
            self._write_json(400, {"error": "session_id_required"})
            return
        meta_ref, meta_err = self._inspection_meta_ref(
            (self._parse_query(parsed.query).get("workspace_id") or "").strip() or None
        )
        if meta_err or not meta_ref:
            self._write_json(400, {"error": meta_err or "metadata_db_not_configured"})
            return
        from dataswarm.knowledge.engine.governance import inspection_service

        if path.endswith("/assistant-session"):
            out = inspection_service.bind_assistant_session(meta_ref, run_id, sid)
        else:
            out = inspection_service.mark_origin_session_deleted(meta_ref, run_id, sid)
        if out.get("status") != "ok":
            self._write_json(500, {"error": "session_binding_failed", "detail": out.get("reason", "")})
            return
        out.pop("status", None)
        self._write_json(200, out)

    def _handle_inspection_api_get(self, parsed) -> None:
        path = parsed.path.rstrip("/")
        query = self._parse_query(parsed.query)
        if path == "/api/inspection/runs":
            ws_filter = (query.get("workspace_id") or "").strip() or None
            meta_ref, meta_err = self._inspection_meta_ref(ws_filter)
            if meta_err:
                self._write_json(400, {"error": meta_err})
                return
            try:
                runs = self._inspection_runs(meta_ref, ws_filter)
            except Exception as exc:  # noqa: BLE001 —— 元库不可用大声失败，不静默空列表
                self._write_json(500, {"error": "inspection_runs_query_failed", "detail": str(exc)[:300]})
                return
            self._write_json(200, {"runs": runs})
            return

        parts = path.split("/")
        if len(parts) >= 5 and parts[:4] == ["", "api", "inspection", "runs"]:
            run_id = parts[4]
            run_dir = self._inspection_run_dir(run_id)
            if run_dir is None:
                self._write_json(400, {"error": "invalid_run_id"})
                return
            # 显式子路径：仅 /runs/{id}/manifest 返回 manifest；/runs/{id} 返回 summary。
            # 未知子路径返回 404，不静默回退到 manifest。
            if len(parts) == 5:
                filename = "summary.json"
            elif len(parts) == 6 and parts[5] == "manifest":
                filename = "manifest.json"
            else:
                self._write_json(404, {"error": "not_found"})
                return
            payload = self._read_inspection_json(run_dir / filename)
            if payload is None:
                self._write_json(404, {"error": "run_not_found", "run_id": run_id})
                return
            self._write_json(200, payload)
            return

        # findings 列表检索：GET /api/inspection/findings?run_id=&q=&limit=（方案 §4 G9）
        # 区别于单条惰性加载 GET /api/inspection/findings/{uid}（下面 dimension.startswith("findings/")）。
        if path == "/api/inspection/findings":
            run_id = query.get("run_id", "")
            if not run_id:
                self._write_json(400, {"error": "run_id_required"})
                return
            try:
                from dataswarm.knowledge.engine.governance import inspection_service

                meta_ref, meta_err = self._inspection_meta_ref(query.get("workspace_id") or None)
                if meta_err:
                    self._write_json(400, {"error": meta_err})
                    return
                limit = int(query.get("limit", "20"))
                q = query.get("q") or None
                selector = query.get("selector") or None
                rows = inspection_service.query_findings(meta_ref, run_id, selector=selector, keyword=q, limit=limit)
                self._write_json(200, {"findings": rows, "run_id": run_id})
                return
            except ValueError:
                self._write_json(400, {"error": "invalid_limit"})
                return

        dimension = path.removeprefix("/api/inspection/")
        # 修复方案读取：GET /api/inspection/fix/plan?run_id=...
        # fix_plan 由 POST /fix/plan 落在该 run 的目录下（fix.py 读 JIUWENSWARM_INSPECTION_ARTIFACT_DIR 环境变量），
        # 按 mtime 取最新一份，并校验 meta.run_id 匹配，防串批次。
        if dimension == "fix/plan":
            run_id = query.get("run_id", "")
            if not run_id:
                self._write_json(400, {"error": "run_id_required"})
                return
            run_dir = self._inspection_run_dir(run_id)
            if run_dir is None or not run_dir.is_dir():
                self._write_json(404, {"error": "run_not_found", "run_id": run_id})
                return
            candidates = list(run_dir.glob("fix_plan_*.json"))
            target = max(candidates, key=lambda p: p.stat().st_mtime) if candidates else None
            if target is None:
                self._write_json(404, {"error": "fix_plan_not_found", "run_id": run_id})
                return
            payload = self._read_inspection_json(target)
            if payload is None:
                self._write_json(404, {"error": "fix_plan_not_found", "run_id": run_id})
                return
            self._write_json(200, payload)
            return
        # finding 明细惰性加载：GET /api/inspection/findings/<uid>?run_id=...
        # 库优先（dw_inspection_findings），缺失时回退扫描该 run 的产物文件。
        if dimension.startswith("findings/"):
            uid = dimension[len("findings/") :].strip("/")
            run_id = query.get("run_id", "")
            if not uid or not run_id:
                self._write_json(400, {"error": "run_id_and_uid_required"})
                return
            run_dir = self._inspection_run_dir(run_id)
            if run_dir is None or not run_dir.is_dir():
                self._write_json(404, {"error": "run_not_found", "run_id": run_id})
                return
            detail = self._finding_detail_service(run_id, run_dir, uid)
            if detail is None:
                self._write_json(404, {"error": "finding_not_found", "run_id": run_id, "uid": uid})
                return
            self._write_json(200, detail)
            return

        dimension_prefixes = {
            "schema": "schema_",
            "data": "data_",
            "zscore": "zscore_",
            "lineage": "lineage_",
            "column-lineage": "column_lineage_",
            "root-cause": "root_cause_",
            "metric": "metric_",
            "task": "task_",
        }
        if dimension in dimension_prefixes:
            run_id = query.get("run_id", "")
            if not run_id:
                # 强制显式传 run_id，避免前端漏传时静默返回别的 run 数据（不串批次契约）。
                self._write_json(400, {"error": "run_id_required"})
                return
            run_dir = self._inspection_run_dir(run_id)
            if run_dir is None or not run_dir.is_dir():
                self._write_json(404, {"error": "run_not_found", "run_id": run_id})
                return
            prefix = dimension_prefixes[dimension]
            # 用 mtime 选最新产物，不依赖文件名字典序（防多批次/重试后缀时选错）。
            candidates = list(run_dir.glob(f"{prefix}*.json"))
            target = max(candidates, key=lambda p: p.stat().st_mtime) if candidates else None
            if target is None:
                self._write_json(404, {"error": "artifact_not_found", "dimension": dimension, "run_id": run_id})
                return
            payload = self._read_inspection_json(target)
            if payload is None:
                self._write_json(404, {"error": "artifact_not_found", "dimension": dimension, "run_id": run_id})
                return
            self._write_json(200, payload)
            return
        self._write_json(404, {"error": "not_found"})

    @classmethod
    def _inspection_db_allowed(cls, path: Path) -> bool:
        if path.suffix.lower() not in {".db", ".sqlite", ".sqlite3"}:
            return False
        allowed_roots = [
            cls.inspection_root.resolve(),
            cls.workspace_root.resolve(),
            cls.inspection_data_root.resolve(),
        ]
        for root in allowed_roots:
            try:
                if os.path.commonpath([str(root), str(path.resolve())]) == str(root):
                    return True
            except ValueError:
                continue
        return False

    @classmethod
    def _default_inspection_baseline(cls, db: Path) -> Path | None:
        baseline_name = cls._TRAINING_BASELINE_NAMES.get(db.name.lower())
        if not baseline_name:
            return None
        candidate = db.with_name(baseline_name)
        return candidate if candidate.is_file() and cls._inspection_db_allowed(candidate) else None

    @staticmethod
    def _resolve_inspection_db(raw: str, workspace_id: str | None = None, source_id: str = ""):
        """Resolve the registered source before any inspection business access."""
        from dataswarm.knowledge.engine.datasource.access import resolve_source

        try:
            requested = f"sqlite://{raw}" if raw and "://" not in raw else raw
            ref = str(resolve_source(source_id, requested, workspace_id).row["db_ref"])
        except Exception as exc:
            return None, getattr(exc, "code", "source_unavailable")
        if ref.startswith("sqlite://"):
            path = Path(db_connector.parse_db_ref(ref)["path"]).expanduser().resolve()
            if not path.is_file() or not InspectionHandlerMixin._inspection_db_allowed(path):
                return None, "db_not_allowed"
            return str(path), None
        return ref, None

    @staticmethod
    def _inspection_meta_ref(workspace_id: str | None = None):
        """解析巡检落库/查询的目标元数据库（多工作空间：当前工作空间元库）。

        返回 (meta_ref, None) 或 (None, error_code)。
        多工作空间缺上下文返回 WORKSPACE_CONTEXT_REQUIRED（决策八-1），不静默兜底。
        """
        try:
            ref = workspace_context.metadata_db_ref(workspace_id)
            if ref:
                return ref, None
        except workspace_context.WorkspaceContextRequired as exc:
            return None, exc.code
        except Exception as exc:
            logger.debug("[inspection] 工作空间元库解析失败 workspace_id=%s，回退全局元库: %s", workspace_id, exc)
            pass
        try:
            ref = db_connector.metadata_db_ref()
        except Exception:
            ref = None
        return (ref, None) if ref else (None, "metadata_db_not_configured")

    def _handle_inspection_api_post(self, parsed) -> None:
        path = parsed.path.rstrip("/")
        # 修复方案生成：调 dw-anomaly-fixer plan（只读，同步等待 <30s）。
        # body: { run_id, db }。后端从该 run 的 summary.json 取 schema_findings/data_findings 路径。
        if path == "/api/inspection/fix/plan":
            self._handle_fix_plan_post(parsed)
            return
        if path == "/api/inspection/fix/context":
            self._handle_fix_context_post(parsed)
            return
        if path == "/api/inspection/fix/execute":
            self._handle_fix_execute_post(parsed)
            return
        # 巡检结果落库：POST /api/inspection/persist（方案 §4）
        # body: {kind:"run"|"findings", schema_version, payload}
        if path == "/api/inspection/persist":
            self._handle_inspection_persist_post(parsed)
            return
        # 修复记录落库：POST /api/inspection/fix/persist（方案 §4，fix.py 的 _persist_fix_rows 上收）
        # body: {schema_version, run_id, fixes:[tuple...]}
        if path == "/api/inspection/fix/persist":
            self._handle_inspection_fix_persist_post(parsed)
            return
        # 补绑发起会话：POST /api/inspection/runs/{run_id}/bind-session，body { session_id }
        # 对话触发巡检时 env 注入不可靠，前端在治理页选中该 run 且无 session_id 时用当前会话补绑，
        # 用于追溯巡检来源。
        if path.startswith("/api/inspection/runs/") and path.endswith("/bind-session"):
            run_id = path.split("/")[4]
            try:
                length = int(self.headers.get("Content-Length", "0") or "0")
                body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
            except ValueError:
                self._write_json(400, {"error": "invalid_json"})
                return
            sid = str(body.get("session_id", "")).strip()
            if not run_id or not self._safe_run_id(run_id):
                self._write_json(400, {"error": "invalid_run_id"})
                return
            run_dir = self._inspection_run_dir(run_id)
            manifest_path = (run_dir / "manifest.json") if run_dir else None
            manifest = self._read_inspection_json(manifest_path) if manifest_path else None
            if not isinstance(manifest, dict) or not sid:
                self._write_json(400, {"error": "bad_bind_session_request"})
                return
            manifest["session_id"] = sid
            self._write_inspection_json(manifest_path, manifest)
            # 批次列表以 dw_inspection_runs 为准，DB 侧同步补绑（失败仅告警，manifest 已落）
            try:
                from dataswarm.knowledge.engine.governance import inspection_service

                meta_ref, meta_err = self._inspection_meta_ref(
                    (self._parse_query(parsed.query).get("workspace_id") or "").strip() or None
                )
                if not meta_err and meta_ref:
                    inspection_service.bind_session(meta_ref, run_id, sid)
            except Exception as exc:  # noqa: BLE001 —— 补绑失败不阻塞查看
                logger.warning("[inspection][warn] 会话补绑落库失败 run=%s: %s", run_id, exc)
            self._write_json(200, {"run_id": run_id, "session_id": sid})
            return
        # 治理助手会话：POST /api/inspection/runs/{run_id}/assistant-session，body { session_id }
        # 发起会话已删除：POST /api/inspection/runs/{run_id}/origin-session-deleted，body { session_id }
        if path.startswith("/api/inspection/runs/") and path.endswith(
            ("/assistant-session", "/origin-session-deleted")
        ):
            self._handle_run_session_binding_post(parsed, path)
            return
        if path != "/api/inspection/runs":
            self._write_json(404, {"error": "not_found"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0") or "0")
            body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
        except ValueError:
            self._write_json(400, {"error": "invalid_json"})
            return
        source_id = str(body.get("source_id", "")).strip()
        db_ref, db_err = self._resolve_inspection_db(
            str(body.get("db", "")), str(body.get("workspace_id", "")).strip() or None, source_id
        )
        if db_err:
            status = 403 if db_err in ("db_not_allowed", "db_ref_not_allowed", "DB_REF_NOT_ALLOWED") else 400
            self._write_json(status, {"error": db_err})
            return
        workspace_id = str(body.get("workspace_id", "")).strip()
        baseline_db = None
        # 仅本地 sqlite 需要干净基线（doris/mysql 由 schema_inspect 自举基线快照）。
        if "://" not in db_ref:
            baseline_db_raw = str(body.get("baseline_db", "")).strip()
            baseline_db = Path(baseline_db_raw).expanduser().resolve() if baseline_db_raw else None
            if baseline_db and (not baseline_db.is_file() or not self._inspection_db_allowed(baseline_db)):
                self._write_json(403, {"error": "baseline_db_not_allowed"})
                return
            baseline_path = self.inspection_root / "baselines" / f"{Path(db_ref).stem}.json"
            if baseline_db is None and not baseline_path.is_file():
                self._write_json(400, {"error": "baseline_db_required_for_first_run"})
                return
        session_id = str(body.get("session_id", "")).strip()  # 关联发起巡检的会话，供修复时复用上下文

        self._refresh_inspection_processes()
        # 整体进锁：active 检查 + run_id 生成 + manifest 写入 + Popen + 进程登记原子完成，
        # 消除"两并发 POST 同时通过 active 检查、同时起进程"的 TOCTOU 竞态（§6 最多一个活动巡检）。
        with self.inspection_lock:
            active = [rid for rid, process in self.inspection_processes.items() if process.poll() is None]
            if active:
                self._write_json(409, {"error": "inspection_already_running", "run_id": active[0]})
                return
            run_id = time.strftime("%Y%m%d_%H%M%S") + "_" + uuid.uuid4().hex[:8]
            run_dir = self._inspection_run_dir(run_id)
            if run_dir is None:
                self._write_json(400, {"error": "invalid_run_id"})
                return
            run_dir.mkdir(parents=True, exist_ok=False)
            started_at = timeutil.now_iso()
            manifest = {
                "run_id": run_id,
                "status": "queued",
                "db": db_ref,
                "source_id": source_id,
                "workspace_id": workspace_id,
                "started_at": started_at,
                "artifact_dir": str(run_dir),
                "governance_url": f"/governance/overview?run_id={run_id}",
                "session_id": session_id,
                "errors": [],
            }
            self._write_inspection_json(run_dir / "manifest.json", manifest)
            # 起跑登记：dw_inspection_runs 落 queued 行（列表以库为准，run_pipeline
            # 起来后会覆盖为 running / 终态）；登记失败不阻断发起。
            try:
                from dataswarm.knowledge.engine.governance import inspection_service

                meta_ref, meta_err = self._inspection_meta_ref(workspace_id or None)
                if meta_err or not meta_ref:
                    raise RuntimeError(meta_err or "metadata_db_not_configured")
                inspection_service.persist_run(
                    {
                        "meta": {
                            "run_id": run_id,
                            "db": db_ref,
                            "run_at": started_at,
                            "session_id": session_id,
                            "workspace_id": workspace_id,
                            "artifact_dir": str(run_dir),
                        },
                        "status": "queued",
                    },
                    meta_db_ref=meta_ref,
                )
            except Exception as exc:  # noqa: BLE001 —— 登记失败仅告警
                logger.warning("[inspection][warn] 起跑登记失败 run=%s: %s", run_id, exc)
            pipeline = product_skills_dir() / "dw-inspection-orchestrator" / "scripts" / "run_pipeline.py"
            cmd = [
                sys.executable,
                str(pipeline),
                "--db",
                db_ref,
                "--run-id",
                run_id,
                "--artifact-root",
                str(self.inspection_root),
                "--zscore-no-scan-all",
            ]
            # LLM 解读默认开（与 run_pipeline --ai-report 默认值一致）；
            # query 参数 ai=0/false 显式关闭
            if self._parse_query(parsed.query).get("ai") in ("0", "false"):
                cmd += ["--no-ai-report"]
            if session_id:
                cmd += ["--session-id", session_id]
            if workspace_id:
                cmd += ["--workspace-id", workspace_id]
            if baseline_db:
                cmd += ["--baseline-db", str(baseline_db)]
            stdout_file = (run_dir / "stdout.log").open("w", encoding="utf-8")
            stderr_file = (run_dir / "stderr.log").open("w", encoding="utf-8")
            child_env = os.environ.copy()
            if session_id:
                child_env["JIUWENSWARM_SESSION_ID"] = session_id
            if workspace_id:
                child_env["JIUWENSWARM_WORKSPACE_ID"] = workspace_id
            try:
                process = subprocess.Popen(
                    cmd,
                    stdout=stdout_file,
                    stderr=stderr_file,
                    cwd=str(self.project_root),
                    env=child_env,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            except Exception:
                # Popen 失败：关 fd、改 manifest 为 failed，不留下挂起的 queued 批次
                # （DB 侧同步收敛，否则要等超时才从 running/queued 翻面）。
                stdout_file.close()
                stderr_file.close()
                manifest["status"] = "failed"
                manifest["finished_at"] = timeutil.now_iso()
                manifest["errors"] = [f"failed to start pipeline: {sys.exc_info()[1]}"]
                self._write_inspection_json(run_dir / "manifest.json", manifest)
                try:
                    from dataswarm.knowledge.engine.governance import inspection_service

                    meta_ref, meta_err = self._inspection_meta_ref(workspace_id or None)
                    if not meta_err and meta_ref:
                        inspection_service.persist_run(
                            {
                                "meta": {
                                    "run_id": run_id,
                                    "db": db_ref,
                                    "run_at": started_at,
                                    "session_id": session_id,
                                    "workspace_id": workspace_id,
                                    "artifact_dir": str(run_dir),
                                },
                                "status": "failed",
                                "finished_at": manifest["finished_at"],
                                "errors": manifest["errors"],
                            },
                            meta_db_ref=meta_ref,
                        )
                except Exception as exc:  # noqa: BLE001 —— 收敛失败仅告警
                    logger.warning("[inspection][warn] 起跑失败收敛失败 run=%s: %s", run_id, exc)
                self._write_json(
                    500, {"error": "pipeline_start_failed", "run_id": run_id, "detail": str(sys.exc_info()[1])}
                )
                return
            finally:
                stdout_file.close()
                stderr_file.close()
            self.inspection_processes[run_id] = process
        self._write_json(
            202,
            {
                "run_id": run_id,
                "status": "queued",
                "session_id": session_id,
                "manifest": f"/api/inspection/runs/{run_id}/manifest",
                "governance_url": f"/governance/overview?run_id={run_id}",
            },
        )

    def _handle_inspection_persist_post(self, parsed) -> None:
        """POST /api/inspection/persist —— 巡检结果落库（方案 §4）。

        body: {kind:"run"|"findings", schema_version:1, payload}
        kind=run → inspection_service.persist_run(payload, meta_db_ref=...)
        kind=findings → 批量 findings 落库（payload 含 run_id + findings 列表）
        """
        try:
            body = self._read_body_json()
        except ValueError:
            self._write_json(400, {"error": "invalid_json"})
            return
        sv = body.get("schema_version")
        if sv != 1:
            self._write_json(400, {"error": "unsupported_schema_version", "supported": [1]})
            return
        kind = body.get("kind", "")
        payload = body.get("payload") or {}
        try:
            from dataswarm.knowledge.engine.governance import inspection_service

            meta_ref, meta_err = self._inspection_meta_ref(str(body.get("workspace_id", "")).strip() or None)
            if meta_err:
                self._write_json(400, {"error": meta_err})
                return
            if kind == "run":
                out = inspection_service.persist_run(payload, meta_db_ref=meta_ref)
            else:
                self._write_json(400, {"error": "unknown_kind", "kind": kind})
                return
            status = 200 if out.get("status") == "ok" else 500
            self._write_json(status, out)
        except Exception as exc:
            self._write_json(500, {"error": "internal_error", "detail": str(exc)})

    def _handle_inspection_fix_persist_post(self, parsed) -> None:
        """POST /api/inspection/fix/persist —— 修复记录落库（方案 §4，fix.py 的 _persist_fix_rows 上收）。

        body: {schema_version:1, run_id, fixes:[tuple...]}
        """
        try:
            body = self._read_body_json()
        except ValueError:
            self._write_json(400, {"error": "invalid_json"})
            return
        if body.get("schema_version") != 1:
            self._write_json(400, {"error": "unsupported_schema_version", "supported": [1]})
            return
        fixes = body.get("fixes") or []
        if not isinstance(fixes, list):
            self._write_json(400, {"error": "fixes_must_be_list"})
            return
        try:
            from dataswarm.knowledge.engine.governance import inspection_service

            meta_ref, meta_err = self._inspection_meta_ref(str(body.get("workspace_id", "")).strip() or None)
            if meta_err:
                self._write_json(400, {"error": meta_err})
                return
            out = inspection_service.persist_fixes(meta_ref, [tuple(f) for f in fixes])
            status = 200 if out.get("status") == "ok" else 500
            self._write_json(status, out)
        except Exception as exc:
            self._write_json(500, {"error": "internal_error", "detail": str(exc)})

    def _handle_fix_plan_post(self, parsed) -> None:
        """POST /api/inspection/fix/plan —— 调 dw-anomaly-fixer plan 生成修复方案。

        body: { run_id, db }。从该 run 的 summary.json 取 schema_findings/data_findings 路径，
        设 child_env 把 fix_plan 落到 runs/<run_id>/ 下（fix.py 读 JIUWENSWARM_INSPECTION_ARTIFACT_DIR）。
        plan 是同步只读（<30s），subprocess.run 等待后直接返回 plan 结果。
        """
        try:
            length = int(self.headers.get("Content-Length", "0") or "0")
            body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
        except ValueError:
            self._write_json(400, {"error": "invalid_json"})
            return
        run_id = str(body.get("run_id", "")).strip()
        if not run_id or not self._safe_run_id(run_id):
            self._write_json(400, {"error": "invalid_run_id"})
            return
        run_dir = self._inspection_run_dir(run_id)
        if run_dir is None or not run_dir.is_dir():
            self._write_json(404, {"error": "run_not_found", "run_id": run_id})
            return
        # 从 summary.json 取 findings 路径（run_pipeline 落盘时带 schema_findings/data_findings）
        summary = self._read_inspection_json(run_dir / "summary.json")
        if not isinstance(summary, dict):
            self._write_json(404, {"error": "summary_not_found", "run_id": run_id})
            return
        schema_findings = summary.get("schema_findings")
        data_findings = summary.get("data_findings")
        if not schema_findings and not data_findings:
            self._write_json(400, {"error": "no_findings_in_summary", "run_id": run_id})
            return
        # db 解析：body 传的 db 优先，否则用 summary.meta.db；支持 config db-ref（doris://）
        db_raw = str(body.get("db", "")).strip()
        if not db_raw:
            db_raw = str(summary.get("meta", {}).get("db", ""))
        manifest = self._read_inspection_json(run_dir / "manifest.json") or {}
        db_ref, db_err = self._resolve_inspection_db(
            db_raw, str(manifest.get("workspace_id") or "") or None, str(manifest.get("source_id") or "")
        )
        if db_err:
            status = 403 if db_err in ("db_not_allowed", "db_ref_not_allowed") else 400
            self._write_json(status, {"error": db_err})
            return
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
        uid_list = body.get("finding_uids") or []
        if isinstance(uid_list, list) and uid_list:
            cmd += ["--finding-uids", ",".join(str(u) for u in uid_list[:200])]
        child_env = {**os.environ, "JIUWENSWARM_INSPECTION_ARTIFACT_DIR": str(run_dir)}
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                cwd=str(self.project_root),
                env=child_env,
                timeout=120,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except subprocess.TimeoutExpired:
            self._write_json(504, {"error": "fix_plan_timeout", "run_id": run_id})
            return
        if proc.returncode != 0:
            self._write_json(500, {"error": "fix_plan_failed", "run_id": run_id, "detail": proc.stderr.strip()[:500]})
            return
        # fix.py 输出 path-mode JSON（最后一行），解析后回传
        out = proc.stdout.strip()
        start, end = out.find("{"), out.rfind("}")
        if start < 0 or end < 0:
            self._write_json(500, {"error": "fix_plan_no_json", "run_id": run_id, "stdout": out[:500]})
            return
        try:
            result = json.loads(out[start : end + 1])
        except json.JSONDecodeError:
            self._write_json(500, {"error": "fix_plan_bad_json", "run_id": run_id})
            return
        self._write_json(200, result)

    def _inspection_skill_paths(self) -> dict:
        """skill 侧共享模块定位（仅 _dw_common capability；inspection_persist 已上收服务端）。"""
        res = product_skills_dir()
        d = str(res / "_dw_common" / "scripts")
        if d not in sys.path:
            sys.path.insert(0, d)
        import importlib

        return {"capability": importlib.import_module("capability")}

    def _finding_detail_service(self, run_id: str, run_dir: Path, uid: str):
        """库优先读 finding 明细；缺失回退扫描 run 目录产物文件。

        落库/检索经服务端 inspection_service（方案 §4），不再 import skill 目录的
        inspection_persist.py。
        """
        from dataswarm.knowledge.engine.governance import inspection_service

        meta_ref = None
        try:
            meta_ref, _err = self._inspection_meta_ref(None)
        except Exception:
            meta_ref = None
        if meta_ref:
            try:
                row = inspection_service.get_finding_detail(meta_ref, run_id, uid)
                if row:
                    return {"run_id": run_id, "source": "db", "dimension": row.get("dimension"), "finding": row}
            except Exception as exc:
                logger.warning("[findings] db read failed (%s), fallback to file", exc)
        skip_prefix = ("manifest", "summary", "fix_plan", "fix_execution")
        for f in sorted(run_dir.glob("*_*.json")):
            if any(f.name.startswith(k) for k in skip_prefix):
                continue
            payload = self._read_inspection_json(f)
            if not isinstance(payload, dict):
                continue
            dim_key = f.name.split("_")[0]
            for item in payload.get("findings") or []:
                if isinstance(item, dict) and item.get("finding_uid") == uid:
                    return {"run_id": run_id, "source": "file", "dimension": dim_key, "finding": item}
        return None

    def _handle_fix_context_post(self, parsed) -> None:
        """POST /api/inspection/fix/context —— 勾选子集的紧凑修复上下文。"""
        try:
            body = self._read_body_json()
        except ValueError:
            self._write_json(400, {"error": "invalid_json"})
            return
        run_id = str(body.get("run_id", "")).strip()
        uids = [str(u) for u in (body.get("finding_uids") or [])][:200]
        if not run_id or not uids or not self._safe_run_id(run_id):
            self._write_json(400, {"error": "invalid_request"})
            return
        run_dir = self._inspection_run_dir(run_id)
        summary = self._read_inspection_json(run_dir / "summary.json") if run_dir else None
        if not isinstance(summary, dict):
            self._write_json(404, {"error": "summary_not_found", "run_id": run_id})
            return
        idx_keys = (
            "schema_findings",
            "data_findings",
            "zscore_findings",
            "lineage_findings",
            "column_lineage_findings",
            "root_cause_findings",
            "metric_findings",
            "task_findings",
        )
        want = set(uids)
        items, tables = [], []
        for key in idx_keys:
            pth = summary.get(key)
            if not pth:
                continue
            payload = self._read_inspection_json(Path(pth))
            if not isinstance(payload, dict):
                continue
            for f in payload.get("findings") or []:
                if not isinstance(f, dict) or f.get("finding_uid") not in want:
                    continue
                obj = f.get("object") or {}
                tbl = obj.get("table")
                if tbl and tbl not in tables:
                    tables.append(tbl)
                hint = f.get("fix_hint") or {}
                items.append(
                    {
                        "finding_uid": f.get("finding_uid"),
                        "source_finding_id": f.get("source_finding_id") or f.get("id"),
                        "dimension": key[: -len("_findings")],
                        "severity": f.get("severity"),
                        "category": f.get("category"),
                        "summary": (f.get("summary") or "")[:100],
                        "strategy": hint.get("strategy"),
                        "risk": hint.get("risk"),
                        "subject": {"table": tbl, "column": obj.get("column")},
                    }
                )
        db_raw = str(summary.get("meta", {}).get("db", ""))
        manifest = self._read_inspection_json(run_dir / "manifest.json") or {}
        db_ref, db_err = self._resolve_inspection_db(
            db_raw, str(manifest.get("workspace_id") or "") or None, str(manifest.get("source_id") or "")
        )
        if db_err:
            status_code = 403 if db_err in ("db_not_allowed", "db_ref_not_allowed") else 400
            self._write_json(status_code, {"error": db_err})
            return
        spec = db_connector.parse_db_ref(db_ref) if "://" in db_ref else {"type": "sqlite"}
        ident_str = ""
        try:
            from ..common.finding_identity import db_identity as _dbi

            ident_str = _dbi(db_ref)
        except Exception as exc:
            logger.warning("[fix-context] finding_identity 探测失败 db_ref=%s: %s", db_ref, exc)
            pass
        capabilities = {}
        try:
            cap_mod = self._inspection_skill_paths()["capability"]
            for tbl in tables[:30]:
                c = cap_mod.compute_capability(db_ref, tbl)
                capabilities[tbl] = {
                    "key_model": (((c.get("ops") or {}).get("update") or {}).get("evidence") or {}).get("key_model"),
                    "ops": {k: v["state"] for k, v in (c.get("ops") or {}).items()},
                }
        except Exception as exc:
            logger.warning("[fix-context] capability probe failed: %s", exc)
        self._write_json(
            200,
            {
                "run_id": run_id,
                "db_type": spec.get("type", "sqlite"),
                "db_identity": ident_str,
                "tables": [{"name": n, **capabilities.get(n, {})} for n in tables],
                "items": items,
                "missing_uids": sorted(want - {i["finding_uid"] for i in items}),
            },
        )

    def _handle_fix_execute_post(self, parsed) -> None:
        """POST /api/inspection/fix/execute —— 产品对用户的数据库只读，引擎不提供执行修复。"""
        self._write_json(403, {"error": "read_only", "detail": "产品对用户的数据库只读，不提供执行修复"})

    def _run_fix_execute(self, parsed) -> None:
        """执行修复的原实现（校验路径和 digest 之后调用修复技能）。

        产品对用户的数据库只读，引擎不提供「执行修复」这个接口，所以这段实现不再被调用。
        代码保留在这里，将来重新设计治理功能时参考。
        """
        try:
            body = self._read_body_json()
        except ValueError:
            self._write_json(400, {"error": "invalid_json"})
            return
        run_id = str(body.get("run_id", "")).strip()
        plan_path = Path(str(body.get("plan_path", "")))
        confirm = [u for u in (body.get("confirm_item_uids") or []) if str(u).strip()][:200]
        expect_digest = str(body.get("plan_digest", "")).strip()
        if not run_id or not confirm or not self._safe_run_id(run_id):
            self._write_json(400, {"error": "invalid_request"})
            return
        run_dir = self._inspection_run_dir(run_id)
        if run_dir is None or not run_dir.is_dir():
            self._write_json(404, {"error": "run_not_found", "run_id": run_id})
            return
        try:
            resolved = plan_path.expanduser().resolve()
            resolved.relative_to(run_dir.resolve())
        except (ValueError, OSError):
            self._write_json(403, {"error": "plan_path_outside_run"})
            return
        if not resolved.is_file():
            self._write_json(404, {"error": "plan_not_found"})
            return
        plan_doc = self._read_inspection_json(resolved)
        meta_digest = str(((plan_doc or {}).get("meta") or {}).get("plan_digest", ""))
        if expect_digest and meta_digest != expect_digest:
            self._write_json(409, {"error": "plan_digest_mismatch"})
            return
        summary = self._read_inspection_json(run_dir / "summary.json")
        db_raw = str(body.get("db", "")).strip() or str((summary or {}).get("meta", {}).get("db", ""))
        manifest = self._read_inspection_json(run_dir / "manifest.json") or {}
        db_ref, db_err = self._resolve_inspection_db(
            db_raw, str(manifest.get("workspace_id") or "") or None, str(manifest.get("source_id") or "")
        )
        if db_err:
            status_code = 403 if db_err in ("db_not_allowed", "db_ref_not_allowed", "DB_REF_NOT_ALLOWED") else 400
            self._write_json(status_code, {"error": db_err})
            return
        workspace_id = str(body.get("workspace_id", "")).strip()
        fix_script = product_skills_dir() / "dw-anomaly-fixer" / "scripts" / "fix.py"
        cmd = [
            sys.executable,
            str(fix_script),
            "--action",
            "execute",
            "--plan",
            str(resolved),
            "--db-ref",
            db_ref,
            "--confirm-item-uids",
            ",".join(confirm),
            "--run-id",
            run_id,
        ]
        child_env = {**os.environ, "JIUWENSWARM_INSPECTION_ARTIFACT_DIR": str(run_dir)}
        if workspace_id:
            child_env["JIUWENSWARM_WORKSPACE_ID"] = workspace_id
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                cwd=str(self.project_root),
                env=child_env,
                timeout=120,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except subprocess.TimeoutExpired:
            self._write_json(504, {"error": "fix_execute_timeout", "run_id": run_id})
            return
        out = proc.stdout.strip()
        start, end = out.find("{"), out.rfind("}")
        if proc.returncode != 0 or start < 0:
            self._write_json(
                500, {"error": "fix_execute_failed", "run_id": run_id, "detail": (proc.stderr.strip() or out)[:600]}
            )
            return
        try:
            result = json.loads(out[start : end + 1])
        except json.JSONDecodeError:
            self._write_json(500, {"error": "fix_execute_bad_json", "stdout": out[:500]})
            return
        self._write_json(200, {**result, "plan_path": str(resolved), "plan_digest": meta_digest})
