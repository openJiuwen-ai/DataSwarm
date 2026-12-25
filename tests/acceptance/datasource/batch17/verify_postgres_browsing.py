# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""PostgreSQL DAO/API browsing against an existing dedicated fixture.

Provide --pg-root and explicit POSTGRES_USER/POSTGRES_PASSWORD or --pg-config.
An explicitly empty password is accepted. Missing configuration blocks before
port probes or pg_ctl. A stopped dedicated instance is started and stopped by
this invocation; an already running instance is left running. Fixture tables
remain unchanged, and saved source/workspace metadata uses a temporary tree.
"""
from __future__ import annotations

import argparse
import json
import os
import socket
import subprocess
import sys
import tempfile
from contextlib import ExitStack
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch
from urllib.parse import quote

ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(Path(__file__).resolve().parents[4]))
OUTPUT = ROOT / "artifact" / "datasource-validation" / "logs"


class Blocked(RuntimeError):
    pass


def credentials(config_path=None):
    """Read only explicitly supplied credentials; an explicit empty password is valid."""
    if config_path is not None:
        try:
            config = json.loads(config_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raise Blocked("--pg-config must be a readable JSON object with user and password strings") from None
        if not isinstance(config, dict):
            raise Blocked("--pg-config must contain user and password strings")
        user, password = config.get("user"), config.get("password")
    else:
        user, password = os.environ.get("POSTGRES_USER"), os.environ.get("POSTGRES_PASSWORD")
    if not isinstance(user, str) or not user.strip() or not isinstance(password, str):
        raise Blocked("Set POSTGRES_USER and POSTGRES_PASSWORD explicitly, "
                      "or provide --pg-config with user and password; password may be empty")
    return user, password


def redacted_error(error, password):
    text = str(error)
    return (text.replace(password, "[REDACTED]") if password else text)[:1500]


def listening(port):
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=1):
            return True
    except OSError:
        return False


def normalized(rows):
    output = []
    for row in rows:
        values = []
        for value in row:
            try:
                values.append(f"{float(value):.4f}")
            except (TypeError, ValueError):
                values.append(str(value))
        output.append(values)
    return output


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pg-root", type=Path,
                        help="Required existing dedicated root containing pgsql/bin/pg_ctl.exe and pgdata")
    parser.add_argument("--pg-config", type=Path,
                        help="Private JSON with user/password; "
                             "otherwise both POSTGRES_USER and POSTGRES_PASSWORD must be set")
    parser.add_argument("--port", type=int, default=55432)
    parser.add_argument("--output", type=Path, default=OUTPUT / "local-closeout-20261025-postgres-browsing-result.json")
    args = parser.parse_args(argv)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    records = []
    report = {"started_at_utc": datetime.now(UTC).isoformat(), "checks": records,
              "started_postgres": False, "owned_postgres_stopped": False,
              "boundaries": ["Existing dedicated local PostgreSQL fixture; password rejection is not covered.",
                             ("Actual /v1 operations through KnowledgeEngineClient(LocalTransport()); "
                              "browser and network HTTP listener are not exercised."),
                             "The last preview page is the 10000-row browsing window, not the full 50000-row table."]}
    password = ""

    def check(name, fn):
        try:
            detail = fn()
            records.append({"gate": name, "status": "passed", "detail": detail})
            print(f"[OK] {name}: {detail}", flush=True)
        except Exception as exc:  # noqa: BLE001 — 验收门禁要把任何异常记成 failed 并继续跑后续门禁
            detail = redacted_error(exc, password)
            records.append({"gate": name, "status": "failed", "error_type": type(exc).__name__, "detail": detail})
            print(f"[FAIL] {name}: {type(exc).__name__}: {detail}", flush=True)

    def control(*arguments):
        return subprocess.run([str(pg_ctl), "-D", str(data), *arguments], check=False,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=40,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))

    try:
        if args.pg_root is None:
            raise Blocked("Provide --pg-root for an existing dedicated PostgreSQL acceptance instance")
        user, password = credentials(args.pg_config)
        pg_ctl = args.pg_root / "pgsql" / "bin" / "pg_ctl.exe"
        data = args.pg_root / "pgdata"
        if not pg_ctl.is_file() or not (data / "PG_VERSION").is_file():
            raise Blocked("Existing dedicated pg_ctl and initialized data directory are required")
        if control("status").returncode != 0:
            if listening(args.port):
                raise RuntimeError("Port is occupied by a different process; refusing to start or stop it")
            started = control("-o", f"-p {args.port} -h 127.0.0.1", "-l",
                              str(args.output.with_suffix(".server.log")), "-w", "-t", "30", "start")
            if started.returncode != 0:
                raise RuntimeError("Dedicated PostgreSQL could not start; inspect the server log")
            report["started_postgres"] = True

        from dataswarm.knowledge.client.engine_client import KnowledgeEngineClient
        from dataswarm.knowledge.engine.access import db_connector as dbc
        from dataswarm.knowledge.engine.access.business_data import get_dao
        from dataswarm.knowledge.engine.common import workspace_context as wc
        from dataswarm.knowledge.engine.common import workspace_store as ws
        from dataswarm.knowledge.engine.datasource import registry, store
        from dataswarm.knowledge.service.v1 import registry as v1_registry
        from dataswarm.knowledge.service.v1 import router
        from dataswarm.knowledge.service.v1.idempotency import MemoryIdempotencyStore
        from dataswarm.knowledge.service.v1.local import LocalTransport

        with ExitStack() as stack:
            temp = Path(stack.enter_context(
                tempfile.TemporaryDirectory(prefix="pg-browsing-", dir=args.output.parent))).resolve()
            stack.enter_context(patch.dict(os.environ, {}, clear=False))
            for key in list(os.environ):
                if key.startswith("POSTGRES_") or key in {"JIUWENSWARM_DATASOURCE_DB", "JIUWENSWARM_ORCH_DB",
                                                          "JIUWENSWARM_WORKSPACE_ID"}:
                    os.environ.pop(key, None)
            os.environ["JIUWENSWARM_DEPLOY_SCHEMA_DIR"] = str(ROOT / "deploy" / "schema")
            config = {"host": "127.0.0.1", "port": args.port, "database": "dataswarm_batch2", "user": user,
                      "password": password}
            ref = registry.get_source_type("postgresql").build_ref(config)
            meta_ref = f"sqlite://{temp / 'metadata.db'}"
            workspace = "postgres-browsing"
            yaml = temp / "datasource.yaml"
            yaml.write_text(json.dumps({"workspaces": {workspace: {"name": "Local PostgreSQL browsing",
                                                                   "default_db": ref, "metadata_db": meta_ref}}}),
                            encoding="utf-8")
            stack.enter_context(patch.object(wc, "_config_path", lambda: yaml))
            stack.enter_context(patch.object(dbc, "_DATASOURCE_CONFIG", yaml))
            stack.enter_context(patch.object(ws, "_config_dir", lambda: temp))
            stack.enter_context(patch.object(ws, "_registry_path", lambda: temp / "workspaces.db"))
            token = wc.set_current(workspace)
            stack.callback(wc.reset, token)
            for target in (ref, meta_ref):
                stack.callback(dbc._invalidate, target, read_only=True)
                stack.callback(dbc._invalidate, target, read_only=False)
            stack.callback(store._initialized_refs.discard, meta_ref)
            store.insert_source("postgres-browsing", "postgresql", "Local PostgreSQL browsing", config, ref,
                                workspace_id=workspace)
            dbc.invalidate_source_credentials_cache()
            assert not any(key.startswith("POSTGRES_") for key in os.environ)
            assert get_dao(db_ref=ref).dao_type == "codec"
            v1_registry.load()
            # 幂等记录放内存，不写任何数据目录（本脚本只读，仍给统一入口配好存储）
            stack.callback(router.set_store, None)
            router.set_store(MemoryIdempotencyStore())
            # 经统一客户端调 /v1：不经过网络，但身份、校验和 envelope 与 HTTP 调用是同一套逻辑
            client = KnowledgeEngineClient(LocalTransport())

            def request(route, **params):
                payload = client.call("GET", route, query=params or None)
                assert not password or password not in json.dumps(payload, default=str)
                return payload

            base = "/v1/workspaces/" + quote(workspace, safe="") + "/data-sources/postgres-browsing"
            base_route = base + "/catalog/tables"

            def metadata():
                queries = []
                real_query = dbc.query

                def tracked(*values, **kwargs):
                    queries.append(values[1])
                    return real_query(*values, **kwargs)
                with patch.object(dbc, "query", tracked):
                    databases = request(base + "/catalog/schemas")["items"]
                    assert databases[0]["name"] == "dataswarm_batch2"
                    tables = request(base_route)["items"]
                    table = next(t for t in tables if t["name"] == "fact_orders")
                    assert table["row_count"] is None and table["column_count"] == 7
                    detail = request(base_route + "/fact_orders")["table"]
                    columns = {c["name"]: c for c in detail["columns"]}
                    assert columns["order_id"]["primary_key"] is True
                    assert columns["order_id"]["nullable"] is False
                    assert columns["channel_name"]["comment"]
                    assert detail["row_count"] is None and detail["preview_supported"] is True
                    assert not queries, "Metadata browsing submitted analytical SQL"
                return ("Saved credentials with no POSTGRES_* env; real PG catalog, 7 columns, "
                        "PK/nullability/comment; zero analytical queries.")
            check("A API metadata without COUNT", metadata)

            def first_page():
                payload = request(base_route + "/fact_orders/page", limit=10, offset=0)
                assert len(payload["rows"]) == 10 and len(payload["columns"]) == 7
                assert payload["total"] is None and payload["has_more"] is True
                assert payload["window_truncated"] is False
                return "10 real PG rows, total unknown, another page available."
            check("B API first preview page", first_page)

            def last_page():
                payload = request(base_route + "/fact_orders/page", limit=10, offset=9990)
                assert len(payload["rows"]) == 10 and payload["row_count"] == 10
                assert payload["total"] is None and payload["has_more"] is False
                assert payload["window_truncated"] is True and payload["truncated"] is True
                return "Final 10 rows of the 10000-row preview window; full-table completeness remains unknown."
            check("C API last bounded preview page", last_page)

            def fixture_unchanged():
                result = dbc.query(ref, 'SELECT COUNT(*), ROUND(SUM(order_amt)::numeric,2) FROM "fact_orders"')
                assert result["rows"][0][0] == 50000 and str(result["rows"][0][1]) == "2318839.92"
                return "Existing fixture unchanged: 50000 rows and sum=2318839.92."
            check("D existing fixture count and sum", fixture_unchanged)

            queries = {
                "Q1": ('SELECT ROUND(SUM(order_amt)::numeric,2) FROM "fact_orders"', [["2318839.9200"]]),
                "Q2": (('SELECT region_id, ROUND(SUM(order_amt)::numeric,2) AS v FROM "fact_orders" '
                        'GROUP BY region_id ORDER BY v DESC,region_id LIMIT 3'),
                       [["4.0000", "620606.7500"], ["2.0000", "620448.2500"], ["3.0000", "532051.4800"]]),
                "Q3": (("SELECT to_char(order_date,'YYYY-MM') AS m, ROUND(SUM(order_amt)::numeric,2) "
                        "FROM fact_orders WHERE order_date>=DATE '2026-01-01' GROUP BY m ORDER BY m LIMIT 3"),
                       [["2026-01", "99018.5000"], ["2026-02", "91174.2300"], ["2026-03", "97070.7000"]]),
                "Q4": (('SELECT category_id,COUNT(*) FROM "fact_orders" WHERE region_id<>9 AND order_amt IS NOT NULL '
                        'GROUP BY category_id ORDER BY category_id'),
                       [["1.0000", "10651.0000"], ["2.0000", "12425.0000"], ["3.0000", "10650.0000"],
                        ["4.0000", "12425.0000"]]),
                "Q5": (('SELECT ROUND(100.0*SUM(CASE WHEN order_amt IS NULL THEN 1 ELSE 0 END)/COUNT(*),3) '
                        'FROM "fact_orders"'), [["7.1420"]]),
            }
            for label, (sql, expected) in queries.items():
                def question(sql=sql, expected=expected):
                    actual = normalized(dbc.query(ref, sql, limit=10)["rows"])
                    assert actual == expected, actual
                    return actual
                check("E " + label, question)
    except Blocked as exc:
        detail = redacted_error(exc, password)
        records.append({"gate": "prerequisites", "status": "blocked", "detail": detail})
        print(f"[BLOCKED] {detail}")
    except Exception as exc:  # noqa: BLE001 — 启动/准备阶段失败要落进报告作为一条 failed
        records.append({"gate": "setup", "status": "failed", "error_type": type(exc).__name__,
                        "detail": redacted_error(exc, password)})
    finally:
        if report["started_postgres"]:
            stopped = control("-m", "fast", "-w", "-t", "30", "stop")
            report["owned_postgres_stopped"] = stopped.returncode == 0 and not listening(args.port)
            if not report["owned_postgres_stopped"]:
                records.append({"gate": "cleanup", "status": "failed",
                                "detail": "Owned PostgreSQL did not stop cleanly"})
        report["finished_at_utc"] = datetime.now(UTC).isoformat()
        report["totals"] = {name: sum(item["status"] == name for item in records)
                            for name in ("passed", "failed", "blocked")}
        args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
        print(json.dumps(report["totals"]))
        print("GATE_TOTALS: " + json.dumps({**report["totals"], "boundaries": len(report["boundaries"])}))
        print(f"Report: {args.output}")
    return 1 if report["totals"]["failed"] else 2 if report["totals"]["blocked"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
