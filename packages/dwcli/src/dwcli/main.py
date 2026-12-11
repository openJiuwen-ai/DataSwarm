# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""DataSwarm HTTP command-line client."""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from . import __version__

# Web API base 的自发现顺序（2026-10-31 端口组迁移前只有“写死 5173”一条路，端口组一变整条取数链路就不可达）：
#   1) DWAGENT_BASE / --base 显式指定；
#   2) 进程环境里的 API 端口（WEB_API_PORT 由 restart-dev.sh 注入给后端，skill 子进程继承）；
#   3) 兜底候选逐个探测（release 形态优先）：whl/桌面单实例 16173（app_web 静态 + /api
#      一体，唯一恒在的监听）→ dev 源码形态独立 app_web 30002 → 基座旧组 19002 → 5173。
_DEFAULT_FALLBACK_BASES = (
    "http://127.0.0.1:16173",
    "http://127.0.0.1:30002",
    "http://127.0.0.1:19002",
    "http://127.0.0.1:5173",
)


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


def _base_reachable(base: str) -> bool:
    """轻量探测 Web API 是否在该 base 上（HTTPError 也算“服务在”，只是路径非 2xx）。"""
    try:
        req = urllib.request.Request(base + "/api/dataagent/workspaces", method="GET")
        with urllib.request.urlopen(req, timeout=1.5):
            return True
    except urllib.error.HTTPError:
        return True
    except Exception:  # noqa: BLE001 —— 连接拒绝/超时即视为不在该 base
        return False


def _resolve_default_base() -> str:
    explicit = (os.environ.get("DWAGENT_BASE") or "").strip().rstrip("/")
    if explicit:
        return explicit
    port = _env_port("WEB_API_PORT", "JIUWENSWARM_WEB_API_PORT", "API_PORT", "FRONTEND_PORT")
    if port:
        return f"http://127.0.0.1:{port}"
    for base in _DEFAULT_FALLBACK_BASES:
        if _base_reachable(base):
            return base
    return _DEFAULT_FALLBACK_BASES[0]


# int 类参数名（§6.1 类型转换）
_INT_PARAM_NAMES = {"limit", "offset", "top_k", "sample_rows"}

# 本次进程解析出的 workspace_id（main() 赋值，_call_api 注入兜底读取）。
_ACTIVE_WORKSPACE_ID: str | None = None


