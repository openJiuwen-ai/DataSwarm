# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""DataSwarm HTTP command-line client.

每条命令对应知识引擎 ``/v1`` 的一个正式接口。成功时把成功信封里的 ``data`` 原样输出到 stdout；失败时输出
``{"status": "error", ...}``。退出码：0 成功；1 引擎拒绝了请求；2 没连上引擎，或命令参数用错。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any, NamedTuple

from . import __version__

# Explicit arguments win. Data requests are served by the independent knowledge service.
_DEFAULT_ENGINE_PORT = 30003
_TIMEOUT_S = 30
# 列表接口自动翻页的页数上限：服务端一直给出下一页时命令也要能停下来
_MAX_PAGES = 50

# 会话选定的数据工作空间和数据源：skill 脚本链不显式传参时靠它们兜底
_WORKSPACE_ENV = "JIUWENSWARM_WORKSPACE_ID"
_SOURCE_ENV = "JIUWENSWARM_SOURCE_ID"
# 会话固定的语义版本：分析会话注入后，消费类命令不显式传 --release-id 时用它兜底
_RELEASE_ENV = "DATASWARM_RELEASE_ID"
# 调用方要在几次重试之间复用同一把幂等键时设置；没有设置时每条命令自己生成一把
_IDEMPOTENCY_ENV = "DWCLI_IDEMPOTENCY_KEY"

_CURRENT_WORKSPACE = "/v1/workspaces:current"
_WORKSPACE = "/v1/workspaces/{workspace_id}"

_PATH_VAR = re.compile(r"\{([a-z_]+)\}")


def _env_port(*names: str) -> int:
    """按序取第一个合法的端口 env（缺失/非数字跳过）。"""
    for name in names:
        try:
            port = int(os.environ.get(name, "") or 0)
        except (TypeError, ValueError):
            continue
        if 1 <= port <= 65535:
            return port
    return 0


def _resolve_default_base() -> str:
    for name in ("DWAGENT_BASE", "DATASWARM_ENGINE_URL"):
        explicit = os.environ.get(name, "").strip().rstrip("/")
        if explicit:
            return explicit
    port = _env_port("DATASWARM_ENGINE_PORT", "WEB_API_PORT", "JIUWENSWARM_WEB_API_PORT", "API_PORT")
    return f"http://127.0.0.1:{port or _DEFAULT_ENGINE_PORT}"


