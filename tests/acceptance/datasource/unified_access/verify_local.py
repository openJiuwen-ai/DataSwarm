"""Run installed skill scripts through real CLI/HTTP against isolated local sources.

The skill scripts run as subprocesses and reach the engine over real HTTP through dwcli. The
engine side is an in-process listener that serves only the formal ``/v1`` API through the same
HTTP adapter the engine process uses (``dataswarm.knowledge.service.v1.http``).

No existing service, database, model, or user runtime is modified. The temporary
runtime copies the NL2SQL and shared skill directories from this checkout.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import csv
from decimal import Decimal
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading

ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(Path(__file__).resolve().parents[4]))


@contextmanager
def isolated_environment(values):
    previous = dict(os.environ)
    for name in ("JIUWENSWARM_ORCH_DB", "JIUWENSWARM_DATASOURCE_DB", "JIUWENSWARM_WORKSPACE_ID"):
        os.environ.pop(name, None)
    os.environ.update(values)
    try:
        yield
    finally:
        os.environ.clear()
        os.environ.update(previous)


def verify(output: Path) -> dict:
    import duckdb
    from openpyxl import Workbook
    import yaml

    output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="unified_access_") as directory:
        task_root = Path(directory)
        runtime = task_root / "runtime"
        skills = runtime / "agent/workspace/skills"
        for name in ("_dw_common", "nl2sql"):
            shutil.copytree(ROOT / "dataswarm/skills" / name, skills / name)
        sources = task_root / "sources"
        sources.mkdir()
        sqlite_path = sources / "orders.db"
        with sqlite3.connect(sqlite_path) as connection:
            connection.execute("CREATE TABLE orders(region TEXT,amount INTEGER)")
            connection.executemany("INSERT INTO orders VALUES (?,?)", [("east", 12), ("west", 7), ("east", 3)])
        (sources / "orders.csv").write_text("region,amount\neast,12\nwest,7\neast,3\n", encoding="utf-8")
        (sources / "orders.json").write_text(json.dumps([
            {"region": "east", "amount": 12}, {"region": "west", "amount": 7}, {"region": "east", "amount": 3}
        ]), encoding="utf-8")
        with duckdb.connect(str(sources / "orders.duckdb")) as connection:
            connection.execute("CREATE TABLE orders AS SELECT 'east' AS region, 12 AS amount UNION ALL "
                               "SELECT 'west',7 UNION ALL SELECT 'east',3")
            parquet = str(sources / "orders.parquet").replace("'", "''")
            connection.execute(f"COPY orders TO '{parquet}' (FORMAT PARQUET)")
        workbook = Workbook()
        sheet = workbook.active
        for row in [("region", "amount"), ("east", 12), ("west", 7), ("east", 3)]:
            sheet.append(row)
        workbook.save(sources / "orders.xlsx")
        workbook.close()

        env = {"JIUWENSWARM_DATA_DIR": str(runtime), "JIUWENSWARM_DATA_ROOTS": str(sources),
               "JIUWENSWARM_DEPLOY_SCHEMA_DIR": str(ROOT / "deploy/schema"), "PYTHONUTF8": "1",
               "PYTHONIOENCODING": "utf-8", "DATASWARM_METRICS_EMB_ENABLED": "false"}
        with isolated_environment(env):
            from dataswarm.knowledge.service.v1 import http as v1_http, registry, router
            from dataswarm.knowledge.service.v1.idempotency import MemoryIdempotencyStore
            from dataswarm.knowledge.engine.datasource import store
            from dataswarm.knowledge.engine.access.connectors.sqlalchemy_connector import clear_engine_cache
            from dataswarm.knowledge.engine.access import db_connector
            from dataswarm.knowledge.engine.common import workspace_context

            records = {}
            configs = {}
            definitions = [("sqlite", "orders.db"), ("csv", "orders.csv"), ("json", "orders.json"),
                           ("parquet", "orders.parquet"), ("excel", "orders.xlsx"), ("duckdb", "orders.duckdb")]
            for kind, filename in definitions:
                location = sources / filename
                config = {"path": str(location)} if kind == "sqlite" else {
                    "location": str(location), "table_name": "orders"}
                ref = f"sqlite://{location}" if kind == "sqlite" else db_connector.build_file_source_ref(kind, str(location), "orders")
                records[kind] = {"default_db": ref, "metadata_db": f"sqlite://{task_root / (kind + '-meta.db')}"}
                configs[kind] = config
            records["ddl"] = {"default_db": "ddl://0123456789abcdef",
                              "metadata_db": f"sqlite://{task_root / 'ddl-meta.db'}"}
            config_dir = runtime / "config"
            config_dir.mkdir(parents=True, exist_ok=True)
            (config_dir / "datasource.yaml").write_text(yaml.safe_dump({"workspaces": records}), encoding="utf-8")
            for kind, record in records.items():
                if kind == "ddl":
                    config = {"dialect": "postgres", "ddl_text": "CREATE TABLE orders(region TEXT,amount INTEGER)"}
                else:
                    config = configs[kind]
                store.insert_source("fixture", kind, "fixture", config, record["default_db"], workspace_id=kind)

            # 进程内只提供 /v1：和引擎进程用同一个 HTTP 适配层（读请求 → 分发 → 写回信封）。
            # 幂等记录放内存：这个临时运行时不需要往数据目录写任何东西
            registry.load()
            router.set_store(MemoryIdempotencyStore())

            class Handler(BaseHTTPRequestHandler):
                def _serve(self):
                    if v1_http.is_route(self.path):
                        v1_http.handle(self, self.command)
                    else:
                        self.send_error(404, "only the /v1 API is served")

                do_GET = do_POST = do_PATCH = do_PUT = do_DELETE = _serve

                def log_message(self, *_args):
                    pass

            server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            cases = []
            try:
                child_env = {**os.environ, "DWAGENT_BASE": f"http://127.0.0.1:{server.server_port}"}
                for kind, record in records.items():
                    # 技能按已登记的数据源取数：每个夹具工作空间里登记的源叫 fixture
                    child_env["JIUWENSWARM_WORKSPACE_ID"] = kind
                    child_env["JIUWENSWARM_SOURCE_ID"] = "fixture"

                    def run(script, *arguments):
                        command = [sys.executable, str(skills / "nl2sql/scripts" / script), *arguments]
                        result = subprocess.run(command, cwd=ROOT, env=child_env, capture_output=True, timeout=45)
                        raw = result.stdout.decode("utf-8", errors="replace")
                        if result.returncode:
                            raise AssertionError(f"{kind}/{script}: " + result.stderr.decode("utf-8", errors="replace")[-2000:])
                        payload = json.loads(raw)
                        (output / f"{kind}-{script.removesuffix('.py')}.json").write_text(
                            json.dumps(payload, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
                        return payload

                    found = run("recall_tables.py", "--query", "orders")
                    assert found["items"], (kind, found)
                    table = found["items"][0]["name"]
                    metadata = run("get_schema.py", "--table", table)
                    assert {c["name"] for c in metadata["columns"]} == {"region", "amount"}
                    sql = f"SELECT SUM(amount) AS total FROM {table}"
                    if kind == "ddl":
                        check = run("explain_sql.py", "--sql", sql, "--static-only")
                        assert check["status"] == "STATIC_ONLY" and check["executed"] is False
                        cases.append({"source": kind, "status": "pass", "mode": "structure_and_generation"})
                        continue
                    values = run("sample_dim_values.py", "--table", table, "--columns", "region")
                    assert set(values["dim_columns"][0]["values"]) == {"east", "west"}
                    count = run("check_table_rows.py", "--tables", table)
                    assert count["tables"][0]["row_count"] == 3
                    plan = run("explain_sql.py", "--sql", sql)
                    assert plan["status"] == "CHECKED"
                    result = run("execute_sql.py", "--sql", sql)
                    assert result["row_count"] == 1 and result["data_scope"]["complete"] is True
                    csv_path = Path(result["export"]["file"])
                    with csv_path.open(encoding="utf-8", newline="") as stream:
                        rows = list(csv.reader(stream))
                    assert len(rows) == 2 and rows[0] == ["total"] and Decimal(rows[1][0]) == 22, (kind, rows)
                    shutil.copyfile(csv_path, output / f"{kind}-result.csv")
                    csv_path.unlink()
                    token = workspace_context.set_current(kind)
                    try:
                        from dataswarm.knowledge.engine.analysis import execute

                        analysis = execute.execute_request({"source_id": "fixture", "sql": sql})
                        assert analysis["ok"] and Decimal(str(analysis["rows"][0][0])) == 22, analysis
                        assert analysis["data_scope"] == result["data_scope"]
                    finally:
                        workspace_context.reset(token)
                    cases.append({"source": kind, "status": "pass", "preflight": plan["status"],
                                  "total": 22, "analysis_and_nl2sql_equal": True})
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=5)
                router.set_store(None)
                clear_engine_cache()
                db_connector.close_all()
            hashes = {str(path.relative_to(skills)): hashlib.sha256(path.read_bytes()).hexdigest()
                      for path in skills.rglob("*") if path.is_file() and "__pycache__" not in path.parts}
            report = {"status": "pass", "checkout": str(ROOT),
                      "transport": "real CLI subprocess + HTTP to an in-process /v1 listener",
                      "runtime": "isolated temporary skill copy", "cases": cases, "runtime_hashes": hashes,
                      "limits": "No real model or external database/cloud source tested"}
            (output / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
            return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args()
    report = verify(args.output_dir.resolve())
    print(json.dumps({"status": report["status"], "cases": report["cases"]}, ensure_ascii=True, indent=2))