# --------------------------------------------------------------------------
# ROUTES 定义：{group: {action: {method, path, query[], body[], flag[], path_vars}}}
# --------------------------------------------------------------------------
ROUTES: dict[str, dict[str, dict[str, Any]]] = {
    "databases": {
        "list": {"method": "GET", "path": "/databases", "query": ["source_id"]},
        "tables": {"method": "GET", "path": "/databases/source/tables", "query": ["source_id", "workspace_id"]},
        "table": {
            "method": "GET",
            "path": "/databases/source/tables/{table}",
            "query": ["source_id", "workspace_id"],
            "path_vars": ["table"],
        },
        "preview": {
            "method": "GET",
            "path": "/databases/source/tables/{table}/preview",
            "query": ["source_id", "workspace_id", "limit"],
            "path_vars": ["table"],
        },
        "search": {"method": "GET", "path": "/databases/search", "query": ["source_id", "workspace_id", "q", "top_k"]},
        "schema-gap": {
            "method": "GET",
            "path": "/databases/schema-gap",
            "query": ["source_id", "workspace_id", "business", "layers"],
        },
        # 批量全表 schema/索引/DDL 快照（方案批次 2 / G18）
        "schema-snapshot": {"method": "POST", "path": "/databases/schema-snapshot", "json_body": True},
    },
    "datasource": {
        "read": {"method": "POST", "path": "/datasource/read", "json_body": True},
        "probe": {"method": "GET", "path": "/datasource/probe", "query": ["db_ref", "workspace_id"]},
        "infer": {"method": "POST", "path": "/datasource/infer", "body": ["path", "sample_rows"]},
        "current": {"method": "GET", "path": "/datasource/current"},
        "meta": {"method": "GET", "path": "/datasource/meta"},
        # 数据源管理（dw-datasource-onboarding skill）。test/create 的参数随类型
        # 动态变化（csv 只传 path，mysql 传 host/port/...），走 --json-file 整体 body；
        # workspace_id 从 env/--workspace-id 自动注入 body（setdefault 不覆盖显式值）
        "types": {"method": "GET", "path": "/datasource/types"},
        "list": {"method": "GET", "path": "/datasource/list", "query": ["workspace_id"]},
        "test": {"method": "POST", "path": "/datasource/test", "json_body": True},
        "create": {"method": "POST", "path": "/datasource/create", "json_body": True},
        "bind": {"method": "POST", "path": "/datasource/bind", "json_body": True},
    },
    "sql": {
        "run": {
            "method": "POST",
            "path": "/sql/run",
            "body": ["source_id", "db_ref", "sql", "limit", "role", "workspace_id"],
        },
        "explain": {
            "method": "POST",
            "path": "/sql/explain",
            "body": ["source_id", "db_ref", "sql", "role", "workspace_id"],
        },
    },
    "dashboard": {
        "dimensions": {"method": "GET", "path": "/dashboard/dimensions"},
        "dashboards": {"method": "GET", "path": "/dashboard/dashboards"},
        "dashboards-create": {"method": "POST", "path": "/dashboard/dashboards", "json_body": True},
        "cards": {"method": "GET", "path": "/dashboard/dashboards/{id}/cards", "path_vars": ["id"]},
        "render": {"method": "POST", "path": "/dashboard/cards/{id}/render", "path_vars": ["id"], "json_body": True},
        "import-from-report": {"method": "POST", "path": "/dashboard/import-from-report", "json_body": True},
    },
    "inspection": {
        "persist": {"method": "POST", "path": "/api/inspection/persist", "json_body": True, "absolute_path": True},
        "findings": {
            "method": "GET",
            "path": "/api/inspection/findings",
            "query": ["run_id", "q", "selector", "limit", "workspace_id"],
            "absolute_path": True,
        },
        "fix-persist": {
            "method": "POST",
            "path": "/api/inspection/fix/persist",
            "json_body": True,
            "absolute_path": True,
        },
    },
    # ---- 指标语义层 V2（Ossie 导入/发布投影/双通路查询；旧 v1 metric 组已退役）----
    "metric-v2": {
        "recall": {"method": "GET", "path": "/metrics/v2/recall", "query": ["q", "limit", "source_id", "db_ref"]},
        "list": {"method": "GET", "path": "/metrics/v2/metrics"},
        "get": {"method": "GET", "path": "/metrics/v2/metrics/{key}", "path_vars": ["key"]},
        "context": {"method": "GET", "path": "/metrics/v2/metrics/{key}/context", "path_vars": ["key"]},
        "releases": {"method": "GET", "path": "/metrics/v2/releases"},
        "health": {"method": "GET", "path": "/metrics/v2/health"},
        "queries": {"method": "GET", "path": "/metrics/v2/query-log", "query": ["limit"]},
        "import-ossie": {"method": "POST", "path": "/metrics/v2/ossie/import", "json_body": True},
        "publish": {"method": "POST", "path": "/metrics/v2/releases/publish", "json_body": True},
        "confirm": {
            "method": "POST",
            "path": "/metrics/v2/concept-map/{id}/confirm",
            "path_vars": ["id"],
            "json_body": True,
        },
        # 术语绑定（界面链路同端点）：bind 直接 confirmed，unbind 走 action=unbind
        "terms": {"method": "GET", "path": "/metrics/v2/metrics/{key}/terms", "path_vars": ["key"]},
        "bind-term": {
            "method": "POST",
            "path": "/metrics/v2/metrics/{key}/terms",
            "path_vars": ["key"],
            "json_body": True,
        },
        "query": {"method": "POST", "path": "/metrics/v2/query", "json_body": True},
        "explore": {"method": "POST", "path": "/metrics/v2/explore", "json_body": True},
        "feedback": {
            "method": "POST",
            "path": "/metrics/v2/query-log/{id}/feedback",
            "path_vars": ["id"],
            "json_body": True,
        },
    },
    # ---- 术语库 / 语义数据面（一期接线：指标召回术语扩展 + nl2sql 混合召回）----
    "glossary": {
        "resolve": {"method": "GET", "path": "/glossary/resolve", "query": ["q", "limit"]},
    },
    "semantic": {
        "field-context": {"method": "POST", "path": "/semantic/field-context", "json_body": True},
        "vector-recall": {
            "method": "GET",
            "path": "/semantic/vector-recall",
            "query": ["source_id", "db_ref", "q", "limit"],
        },
        "value-matches": {
            "method": "GET",
            "path": "/semantic/value-matches",
            "query": ["source_id", "db_ref", "q", "limit"],
        },
        "joins": {"method": "GET", "path": "/semantic/joins", "query": ["source_id", "status", "level"]},
        "joins-confirm": {"method": "POST", "path": "/semantic/joins/confirm", "json_body": True},
    },
    # ---- 数据分析四层链路（方案 docs/architecture/data-analysis-flow-target-v0.6.html）----
    "analysis": {
        "runtime": {"method": "POST", "path": "/analysis/runtime", "json_body": True},
        "sessions": {"method": "GET", "path": "/analysis/sessions"},
        "session": {"method": "GET", "path": "/analysis/sessions/{id}", "path_vars": ["id"]},
    },
}