# --------------------------------------------------------------------------
# ROUTES 定义：{group: {action: {method, path, ...}}}
#
# path 里的 {workspace_id} 由 --workspace-id / env 指定，都没有时先向引擎读取当前生效的工作空间；
# 其余路径变量各对应一个同名的 --参数（rename 可以改掉参数名）。
# query / body 列出的是命令行 --参数；ints 里的参数从命令行读进来后转成整数；
# fixed 是写死的查询参数；text 里的正文参数另支持 --<参数名>-file 从文件读原文；
# json_body 的命令用 --json-file 整体传请求体；listed 的列表接口自动带上分页参数并取完后面的页；
# metadata_path 是 `--role metadata` 时改走的地址（查工作空间的元库，不针对某个数据源）；
# workspace_path 是指定了 --workspace-id 时改走的地址（默认地址读取的是当前生效的工作空间）。
# --------------------------------------------------------------------------
ROUTES: dict[str, dict[str, dict[str, Any]]] = {
    "datasource": {
        "current": {
            "method": "GET", "path": "/v1/workspaces:current", "workspace_path": "/v1/workspaces/{workspace_id}:context",
        },
        "meta": {
            "method": "GET", "path": "/v1/workspaces:current", "workspace_path": "/v1/workspaces/{workspace_id}:context",
            "fixed": {"include_sources": "false"},
        },
        "types": {"method": "GET", "path": "/v1/data-source-types"},
        "list": {"method": "GET", "path": "/v1/workspaces/{workspace_id}/data-sources", "listed": True},
        "probe": {"method": "GET", "path": "/v1/workspaces/{workspace_id}/data-sources/{source_id}:probe"},
        "context": {"method": "GET", "path": "/v1/workspaces/{workspace_id}/data-sources/{source_id}"},
        "catalog": {"method": "GET", "path": "/v1/workspaces/{workspace_id}/data-sources/{source_id}/catalog"},
        "schema": {"method": "GET", "path": "/v1/workspaces/{workspace_id}/data-sources/{source_id}/catalog/tables/{table}/columns", "query": ["schema"]},
        "schema-columns": {"method": "GET", "path": "/v1/workspaces/{workspace_id}/data-sources/{source_id}/catalog/columns"},
        "preview": {"method": "GET", "path": "/v1/workspaces/{workspace_id}/data-sources/{source_id}/catalog/tables/{table}/preview", "query": ["limit"], "ints": ["limit"]},
        "values": {"method": "GET", "path": "/v1/workspaces/{workspace_id}/data-sources/{source_id}/catalog/tables/{table}/values", "query": ["columns", "limit"], "ints": ["limit"]},
        "count": {"method": "GET", "path": "/v1/workspaces/{workspace_id}/data-sources/{source_id}/catalog/tables/{table}/count"},
        # 数据源接入（dw-datasource-onboarding skill）。test/create 的参数随类型动态变化（csv 只传 path，
        # mysql 传 host/port/...），走 --json-file 整体 body。
        "test": {"method": "POST", "path": "/v1/workspaces/{workspace_id}/data-sources:test-connection", "json_body": True},
        "create": {"method": "POST", "path": "/v1/workspaces/{workspace_id}/data-sources", "json_body": True},
        "infer": {
            "method": "POST", "path": "/v1/workspaces/{workspace_id}/data-sources:infer-schema",
            "body": ["path", "sample_rows"], "ints": ["sample_rows"],
        },
    },
    "databases": {
        "list": {"method": "GET", "path": "/v1/workspaces/{workspace_id}/data-sources/{source_id}/catalog/schemas", "listed": True},
        "tables": {"method": "GET", "path": "/v1/workspaces/{workspace_id}/data-sources/{source_id}/catalog/tables", "listed": True},
        "table": {"method": "GET", "path": "/v1/workspaces/{workspace_id}/data-sources/{source_id}/catalog/tables/{table}"},
        "preview": {
            "method": "GET", "path": "/v1/workspaces/{workspace_id}/data-sources/{source_id}/catalog/tables/{table}/page", "query": ["offset", "limit"], "ints": ["offset", "limit"],
        },
        "search": {
            "method": "GET", "path": "/v1/workspaces/{workspace_id}/data-sources/{source_id}/catalog/tables:search", "query": ["q", "top_k"], "ints": ["top_k"],
        },
        "schema-gap": {"method": "GET", "path": "/v1/workspaces/{workspace_id}/data-sources/{source_id}/catalog:schema-gap", "query": ["business", "layers"]},
        # 批量全表 schema/索引/DDL 快照（方案批次 2 / G18）
        "schema-snapshot": {"method": "POST", "path": "/v1/workspaces/{workspace_id}/data-sources/{source_id}/catalog/tables:schema-snapshot", "json_body": True},
    },
    "sql": {
        "run": {
            "method": "POST", "path": "/v1/workspaces/{workspace_id}/data-sources/{source_id}/sql:execute", "metadata_path": "/v1/workspaces/{workspace_id}/metadata-sql:execute",
            "body": ["sql", "limit"], "ints": ["limit"], "text": ["sql"],
        },
        "explain": {
            "method": "POST", "path": "/v1/workspaces/{workspace_id}/data-sources/{source_id}/sql:preview", "metadata_path": "/v1/workspaces/{workspace_id}/metadata-sql:preview",
            "body": ["sql", "mode"], "text": ["sql"],
        },
    },
    "dashboard": {
        "dimensions": {"method": "GET", "path": "/v1/workspaces/{workspace_id}/dimensions", "listed": True},
        "dashboards": {"method": "GET", "path": "/v1/workspaces/{workspace_id}/dashboards", "listed": True},
        "dashboards-create": {"method": "POST", "path": "/v1/workspaces/{workspace_id}/dashboards", "json_body": True},
        "cards": {
            "method": "GET", "path": "/v1/workspaces/{workspace_id}/dashboards/{dashboard_id}/cards", "rename": {"dashboard_id": "id"},
        },
        "render": {
            "method": "POST", "path": "/v1/workspaces/{workspace_id}/dashboards/{dashboard_id}/cards/{card_id}:render", "json_body": True,
        },
        "import-from-report": {"method": "POST", "path": "/v1/workspaces/{workspace_id}/dashboards:import-from-report", "json_body": True},
    },
    "inspection": {
        "persist": {"method": "POST", "path": "/v1/workspaces/{workspace_id}/inspection-results:persist", "json_body": True},
        "findings": {
            "method": "GET", "path": "/v1/workspaces/{workspace_id}/inspection-findings", "query": ["run_id", "q", "selector", "limit"],
            "ints": ["limit"],
        },
        "fix-persist": {"method": "POST", "path": "/v1/workspaces/{workspace_id}/inspection-fixes:persist", "json_body": True},
    },
    # ---- 指标语义层 V2（Ossie 导入/发布投影/双通路查询；旧 v1 metric 组已退役）----
    "metric-v2": {
        "recall": {
            "method": "GET", "path": "/v1/workspaces/{workspace_id}/metrics/recall",
            "query": ["release_id", "q", "limit", "source_id"], "ints": ["limit"], "resolve_release": True,
        },
        "list": {
            "method": "GET", "path": "/v1/workspaces/{workspace_id}/metrics", "listed": True,
            "query": ["keyword", "status", "sort", "order"],
        },
        "get": {"method": "GET", "path": "/v1/workspaces/{workspace_id}/metrics/{metric_key}", "rename": {"metric_key": "key"}},
        "context": {"method": "GET", "path": "/v1/workspaces/{workspace_id}/metrics/{metric_key}/context", "rename": {"metric_key": "key"},
                    "query": ["release_id"], "resolve_release": True},
        "releases": {"method": "GET", "path": "/v1/workspaces/{workspace_id}/metrics/releases", "listed": True},
        "health": {"method": "GET", "path": "/v1/workspaces/{workspace_id}/metrics/health"},
        "queries": {
            "method": "GET", "path": "/v1/workspaces/{workspace_id}/metrics/query-log", "query": ["limit"], "ints": ["limit"], "listed": True,
        },
        "import-ossie": {"method": "POST", "path": "/v1/workspaces/{workspace_id}/metrics:import-ossie", "json_body": True},
        "publish": {"method": "POST", "path": "/v1/workspaces/{workspace_id}/metrics/releases:publish", "json_body": True},
        "confirm": {
            "method": "POST", "path": "/v1/workspaces/{workspace_id}/metrics/concept-maps/{mapping_id}:confirm", "json_body": True,
            "rename": {"mapping_id": "id"},
        },
        # 术语绑定：bind 直接生效；解绑是另一个接口
        "terms": {"method": "GET", "path": "/v1/workspaces/{workspace_id}/metrics/{metric_key}/terms", "rename": {"metric_key": "key"}},
        "bind-term": {
            "method": "POST", "path": "/v1/workspaces/{workspace_id}/metrics/{metric_key}/terms:bind", "json_body": True,
            "rename": {"metric_key": "key"},
        },
        "unbind-term": {
            "method": "POST", "path": "/v1/workspaces/{workspace_id}/metrics/{metric_key}/terms:unbind", "json_body": True,
            "rename": {"metric_key": "key"},
        },
        "query": {"method": "POST", "path": "/v1/workspaces/{workspace_id}/metrics:query", "json_body": True, "resolve_release": True},
        "explore": {"method": "POST", "path": "/v1/workspaces/{workspace_id}/metrics:explore", "json_body": True, "resolve_release": True},
        "feedback": {
            "method": "POST", "path": "/v1/workspaces/{workspace_id}/metrics/query-log/{query_id}:feedback", "json_body": True,
            "rename": {"query_id": "id"},
        },
    },
    # ---- 术语库 / 语义数据面（一期接线：指标召回术语扩展 + nl2sql 混合召回）----
    "glossary": {
        "resolve": {"method": "GET", "path": "/v1/workspaces/{workspace_id}/glossary:resolve",
                    "query": ["release_id", "q", "limit"], "ints": ["limit"], "resolve_release": True},
    },
    "semantic": {
        "field-context": {"method": "POST", "path": "/v1/workspaces/{workspace_id}/semantic/field-context", "json_body": True},
        "vector-recall": {
            "method": "GET", "path": "/v1/workspaces/{workspace_id}/semantic/vector-recall", "query": ["source_id", "q", "limit"],
            "ints": ["limit"],
        },
        "value-matches": {
            "method": "GET", "path": "/v1/workspaces/{workspace_id}/semantic/value-matches", "query": ["source_id", "q", "limit"],
            "ints": ["limit"],
        },
        "joins": {
            "method": "GET", "path": "/v1/workspaces/{workspace_id}/semantic/joins",
            "query": ["release_id", "source_id", "status", "level"], "listed": True, "resolve_release": True,
        },
        "joins-confirm": {
            "method": "POST", "path": "/v1/workspaces/{workspace_id}/semantic/joins/{join_node_id}:confirm", "json_body": True,
        },
    },
    # ---- 数据分析四层链路（方案 docs/architecture/data-analysis-flow-target-v0.6.html）----
    "analysis": {
        "runtime": {"method": "POST", "path": "/v1/workspaces/{workspace_id}/analyses", "json_body": True, "runtime": True},
        "sessions": {"method": "GET", "path": "/v1/workspaces/{workspace_id}/analyses", "query": ["session_id"], "listed": True},
        "session": {
            "method": "GET", "path": "/v1/workspaces/{workspace_id}/analyses/{analysis_id}", "rename": {"analysis_id": "id"},
        },
    },
}

