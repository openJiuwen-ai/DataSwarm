# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""databases/controller.py — 库表管理 HTTP 路由分发。

路由前缀: /api/dataagent/databases/
  GET /databases
  GET /databases/{db}/tables
  GET /databases/{db}/tables/{table}
  GET /databases/{db}/tables/{table}/preview
  GET /databases/search            ?db_ref=&q=&top_k=
  GET /databases/schema-gap        ?db_ref=&business=&layers=
"""
from __future__ import annotations

from urllib.parse import unquote

from . import service as svc
from ..access.business_data.base import TableNotFoundError
from ..access.connectors.errors import QueryValidationError, SourceDisabledError, SourceNotFoundError
from ..datasource.access import resolve_source


_PREFIX = "/api/dataagent/databases"


def is_route(path: str) -> bool:
    return path.startswith(_PREFIX)


def _split(path: str) -> list[str]:
    """剥掉前缀后 split，返回 ['', <segment>, ...]。

    段经 unquote：前端 encodeURIComponent 编码中文库名/表名（文件源的库名
    是文件名，如 订单表.xlsx），parsed.path 保留编码态，不解码会导致
    validate_business_database_name 比对失败 → 数据资产页看不到表。
    """
    rel = path[len(_PREFIX):].rstrip("/")
    return [unquote(part) for part in rel.split("/")]


def _source_ref(handler, parsed, db_ref: str = "") -> str:
    source_id = handler._query_arg(parsed, "source_id") or ""
    workspace_id = handler._query_arg(parsed, "workspace_id") or None
    return str(resolve_source(source_id, db_ref, workspace_id).row["db_ref"])


def handle_get(handler, parsed) -> None:
    path = parsed.path.rstrip("/")
    parts = _split(path)
    try:
        # ['', ''] 或 [''] → list databases
        if len(parts) == 1 or (len(parts) == 2 and parts[1] == ""):
            _list_databases(handler, parsed)
            return
        # ['', 'search']
        if len(parts) == 2 and parts[1] == "search":
            db_ref = _source_ref(handler, parsed, handler._query_arg(parsed, "db_ref") or "")
            q = handler._query_arg(parsed, "q") or ""
            top_k = int(handler._query_arg(parsed, "top_k") or "10")
            handler._write_json(200, svc.search_tables(db_ref, q, top_k))
            return
        # ['', 'schema-gap']
        if len(parts) == 2 and parts[1] == "schema-gap":
            db_ref = _source_ref(handler, parsed, handler._query_arg(parsed, "db_ref") or "")
            business = handler._query_arg(parsed, "business") or ""
            layers = handler._query_arg(parsed, "layers") or "ODS,DWD,DWS,ADS"
            handler._write_json(200, svc.schema_gap_analysis(db_ref, business, layers))
            return
        # ['', '{db}', 'tables']
        if len(parts) == 3 and parts[2] == "tables":
            db_ref = _source_ref(handler, parsed, handler._query_arg(parsed, "db_ref") or "")
            handler._write_json(200, {"tables": svc.list_tables(db_ref)})
            return
        # ['', '{db}', 'tables', '{table}', 'preview']
        if (len(parts) == 5 and parts[2] == "tables" and parts[4] == "preview"):
            db_ref = _source_ref(handler, parsed, handler._query_arg(parsed, "db_ref") or "")
            limit = int(handler._query_arg(parsed, "limit") or "10")
            offset = int(handler._query_arg(parsed, "offset") or "0")
            handler._write_json(200, svc.preview_table(db_ref, parts[3], limit, offset))
            return
        # ['', '{db}', 'tables', '{table}']
        if len(parts) == 4 and parts[2] == "tables":
            db_ref = _source_ref(handler, parsed, handler._query_arg(parsed, "db_ref") or "")
            handler._write_json(200, svc.get_table_detail(db_ref, parts[3]))
            return
    except (IndexError, ValueError, QueryValidationError) as exc:
        handler._write_json(400, {"error": "bad_request", "detail": str(exc)})
        return
    except (SourceNotFoundError, SourceDisabledError) as exc:
        handler._write_json(403, {"error": exc.code, "detail": str(exc)})
        return
    except TableNotFoundError as exc:
        # 表不在数据源目录里（含跨 schema 裸名歧义）：是「找不到」，不是服务端故障。
        # 500 internal_error 会让技能侧只能报 UNKNOWN（hint 指向查数据库日志）。
        # 只认专用类型：LookupError 是 KeyError 的基类，按它捕获会把服务端缺陷
        # 伪装成 404。
        handler._write_json(404, {"error": "not_found", "detail": str(exc)})
        return
    except Exception as exc:
        handler._write_json(500, {"error": "internal_error", "detail": str(exc)})
        return
    handler._write_json(404, {"error": "not_found"})


def handle_post(handler, parsed) -> None:
    path = parsed.path.rstrip("/")
    # POST /databases/schema-snapshot —— 批量全表 schema/索引/DDL 快照（方案批次 2 / G18）
    if path == "/api/dataagent/databases/schema-snapshot":
        from .._common import read_body
        body = read_body(handler)
        from ..datasource.access import resolve_source

        request = body or {}
        try:
            db_ref = resolve_source(str(request.get("source_id") or ""),
                                    str(request.get("db_ref") or ""),
                                    request.get("workspace_id")).row["db_ref"]
        except Exception as exc:
            handler._write_json(400, {"error": "source_unavailable", "detail": str(exc)})
            return
        tables = (body or {}).get("tables")
        handler._write_json(200, svc.schema_snapshot(db_ref, tables=tables,
                                                    columns_only=(body or {}).get("columns_only") is True))
        return
    handler._write_json(404, {"error": "not_found"})


# --------------------------------------------------------------------------
# 辅助
# --------------------------------------------------------------------------
def _list_databases(handler, parsed) -> None:
    """GET /api/dataagent/databases。

    多源形态：不带 source_id 不再报错死路，改为枚举当前 workspace 的已注册源
    （agent 的源发现入口）；带 source_id 维持原语义（DAO 列库）。
    """
    source_id = handler._query_arg(parsed, "source_id") or ""
    workspace_id = handler._query_arg(parsed, "workspace_id") or None
    if not source_id:
        from ..datasource import store as ds_store
        from dataswarm.knowledge.engine.common import workspace_context

        try:
            context = (workspace_context.resolve(workspace_id) if workspace_id
                      else workspace_context.current_workspace())
            rows = ds_store.list_sources_readonly(workspace_id=context.workspace_id or None)
        except Exception as exc:  # noqa: BLE001 —— 无 workspace 上下文按原 400 契约
            handler._write_json(400, {"error": getattr(exc, "code", "bad_request"), "detail": str(exc)})
            return
        sources = [{"source_id": r.get("source_id"), "type": r.get("source_type")}
                   for r in rows if r.get("workspace_id") == context.workspace_id]
        handler._write_json(200, {
            "databases": [], "workspace_id": context.workspace_id, "sources": sources,
            "hint": "multi-source workspace: pass ?source_id=<one of sources> to list its databases "
                    "(see also: dwcli datasource current)"})
        return
    try:
        resolved = resolve_source(source_id, workspace_id=workspace_id)
        databases = svc.list_databases(resolved.row["db_ref"])
        handler._write_json(200, {"databases": databases, "workspace_id": resolved.workspace_id,
                                  "source_id": resolved.row["source_id"]})
    except (ValueError, QueryValidationError, SourceNotFoundError, SourceDisabledError) as exc:
        # WorkspaceBusinessNotBound 等 workspace 校验：400 带错误码
        handler._write_json(400, {"error": getattr(exc, "code", "bad_request"), "detail": str(exc)})
    except Exception as exc:
        handler._write_json(500, {"error": "doris_unavailable", "detail": str(exc)})