def _emit(payload: dict) -> None:
    """Write one UTF-8 JSON result to stdout."""
    print(json.dumps(payload, ensure_ascii=False, indent=2))


# --------------------------------------------------------------------------
# IO 协议辅助（方案 §6.1：flag 为主，结构化参数走 @file / --json-file / stdin）
# --------------------------------------------------------------------------
def _resolve_value(val):
    """解析参数值：`@file` 前缀 → 读文件并 JSON 解析；否则原样返回。

    文件按 UTF-8 编码读取。文件不存在 → FileNotFoundError；
    内容非合法 JSON → ValueError。
    """
    if isinstance(val, str) and val.startswith("@"):
        text = Path(val[1:]).read_text(encoding="utf-8")
        try:
            return json.loads(text)
        except json.JSONDecodeError as exc:
            raise ValueError(f"@file 内容不是合法 JSON: {val[1:]} ({exc})") from exc
    return val


def _convert_ints(params: dict, int_names: set[str]) -> dict:
    """把 int 类参数值从 str 转 int（§6.1 类型转换）。非法值抛 ValueError。"""
    out = {}
    for k, v in params.items():
        if k in int_names and isinstance(v, str):
            out[k] = int(v)  # 非数字抛 ValueError（调用方转 exit 2）
        else:
            out[k] = v
    return out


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