# `analysis runtime` 把任务协议的每个动作送到它各自的正式接口。技能脚本 runtime_cli.py 交上来的仍是
# {"action", "payload"}：start 的 payload 就是请求体；其余动作把 payload.analysis_id 放进路径，剩下的
# 参数原样作为请求体。
_ANALYSIS_ACTIONS = {
    "context": "context", "submit-plan": "submit-plan", "dispatch": "dispatch", "review-core": "review-core",
    "compute-results": "compute-results", "read-results": "read-results", "fetch-prepare": "fetch-prepare",
    "fetch-step": "step", "fetch-run": "run", "finish": "finish",
}


class _Usage(Exception):
    """命令参数用错：消息原样输出给调用方，退出码 2。"""


class _Request(NamedTuple):
    """一条命令收集出来的请求；path 里的占位符还没有填。"""

    method: str
    path: str
    query: dict[str, Any]
    values: dict[str, Any]
    body: dict[str, Any] | None


def _emit(payload: dict) -> None:
    """Write one UTF-8 JSON result to stdout."""
    print(json.dumps(payload, ensure_ascii=False, indent=2))


# --------------------------------------------------------------------------
# IO 协议辅助（flag 为主；结构化参数走 --json-file / stdin）
# --------------------------------------------------------------------------
def _read_json_body(json_file: str) -> dict:
    """读整体 JSON body：'-' = stdin，否则文件路径。非法 JSON 抛 ValueError。"""
    if json_file == "-":
        # stdin 必须显式 UTF-8：Windows 管道默认 gbk+surrogateescape，把调用方
        # 写入的 UTF-8 JSON 解出 \udcXX surrogate，下游 HTTP encode 直接
        # UnicodeEncodeError（中文 body 必炸）。JSON 通道契约即 UTF-8。
        text = sys.stdin.buffer.read().decode("utf-8")
    else:
        text = Path(json_file).read_text(encoding="utf-8")
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"JSON body 不合法: {json_file} ({exc})") from exc
    if not isinstance(parsed, dict):
        raise ValueError(f"JSON body 必须是对象: {json_file}")
    return parsed


