# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""HTTP API for the analysis data-plane（/api/dataagent/analysis/*）。

仿 semantic/api.py：is_route 前缀判定 + handle_get/handle_post 分发；
workspace 上下文由 dataagent/api.py 的 _with_workspace 统一安装。
"""

from __future__ import annotations

import logging

logger = logging.getLogger(__name__)

_PREFIX = "/api/dataagent/analysis"


def is_route(path: str) -> bool:
    """Return whether a path belongs to analysis APIs."""
    return path.startswith(_PREFIX)


def _split(path: str) -> list[str]:
    return path[len(_PREFIX) :].rstrip("/").split("/")


def handle_get(handler, parsed) -> None:
    """GET 分发：``sessions``（列表）与 ``sessions/{id}``（manifest 详情）。"""
    parts = _split(parsed.path)
    try:
        if len(parts) == 2 and parts[1] == "efforts":
            handler._write_json(200, list_efforts())
            return
        if len(parts) == 2 and parts[1] == "sessions":
            owner = handler._query_arg(parsed, "session_id") or ""
            if owner:
                from . import task_store, trace_view

                handler._write_json(
                    200,
                    {
                        "sessions": [
                            trace_view.detail(state)
                            for state in task_store.list_states(limit=20, owner_session_id=owner)
                        ]
                    },
                )
            else:
                handler._write_json(200, list_sessions())
            return
        if len(parts) == 3 and parts[1] == "sessions":
            from urllib.parse import unquote

            manifest = get_session(unquote(parts[2]))
            handler._write_json(200 if manifest else 404, manifest or {"error": "not_found"})
            return
    except (TypeError, ValueError) as exc:
        handler._write_json(400, {"error": "bad_request", "detail": str(exc)})
        return
    except Exception as exc:  # noqa: BLE001
        logger.exception("analysis GET %s 处理失败", parsed.path)
        handler._write_json(500, {"error": "internal_error", "detail": str(exc)})
        return
    handler._write_json(404, {"error": "not_found"})


def list_sessions() -> dict:
    """分析会话列表（按创建时间倒序，供追踪页评审入口）。

    Returns:
        ``{"sessions": [{analysis_id,question,status,task_count,completed_tasks,
        current_stage,revision,usage,limits,increment_batches}]}``。
    """
    from . import task_store, trace_view

    return {"sessions": [trace_view.summary(state) for state in task_store.list_states()]}


def list_efforts() -> dict:
    """三档分析强度的预算上限（供选择器浮层展示，真值取自 effort.PROFILES）。

    Returns:
        ``{"efforts": [{name, max_tasks, max_query_attempts, max_sql, max_model_calls,
        max_model_tokens, max_concurrent, wall_seconds, max_task_rounds}]}``。
    """
    from . import effort

    return {"efforts": [{"name": name, "sql_budget_scope": "task", **effort.resolve(name).model_dump()}
                        for name in effort.PROFILES]}


def get_session(analysis_id: str) -> dict | None:
    """单个分析会话的只读任务与上下文投影。"""
    from . import task_store, trace_view

    try:
        return trace_view.detail(task_store.get(analysis_id))
    except ValueError:
        return None


def handle_post(handler, parsed) -> None:
    """Execute only the native task protocol; retrieval and SQL are task actions."""
    parts = _split(parsed.path)
    body = _read_body(handler)
    if body is None:
        handler._write_json(400, {"error": "invalid_json"})
        return
    try:
        if len(parts) == 2 and parts[1] == "runtime":
            from . import runtime_api

            action = str(body.get("action") or "")
            payload = body.get("payload")
            if not isinstance(payload, dict):
                raise ValueError("payload must be an object")
            handler._write_json(200, runtime_api.handle(action, payload))
            return
    except (TypeError, ValueError) as exc:
        handler._write_json(400, {"error": "bad_request", "detail": str(exc)})
        return
    except PermissionError as exc:
        # probe/check-join 的敏感列拒绝（explore docstring 承诺 403）：
        # 落 500 会被 LLM 当可重试的内部错误浪费预算
        handler._write_json(403, {"error": "forbidden", "detail": str(exc)})
        return
    except Exception as exc:  # noqa: BLE001 —— 统一 500 且落日志（dwcli 链路契约）
        logger.exception("analysis POST %s 处理失败", parsed.path)
        handler._write_json(500, {"error": "internal_error", "detail": str(exc)})
        return
    handler._write_json(404, {"error": "not_found"})


def _read_body(handler) -> dict | None:
    try:
        length = int(handler.headers.get("Content-Length", "0") or "0")
    except (TypeError, ValueError):
        return None
    if not length:
        return {}
    import json

    try:
        body = json.loads(handler.rfile.read(length))
    except (json.JSONDecodeError, TypeError):
        return None
    return body if isinstance(body, dict) else None