def _call_api(
    method: str,
    path: str,
    query_params: dict | None = None,
    body: dict | None = None,
    base: str = "",
    *,
    absolute_path: bool = False,
) -> dict:
    """调用 dataagent REST API。

    absolute_path=True 时 path 为完整 API 路径（如 /api/inspection/persist），
    不再拼接 /api/dataagent 前缀。
    """
    base = base.rstrip("/") or _resolve_default_base()
    # workspace 注入兜底（收敛点）：wait 等特判分支不经过通用 query 组装，历史上
    # 两次漏传 workspace（json_body 一次、instance wait 一次）→ 多工作空间下必挂
    # 400 WORKSPACE_CONTEXT_REQUIRED。未显式携带才注入；absolute_path 路由沿用
    # 通用分支的"不注入"约定（inspection 等由 json_body 分支自行注入）。
    _ws = _ACTIVE_WORKSPACE_ID
    if _ws and not absolute_path and not (query_params or {}).get("workspace_id"):
        query_params = {**(query_params or {}), "workspace_id": _ws}
    url = f"{base}{path}" if absolute_path else f"{base}/api/dataagent{path}"
    if query_params:
        qs = {k: v for k, v in query_params.items() if v is not None}
        if qs:
            url += "?" + urllib.parse.urlencode(qs)

    if method == "GET":
        req = urllib.request.Request(url)
    else:
        data = json.dumps(body or {}, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("Content-Type", "application/json; charset=utf-8")
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        try:
            err_body = json.loads(e.read().decode("utf-8"))
        except Exception:
            err_body = {"error": str(e)}
        # Preserve the request context when reporting a server error.
        sent_qs = {k: v for k, v in (query_params or {}).items() if v is not None}
        return {"status": "error", "http_code": e.code, "sent_query": sent_qs, **err_body}
    except urllib.error.URLError as e:
        return {
            "status": "error",
            "error": f"connection failed: {e.reason}",
            "hint": "is the DataSwarm API running on " + base + "?",
        }
    except Exception as e:
        return {"status": "error", "error": str(e)}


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
        # 动作后裸 SQL：sql run "SELECT 1" --db-ref x → sql run --sql "SELECT 1" --db-ref x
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


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="dwcli",
        description="数仓建仓 CLI — HTTP 客户端，调 /api/dataagent/*",
    )
    parser.add_argument("--workspace-id", default=os.environ.get("JIUWENSWARM_WORKSPACE_ID", ""), help="workspace id")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument(
        "--base",
        default="",
        help="覆盖 DWAGENT_BASE（缺省自动发现：WEB_API_PORT 等 env 端口 > 16173/30002/19002/5173 逐个探测）",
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
            # ROUTES query 里登记的 workspace_id 会跳过（下方循环），此处统一注册防重复。
            # default=SUPPRESS 同组级：未显式传参时保留全局从 env 解析的值。
            act_parser.add_argument(
                "--workspace-id",
                dest="workspace_id",
                default=argparse.SUPPRESS,
                help="workspace id（多工作空间；解析链 本参数 > env > 服务端默认）",
            )

            # path 变量（如 table）。databases 组的 db 可从 --db-ref 推导（指针
            # 自带库名，如 doris://olist），缺省不强制必填，main 里推导兜底
            for pv in route.get("path_vars", []):
                inferable = group_name == "databases" and pv == "db"
                act_parser.add_argument(
                    f"--{pv.replace('_', '-')}",
                    required=not inferable,
                    default=None,
                    help=f"路径变量 {pv}" + ("（缺省时从 --db-ref 推导）" if inferable else ""),
                )

            # query 参数
            for q in route.get("query", []):
                if q == "workspace_id":
                    continue  # 已在动作级统一注册（上方），防重复定义
                act_parser.add_argument(f"--{q.replace('_', '-')}", default=None, help=f"查询参数 {q}")

            # body 参数
            for b in route.get("body", []):
                if b == "confirm":
                    continue  # flag 单独处理
                if b == "workspace_id":
                    continue  # 已在动作级统一注册（上方），防重复定义
                act_parser.add_argument(f"--{b.replace('_', '-')}", default=None, help=f"请求体参数 {b}")
                # 文本内容参数（sql/code）支持从文件读原文：多行/含反引号内容经 shell
                # 引号内联会被 cmd 拆散（Windows），统一写文件后 --sql-file/--code-file 传
                if b in ("sql", "code"):
                    act_parser.add_argument(
                        f"--{b.replace('_', '-')}-file",
                        default=None,
                        help=f"请求体参数 {b} 从文件读原文（多行 SQL/代码推荐，避免 shell 引号拆散）",
                    )

            # flag（布尔）
            for f in route.get("flag", []):
                act_parser.add_argument(f"--{f.replace('_', '-')}", action="store_true", help=f"标志 {f}")

            # 整体 JSON body 命令（§6.1：--json-file <path> / - = stdin）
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

    group = args.group
    action = args.action
    # env JIUWENSWARM_WORKSPACE_ID 是 AgentServer 给 bash 子进程注入的会话工作空间
    # （workspace_context.current_workspace 解析链同源）——skill 脚本链
    # （analysis_flow → dwcli_client → dwcli）不显式传 --workspace-id 时靠它兜底，
    # 否则 HTTP 请求无 workspace 上下文，服务端 _with_workspace 落到全局默认空间，
    # execute guard 会把「源确实绑定了本空间」误判为不在授权范围（ST run 实测）。
    _ws = getattr(args, "workspace_id", None) or os.environ.get("JIUWENSWARM_WORKSPACE_ID", "").strip() or None
    global _ACTIVE_WORKSPACE_ID
    _ACTIVE_WORKSPACE_ID = _ws
    route = ROUTES.get(group, {}).get(action)
    if not route:
        _emit({"error": f"unknown route: {group} {action}"})
        sys.exit(2)

    base = args.base or ""

    # 整体 JSON body 命令（§6.1：--json-file / stdin）
    if route.get("json_body"):
        jf = getattr(args, "json_file", None)
        if not jf:
            _emit({"error": "该命令需要 --json-file <path> 或 -（stdin）"})
            sys.exit(2)
        try:
            body = _read_json_body(jf)
        except (OSError, ValueError) as exc:
            _emit({"error": str(exc)})
            sys.exit(2)
        # workspace_id 注入 body（setdefault，不覆盖调用方显式值）：服务端
        # _with_workspace 只认 query/header，body 型 workspace_id 由各端点自行读取。
        _ws = getattr(args, "workspace_id", None)
        if body is not None and _ws and "workspace_id" not in body:
            body["workspace_id"] = _ws
        # query 同步注入：_with_workspace 的 workspace 解析只看 query/header，body 里的
        # workspace_id 救不了 400（json_body 路由曾因此必挂——多工作空间环境一律报
        # "workspace_id is required"，Agent 被迫弃用 dwcli 改手写 urllib 直调）。
        json_query_params = {"workspace_id": _ws} if _ws else None
        path = route["path"]
        for pv in route.get("path_vars", []):
            val = getattr(args, pv, None)
            if val is not None:
                path = path.replace(f"{{{pv}}}", urllib.parse.quote(str(val), safe=""))
            else:
                _emit(
                    {
                        "error": f"缺少路径变量 --{pv.replace('_', '-')}："
                        "db-ref 未自带库名（如 doris:// 或 sqlite://…），请显式传入"
                    }
                )
                sys.exit(2)
        result = _call_api(
            route["method"], path, json_query_params, body, base=base, absolute_path=route.get("absolute_path", False)
        )
        _emit(result)
        sys.exit(_exit_code_for(result))

    # 收集 query params
    query_params = {}
    for q in route.get("query", []):
        val = getattr(args, q, None)
        if val is not None:
            query_params[q] = val
    # 全局 --workspace-id：对所有 HTTP 路由生效（P4-1）。ROUTES 已登记 workspace_id
    # 的路由按正常 query 处理；未登记的路由统一在此注入，防静默吞参（历史陷阱）。
    _ws = getattr(args, "workspace_id", None)
    if _ws and "workspace_id" not in query_params and not route.get("absolute_path", False):
        query_params["workspace_id"] = _ws
    try:
        query_params = _convert_ints(query_params, _INT_PARAM_NAMES)
    except ValueError as exc:
        _emit({"error": f"参数类型错误: {exc}"})
        sys.exit(2)

    # 收集 path vars → 替换 path 中的 {var}
    path = route["path"]
    missing_pv = None
    for pv in route.get("path_vars", []):
        val = getattr(args, pv, None)
        if val is not None:
            path = path.replace(f"{{{pv}}}", urllib.parse.quote(str(val), safe=""))
        else:
            missing_pv = pv
    if missing_pv:
        _emit(
            {
                "error": f"缺少路径变量 --{missing_pv.replace('_', '-')}："
                "db-ref 未自带库名（如 doris:// 或 sqlite://…），请显式传入"
            }
        )
        sys.exit(2)

    # 收集 body（值支持 @file 前缀，§6.1；文本参数 sql/code 另支持 --sql-file/--code-file 读原文）
    body = {}
    for b in route.get("body", []):
        if b == "confirm":
            body["confirm"] = getattr(args, "confirm", False)
            continue
        val = getattr(args, b, None)
        if val is None and b in ("sql", "code"):
            file_attr = getattr(args, f"{b}_file", None)
            if file_attr is not None:
                try:
                    val = Path(file_attr).read_text(encoding="utf-8")
                except OSError as exc:
                    _emit({"error": f"读取 --{b}-file 失败: {exc}"})
                    sys.exit(2)
        if val is not None:
            try:
                body[b] = _resolve_value(val)
            except (OSError, ValueError) as exc:
                _emit({"error": str(exc)})
                sys.exit(2)
        elif b == "role":
            body[b] = "business"

    # flag
    for f in route.get("flag", []):
        body[f] = getattr(args, f, False)

    # json_body 路由：workspace_id 注入 body（setdefault，不覆盖调用方显式值）。
    # 服务端 _with_workspace 只认 query/header，POST body 的 workspace_id 由
    # 各端点自行读取（dashboard import-from-report 等场景）。
    if body and getattr(args, "workspace_id", None) and "workspace_id" not in body:
        body["workspace_id"] = getattr(args, "workspace_id")

    result = _call_api(
        route["method"], path, query_params, body or None, base=base, absolute_path=route.get("absolute_path", False)
    )
    _emit(result)
    sys.exit(_exit_code_for(result))


def _exit_code_for(result: dict) -> int:
    """退出码映射（§6.1）：0 成功；1 业务失败（HTTP 4xx/5xx 或 ok:false）；2 连接/参数错误。"""
    if (result.get("error_code") or result.get("error")) == "WORKSPACE_CONTEXT_REQUIRED":
        return 2
    if result.get("ok") is False and result.get("status") != "error":
        return 1
    if result.get("status") != "error":
        return 0
    if "http_code" in result:
        return 1
    return 2