def _json_body(args: argparse.Namespace) -> dict:
    if not args.json_file:
        raise _Usage("该命令需要 --json-file <path> 或 -（stdin）")
    return _read_json_body(args.json_file)


def _convert_ints(params: dict, int_names: tuple[str, ...] | list[str]) -> dict:
    """把 int 类参数值从 str 转 int。非法值抛 ValueError，消息里带参数名。"""
    out = {}
    for key, value in params.items():
        try:
            out[key] = int(value) if key in int_names and isinstance(value, str) else value
        except ValueError as exc:
            raise ValueError(f"{key}={value!r} 不是整数") from exc
    return out


def _call_api(
    method: str,
    path: str,
    query: dict | None = None,
    body: dict | None = None,
    base: str = "",
    *,
    idempotency_key: str | None = None,
) -> dict:
    """Call one ``/v1`` operation of the knowledge engine.

    Returns:
        The success envelope ``{"request_id", "trace_id", "data"}``, or an error payload that always has
        ``status: "error"`` and, when the engine answered, ``http_code`` with the stable ``error`` code.
    """
    base = base.rstrip("/") or _resolve_default_base()
    url = base + path
    supplied = {key: value for key, value in (query or {}).items() if value is not None}
    if supplied:
        url += "?" + urllib.parse.urlencode(supplied)
    if method == "GET":
        req = urllib.request.Request(url)
    else:
        data = json.dumps(body or {}, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("Content-Type", "application/json; charset=utf-8")
    req.add_header("Accept", "application/json")
    if idempotency_key:
        req.add_header("Idempotency-Key", idempotency_key)
    try:
        with urllib.request.urlopen(req, timeout=_TIMEOUT_S) as resp:
            status = resp.status
            payload = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return _http_error(exc)
    except urllib.error.URLError as exc:
        return {
            "status": "error",
            "error": f"connection failed: {exc.reason}",
            "hint": "is the DataSwarm engine running on " + base + "?",
        }
    except (OSError, ValueError) as exc:
        return {"status": "error", "error": f"connection failed: {exc}"}
    if isinstance(payload, dict) and isinstance(payload.get("data"), dict):
        return payload
    return {
        "status": "error", "http_code": status, "error": "INVALID_RESPONSE",
        "detail": "引擎的应答不是 /v1 信封，请确认知识引擎已经更新并重启",
    }


def _http_error(exc: urllib.error.HTTPError) -> dict:
    """Turn an error response into the payload printed for a failed command."""
    try:
        envelope = json.loads(exc.read().decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        envelope = None
    error = envelope.get("error") if isinstance(envelope, dict) else None
    if not isinstance(error, dict):
        return {
            "status": "error", "http_code": exc.code, "error": f"HTTP_{exc.code}",
            "detail": "引擎没有按 /v1 契约应答，请确认知识引擎已经更新并重启",
        }
    code = str(error.get("code") or "UNKNOWN_ERROR")
    payload: dict[str, Any] = {
        "status": "error", "http_code": exc.code, "error": code, "error_code": code,
        "detail": error.get("message") or code, "retryable": bool(error.get("retryable")),
        "request_id": envelope.get("request_id"), "trace_id": envelope.get("trace_id"),
    }
    if error.get("details"):
        payload["details"] = error["details"]
    return payload


def _exit_code_for(result: dict) -> int:
    """退出码：0 成功；1 引擎拒绝了请求；2 没连上引擎。

    ``WORKSPACE_CONTEXT_REQUIRED`` 也算 2：要先选定工作空间，重试同一个请求没有用。
    """
    if (result.get("error_code") or result.get("error")) == "WORKSPACE_CONTEXT_REQUIRED":
        return 2
    if result.get("status") != "error":
        return 0
    return 1 if "http_code" in result else 2


# --------------------------------------------------------------------------
# 请求组装
# --------------------------------------------------------------------------
def _flag(name: str) -> str:
    return f"--{name.replace('_', '-')}"


def _request(route: dict[str, Any], args: argparse.Namespace) -> _Request:
    """Collect the flags of one command; ``args.json_file`` must be given when the route takes one."""
    path = route["metadata_path"] if getattr(args, "role", None) == "metadata" else route["path"]
    query: dict[str, Any] = dict(route.get("fixed", {}))
    query.update({name: getattr(args, name, None) for name in route.get("query", ())})
    if route.get("listed"):
        query.update({name: getattr(args, name, None) for name in ("page_size", "page_token")})
    values = {name: getattr(args, name, None) for name in _PATH_VAR.findall(route["path"]) if name != "workspace_id"}
    if route.get("json_body"):
        body: dict[str, Any] = _json_body(args)
    else:
        body = {}
        for name in route.get("body", ()):
            value = getattr(args, name, None)
            if value is None and name in route.get("text", ()):
                value = _read_text(getattr(args, f"{name}_file", None), name)
            if value is not None:
                body[name] = value
    try:
        ints = route.get("ints", ())
        query = _convert_ints(query, ints)
        body = _convert_ints(body, ints)
    except ValueError as exc:
        raise _Usage(f"参数类型错误: {exc}") from exc
    return _Request(route["method"], path, query, values, body)


def _read_text(path: str | None, name: str) -> str | None:
    """Read ``--<name>-file`` as raw text (``-`` is stdin); ``None`` when the flag was not given."""
    if path is None:
        return None
    if path == "-":
        return sys.stdin.buffer.read().decode("utf-8")
    try:
        return Path(path).read_text(encoding="utf-8")
    except OSError as exc:
        raise _Usage(f"读取 {_flag(name)}-file 失败: {exc}") from exc


def _runtime_request(args: argparse.Namespace) -> _Request:
    """Translate ``analysis runtime`` into the operation of its action."""
    body = _json_body(args)
    action = str(body.get("action") or "")
    payload = body.get("payload")
    if action == "start" and isinstance(payload, dict):
        return _Request("POST", f"{_WORKSPACE}/analyses", {}, {}, payload)
    analysis_id = str(payload.get("analysis_id") or "") if isinstance(payload, dict) else ""
    if not analysis_id:
        raise _Usage("payload.analysis_id 必填：start 的返回里有它")
    path = f"{_WORKSPACE}/analyses/{{analysis_id}}"
    if action == "status":
        return _Request("GET", path, {}, {"analysis_id": analysis_id}, None)
    if action not in _ANALYSIS_ACTIONS:
        raise _Usage(f"不支持的分析动作: {action or '(空)'}")
    rest = {key: value for key, value in (payload or {}).items() if key != "analysis_id"}
    return _Request("POST", f"{path}:{_ANALYSIS_ACTIONS[action]}", {}, {"analysis_id": analysis_id}, rest)


def _fill(route: dict[str, Any], template: str, values: dict[str, Any]) -> str:
    """Put the path variables into ``template``; ``{workspace_id}`` is left for the caller."""
    for name in _PATH_VAR.findall(template):
        if name == "workspace_id":
            continue
        value = values.get(name)
        if value is None or value == "":
            hint = "：可用的数据源见 dwcli datasource current" if name == "source_id" else ""
            raise _Usage(f"缺少必填参数 {_flag(route.get('rename', {}).get(name, name))}{hint}")
        template = template.replace("{" + name + "}", urllib.parse.quote(str(value), safe=""))
    return template


def _all_pages(first: dict, method: str, path: str, query: dict, base: str) -> dict:
    """列表接口自动取完后面的页：各页的 items 并成一页。

    没取完时（后面的某一页失败，或者页数超过上限）保留 ``next_page_token``，调用方可以用
    ``--page-token`` 接着取；某一页失败时另外带上 ``page_error``。
    """
    data = dict(first["data"])
    items = list(data.get("items") or [])
    token = data.get("next_page_token") or ""
    later = {key: value for key, value in query.items() if key != "page_token"}
    pages = 1
    while token and pages < _MAX_PAGES:
        page = _call_api(method, path, {**later, "page_token": token}, base=base)
        if page.get("status") == "error":
            data["page_error"] = {key: page[key] for key in ("error", "detail", "http_code", "details") if key in page}
            break
        items.extend(page["data"].get("items") or [])
        pages += 1
        token = page["data"].get("next_page_token") or ""
    return {**first, "data": {**data, "items": items, "next_page_token": token}}


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="dwcli",
        description="DataSwarm CLI — HTTP 客户端，调知识引擎的 /v1 接口",
    )
    parser.add_argument("--workspace-id", default=os.environ.get(_WORKSPACE_ENV, ""), help="workspace id")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument(
        "--base",
        default="",
        help="覆盖 DWAGENT_BASE 和 DATASWARM_ENGINE_URL，默认访问本机知识服务 30003",
    )

    sub = parser.add_subparsers(dest="group", help="子命令组")

    for group_name, actions in ROUTES.items():
        grp_parser = sub.add_parser(group_name, help=f"{group_name} 操作")
        # 全局选项在每个子命令组上重复注册：argparse 只认"直接父级"的参数，
        # 不重复注册的话 `dwcli datasource --workspace-id x current` 这类形态会报
        # unrecognized arguments（全局 --workspace-id 必须紧跟 prog 名才被主 parser 吃到）。
        # default=SUPPRESS：命令行未出现时不写 namespace——否则 None 会覆盖全局
        # 参数已从 env JIUWENSWARM_WORKSPACE_ID 解析出的值（argparse 嵌套陷阱）。
        grp_parser.add_argument(
            "--workspace-id",
            dest="workspace_id",
            default=argparse.SUPPRESS,
            help="workspace id（组级，等价全局 --workspace-id）",
        )
        act_sub = grp_parser.add_subparsers(dest="action", help=f"{group_name} 子操作")

        for act_name, route in actions.items():
            act_parser = act_sub.add_parser(act_name, help=f"{group_name} {act_name}")
            # 动作级注册：`dwcli datasource current --workspace-id x` 最常用形态。
            # default=SUPPRESS 同组级：未显式传参时保留全局从 env 解析的值。
            act_parser.add_argument(
                "--workspace-id",
                dest="workspace_id",
                default=argparse.SUPPRESS,
                help="workspace id（解析链 本参数 > env JIUWENSWARM_WORKSPACE_ID > 引擎当前生效的空间）",
            )

            # 路径变量：参数名默认与变量同名，dest 固定用变量名
            for name in _PATH_VAR.findall(route["path"]):
                if name == "workspace_id":
                    continue
                if name == "source_id":
                    default: Any = os.environ.get(_SOURCE_ENV) or None
                    help_text = "数据源编号（没传时取 env JIUWENSWARM_SOURCE_ID；可用源见 dwcli datasource current）"
                else:
                    default, help_text = None, f"路径里的 {name}"
                act_parser.add_argument(_flag(route.get("rename", {}).get(name, name)), dest=name, default=default,
                                        help=help_text)

            for name in (*route.get("query", ()), *(("page_size", "page_token") if route.get("listed") else ())):
                act_parser.add_argument(_flag(name), default=None, help=f"查询参数 {name}")
            # 消费类命令（resolve_release）：GET 的 release_id 已作为查询参数注册；JSON 正文的
            # 命令（query/explore）单独注册 --release-id，解析后写进正文
            if route.get("resolve_release") and "release_id" not in route.get("query", ()):
                act_parser.add_argument(
                    "--release-id", default=None,
                    help="固定的语义版本编号；不传时取 env DATASWARM_RELEASE_ID，都不带时按无版本活读消费",
                )

            # 正文参数（sql）可以从文件读原文：多行/含反引号内容经 shell 引号内联会被 cmd
            # 拆散（Windows），统一写文件后 --sql-file 传
            for name in route.get("body", ()):
                act_parser.add_argument(_flag(name), default=None, help=f"请求体参数 {name}")
            for name in route.get("text", ()):
                act_parser.add_argument(
                    f"{_flag(name)}-file", default=None, help=f"请求体参数 {name} 从文件读原文",
                )

            if route.get("metadata_path"):
                act_parser.add_argument(
                    "--role", choices=("business", "metadata"), default="business",
                    help="business 查数据源（默认）；metadata 查这个工作空间的元库",
                )
            if route["method"] == "POST":
                act_parser.add_argument(
                    "--idempotency-key", default=None,
                    help="写操作的幂等键：重试时带同一个键，引擎重放上次的结果而不是再执行一遍",
                )
            if route.get("json_body"):
                act_parser.add_argument("--json-file", default=None, help="整体 JSON body：文件路径或 '-'（stdin）")

    return parser


# 数据开发（任务、工作流、编排、计划、建仓）已从产品中删除；产品对用户的数据库只读。
_REMOVED_GROUPS = {"plan", "task", "workflow", "instance", "lineage", "builder"}


def _reject_removed_commands(argv: list[str]) -> None:
    """用户敲了已删除的命令时给出明确的提示，而不是只报「无效的命令」。"""
    if not argv:
        return
    if argv[0] in _REMOVED_GROUPS:
        sys.stderr.write(
            "数据开发已下线：dwcli 不再提供 plan、task、workflow、instance、lineage、builder 这几组命令。\n"
        )
        sys.exit(2)
    if len(argv) > 1 and argv[0] == "sql" and argv[1] == "ddl":
        sys.stderr.write("产品对数据库只读，不提供修改操作：dwcli sql 只保留 run 和 explain。\n")
        sys.exit(2)


_SQL_ACTIONS = ("run", "explain")


def _shim_sql_positional(argv: list[str]) -> list[str]:
    """宽容解析模型常猜的简写：`dwcli sql "<SQL>"` → `dwcli sql run --sql "<SQL>"`。

    ROUTES 里 sql 组是 {run, explain, ddl} 三动作子命令，但模型经常直接
    `dwcli sql "SHOW DATABASES"`（把 SQL 当位置参数）或 `dwcli sql run "SELECT …"`
    （动作后裸 SQL），argparse 报 invalid choice / missing --sql，模型重试浪费
    轮次。此处把动作位或首段非 flag 位置参数识别为 SQL 文本重写为 --sql 形式；
    写操作交由服务端只读护栏拒绝并提示走 `sql ddl --confirm`。
    """
    if len(argv) < 2 or argv[0] != "sql":
        return argv
    if argv[1] in ("-h", "--help"):
        return argv
    if argv[1].startswith("-"):
        # `sql --sql "<SQL>"`：漏写动作 → 补 run（模型高频形态，
        # argparse 报 invalid choice: --sql 会误导读模型以为语法不对）
        return [argv[0], "run", *argv[1:]]
    if argv[1] in _SQL_ACTIONS:
        # 动作后裸 SQL：sql run "SELECT 1" --source-id x → sql run --sql "SELECT 1" --source-id x
        if len(argv) >= 3 and not argv[2].startswith("-"):
            return [argv[0], argv[1], "--sql", *argv[2:]]
        return argv
    # 动作位是 SQL 文本：分段收集（位置段并入 SQL；--flag 及其值原样保留）
    sql_tokens: list[str] = []
    rest: list[str] = []
    i = 1
    while i < len(argv):
        tok = argv[i]
        if tok.startswith("--"):
            rest.append(tok)
            if i + 1 < len(argv) and not argv[i + 1].startswith("--"):
                rest.append(argv[i + 1])
                i += 2
                continue
        else:
            sql_tokens.append(tok)
        i += 1
    if not sql_tokens:
        return argv
    return ["sql", "run", "--sql", " ".join(sql_tokens), *rest]


def main(argv: list[str] | None = None) -> None:
    # 编码统一（UTF-8 everywhere）L2 自兜底：Windows 管道模式（skill 链路
    # subprocess capture_output）下 stdio 默认回落 locale（中文系统 GBK），
    # ensure_ascii=False 的中文载荷会输出 GBK 字节，而消费者（dw_client 等）
    # 一律 decode("utf-8") → U+FFFD 乱码进 LLM 上下文；✓/emoji 等超出 GBK
    # 的字符直接 UnicodeEncodeError 崩成「输出非 JSON」。入口处统一 UTF-8，
    # 不依赖父进程注入 env（dwcli 不经 dataswarm_boot，可能被裸环境调起）。
    for _stream in (sys.stdout, sys.stderr):
        if hasattr(_stream, "reconfigure"):
            _stream.reconfigure(encoding="utf-8", errors="replace")
    if argv is None:
        argv = sys.argv[1:]
    _reject_removed_commands(argv)
    argv = _shim_sql_positional(list(argv))
    parser = _build_parser()
    args = parser.parse_args(argv)

    if not args.group or not args.action:
        parser.print_help()
        sys.exit(2)

    route = ROUTES[args.group][args.action]
    base = args.base or ""
    # env JIUWENSWARM_WORKSPACE_ID 是 AgentServer 给 bash 子进程注入的会话工作空间：skill 脚本链
    # 不显式传 --workspace-id 时靠它兜底，请求才会落在会话选定的空间里。
    workspace_id = str(getattr(args, "workspace_id", "") or "").strip() or None

    try:
        if route.get("runtime"):
            request = _runtime_request(args)
        else:
            request = _request(route, args)
        path = _fill(route, request.path, request.values)
    except _Usage as exc:
        _emit({"status": "error", "error": str(exc)})
        sys.exit(2)
    except (OSError, ValueError) as exc:
        _emit({"status": "error", "error": str(exc)})
        sys.exit(2)

    result: dict | None = None
    if workspace_id and route.get("workspace_path"):
        path = route["workspace_path"]
    if "{workspace_id}" in path:
        if not workspace_id:
            # 没有指定工作空间：单工作空间时引擎直接给出它，多个时返回 WORKSPACE_CONTEXT_REQUIRED
            result = _call_api("GET", _CURRENT_WORKSPACE, base=base)
            if result.get("status") != "error":
                workspace_id = str(result["data"]["workspace_id"])
                result = None
        if result is None:
            path = path.replace("{workspace_id}", urllib.parse.quote(workspace_id or "", safe=""))
    if result is None and route.get("resolve_release"):
        # 消费类命令（route 带 resolve_release）的版本解析：--release-id > 请求里带的
        # release_id > env DATASWARM_RELEASE_ID（会话链由 shell 环境注入会话绑定的版本）。
        # 都不带时不注入——按无版本活读消费（F_44）：个人实例默认 live；企业实例
        # DATASWARM_REQUIRE_RELEASE 由引擎拒绝并给出说明。不再读本机 active Release：
        # 会话绑定为唯一上游来源，要固定版本显式传 --release-id。GET 命令放查询参数，
        # 带 JSON 正文的命令（query/explore）写进正文。
        body = request.body if isinstance(request.body, dict) else None
        supplied = (str(getattr(args, "release_id", None) or "").strip()
                    or str(request.query.get("release_id") or "").strip()
                    or str((body or {}).get("release_id") or "").strip())
        if not supplied:
            supplied = os.environ.get(_RELEASE_ENV, "").strip()
        if supplied:
            if body is not None and route.get("json_body") and not str(body.get("release_id") or "").strip():
                request = request._replace(body={**body, "release_id": supplied})
            elif "release_id" in route.get("query", ()):
                request.query["release_id"] = supplied
    if result is None:
        key = None
        if request.method == "POST":
            key = getattr(args, "idempotency_key", None) or os.environ.get(_IDEMPOTENCY_ENV) or uuid.uuid4().hex
        result = _call_api(request.method, path, request.query, request.body, base=base, idempotency_key=key)
        if route.get("listed") and result.get("status") != "error":
            result = _all_pages(result, request.method, path, request.query, base)

    if result.get("status") == "error":
        _emit({**result, "workspace_id": workspace_id})
    else:
        _emit(result["data"])
    sys.exit(_exit_code_for(result))
