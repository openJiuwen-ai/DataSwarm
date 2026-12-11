# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Share identical physical reads, keeping authorization and task evidence separate."""
from __future__ import annotations

import base64
from contextvars import copy_context
from datetime import date, datetime, time as time_value
from decimal import Decimal
import hashlib
import json
import threading
import time
from typing import Callable

import sqlglot
from sqlglot import exp

from . import budget_service as budget, query_store, task_store

_DETERMINISTIC_FUNCTIONS = {
    "SUM", "COUNT", "AVG", "MIN", "MAX", "MEDIAN", "STDDEV", "STDDEV_POP", "STDDEV_SAMP",
    "VARIANCE", "VAR_POP", "VAR_SAMP", "ABS", "ROUND", "FLOOR", "CEIL", "POWER", "SQRT",
    "CAST", "TRY_CAST", "COALESCE", "NULLIF", "IF", "CASE", "LOWER", "UPPER", "TRIM",
    "LTRIM", "RTRIM", "LENGTH", "CONCAT", "CONCAT_WS", "SUBSTRING", "REPLACE", "EXTRACT",
    "DATE_TRUNC", "TIMESTAMP_TRUNC", "TIME_TRUNC", "STRFTIME", "TIME_TO_STR", "STR_TO_TIME",
    "ROW_NUMBER", "RANK", "DENSE_RANK", "LAG", "LEAD", "FIRST_VALUE", "LAST_VALUE",
}


def _pack(value):
    # Tag containers too: a database JSON cell must not impersonate a type tag.
    if isinstance(value, dict):
        return ["dict", [[key, _pack(value[key])] for key in sorted(value)]]
    if isinstance(value, (list, tuple)):
        return ["list", [_pack(item) for item in value]]
    if isinstance(value, (datetime, date, time_value, Decimal)):
        return [type(value).__name__, str(value)]
    if isinstance(value, bytes):
        return ["bytes", base64.b64encode(value).decode("ascii")]
    if value is None or isinstance(value, (str, bool, int, float)):
        return ["scalar", value]
    raise TypeError("unsupported shared query value: " + type(value).__name__)


def _unpack(value):
    kind, item = value
    if kind == "dict":
        return {key: _unpack(part) for key, part in item}
    if kind == "list":
        return [_unpack(part) for part in item]
    return {"scalar": lambda x: x, "Decimal": Decimal, "datetime": datetime.fromisoformat,
            "date": date.fromisoformat, "time": time_value.fromisoformat,
            "bytes": base64.b64decode}[kind](item)


def query_key(sql: str, dialect: str, identity: dict) -> str | None:
    """Match SQL conservatively; volatile/session-dependent reads bypass sharing."""
    try:
        parsed = sqlglot.parse_one(sql, read=dialect)
    except sqlglot.errors.SqlglotError:
        return None
    for node in parsed.walk():
        if isinstance(node, (exp.Anonymous, exp.Parameter, exp.SessionParameter)):
            return None
        if isinstance(node, exp.Func) and node.sql_name() not in _DETERMINISTIC_FUNCTIONS:
            return None
    # Exact text preserves hints, quoted identifiers and output ordering.
    payload = {**identity, "sql": sql.strip(), "identity_version": 1}
    return hashlib.sha256(json.dumps(_pack(payload), sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def run(analysis_id: str, key: str, execute: Callable[[], dict], validate: Callable[[], bool]) -> dict:
    """Coalesce concurrent reads across processes without another model action.

    Waiting holds no DB connection or transaction. Unknown execution outcomes are
    never automatically taken over: fencing a result cannot cancel a remote SQL.
    """
    initial = task_store.get(analysis_id)
    budget.active(initial)
    deadline = initial["deadline"] - 30
    max_age = initial.get("query_cache_max_age_seconds", 300)
    next_touch = 0
    delay = 0.1
    while time.time() < deadline:
        state = task_store.get(analysis_id)
        budget.active(state)
        if not validate():
            raise PermissionError("shared query authorization or publication changed")
        record = query_store.acquire(analysis_id, key, deadline, max_age)
        if record["execute"]:
            stop = threading.Event()

            def renew():
                while not stop.wait(30):
                    try:
                        budget.touch_waiter(analysis_id)
                    except budget.BudgetExceeded:
                        pass  # A cancelled consumer does not own the shared SQL lifetime.
                    if not query_store.heartbeat(analysis_id, key, record["owner_token"], deadline):
                        return

            context = copy_context()
            heartbeat = threading.Thread(target=context.run, args=(renew,), daemon=True)
            heartbeat.start()
            try:
                with budget.shared_query_scope(analysis_id, record["query_id"]):
                    result = execute()
                payload = json.dumps(_pack(result), ensure_ascii=False, allow_nan=False)
                status = "indeterminate" if result.get("error") == "query_execution_indeterminate" else (
                    "succeeded" if result.get("ok") else "failed")
                if not query_store.publish(analysis_id, key, record["owner_token"], payload, status, max_age):
                    return _unknown(record["query_id"])
            except budget.BudgetExceeded as exc:
                if str(exc) == "task_sql_exhausted":
                    # This consumer's quota is not a failed query result for
                    # siblings. Admission runs before each physical execution.
                    query_store.release_unexecuted(analysis_id, key, record["owner_token"])
                    raise
                payload = json.dumps(_pack({"ok": False, "error": "analysis_budget_exhausted"}))
                query_store.publish(analysis_id, key, record["owner_token"], payload, "failed", max_age)
                raise
            except BaseException:
                payload = json.dumps(_pack({"ok": False, "error": "query_execution_indeterminate"}))
                query_store.publish(analysis_id, key, record["owner_token"], payload, "indeterminate", max_age)
                raise
            finally:
                stop.set()
                heartbeat.join(timeout=1)
            if not validate():
                raise PermissionError("query authorization or publication changed before delivery")
            return {**result, "shared_query_id": record["query_id"], "query_reused": False}
        if record["status"] in {"succeeded", "failed"}:
            payload = record["result_json"]
            if hashlib.sha256(payload.encode()).hexdigest() != record["result_hash"]:
                raise ValueError("shared query result hash mismatch")
            result = _unpack(json.loads(payload))
            if not validate():
                raise PermissionError("query authorization or publication changed before delivery")
            return {**result, "shared_query_id": record["query_id"], "query_reused": True}
        if record["status"] == "indeterminate":
            return _unknown(record["query_id"])
        # Keep the existing tool attempt/worker alive; do not reserve a new round.
        if time.time() >= next_touch:
            budget.touch_waiter(analysis_id)
            next_touch = time.time() + 15
        time.sleep(delay)
        delay = min(delay * 1.5, 1)
    raise budget.BudgetExceeded("delivery_time_reserved")


def _unknown(query_id: str) -> dict:
    return {"ok": False, "error": "query_execution_indeterminate", "shared_query_id": query_id,
            "guard": [{"name": "query_indeterminate", "status": "fail",
                       "detail": "原SQL是否结束尚未确认；保留记录，不自动重复执行"}]}
