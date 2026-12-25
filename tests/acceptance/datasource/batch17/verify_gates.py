# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""API acceptance for source lifecycle, browsing, queries and knowledge.

Use --fixture-dir and --sources; Redis requires --redis-server or redis-server
on PATH. Workspaces and SQLite metadata are temporary. The optional Redis peer
is owned by this invocation. No browser, HTTP listener or LLM is exercised.
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from collections import defaultdict
from contextlib import ExitStack, contextmanager
from datetime import UTC, date, datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from functools import partial
from pathlib import Path
from unittest.mock import patch
from urllib.parse import quote

ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(Path(__file__).resolve().parents[4]))
OUTPUT = ROOT / "artifact" / "datasource-validation"
EXPECTED = {
    "Q1": [["2318839.9200"]],
    "Q2": [["4.0000", "620606.7500"], ["2.0000", "620448.2500"], ["3.0000", "532051.4800"]],
    "Q3": [["2026-01", "99018.5000"], ["2026-02", "91174.2300"], ["2026-03", "97070.7000"]],
    "Q4": [["1.0000", "10651.0000"], ["2.0000", "12425.0000"], ["3.0000", "10650.0000"], ["4.0000", "12425.0000"]],
    "Q5": [["7.1420"]],
}


class Blocked(RuntimeError):
    pass


def require(condition, message):
    if not condition:
        raise AssertionError(message)


def normalized(rows):
    def cell(value):
        try:
            return format(Decimal(str(value)).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP), "f")
        except (InvalidOperation, ValueError):
            return str(value)
    return [[cell(value) for value in row] for row in rows]


def fixture_rows(path):
    if not path.is_file():
        raise Blocked("Existing fact_orders.csv fixture is required")
    with path.open(encoding="utf-8", newline="") as stream:
        rows = list(csv.DictReader(stream))
    require(len(rows) == 50000 and {int(r["order_id"]) for r in rows} == set(range(1, 50001)),
            "Fixture must have 50000 unique IDs")
    regions, months, categories = defaultdict(Decimal), defaultdict(Decimal), defaultdict(int)
    total, nulls, sentinel = Decimal(0), 0, 0
    for row in rows:
        region, category = int(row["region_id"]), int(row["category_id"])
        sentinel += region == 9
        if not row["order_amt"]:
            nulls += 1
            continue
        amount = Decimal(row["order_amt"])
        total += amount
        regions[region] += amount
        if date.fromisoformat(row["order_date"]) >= date(2026, 1, 1):
            months[row["order_date"][:7]] += amount
        if region != 9:
            categories[category] += 1
    answers = {"Q1": normalized([[total]]),
               "Q2": normalized(sorted(regions.items(), key=lambda item: (-item[1], item[0]))[:3]),
               "Q3": normalized(sorted(months.items())[:3]), "Q4": normalized(sorted(categories.items())),
               "Q5": normalized([[Decimal(100) * nulls / len(rows)]])}
    require((nulls, sentinel) == (3571, 299) and answers == EXPECTED, "Independent CSV/Decimal baseline mismatch")
    return rows


def questions(table):
    quoted = '"' + table.replace('"', '""') + '"'
    prefix = (f"WITH facts AS (SELECT CAST(order_date AS DATE) AS order_date, CAST(region_id AS INTEGER) AS region_id, "
              f"CAST(category_id AS INTEGER) AS category_id, CAST(order_amt AS DECIMAL(18,2)) AS order_amt "
              f"FROM {quoted}) ")
    return {"Q1": prefix + "SELECT ROUND(SUM(order_amt),2) FROM facts",
            "Q2": prefix + ("SELECT region_id,ROUND(SUM(order_amt),2) AS v FROM facts GROUP BY region_id "
                            "ORDER BY v DESC,region_id LIMIT 3"),
            "Q3": prefix + ("SELECT strftime(order_date,'%Y-%m') AS m,ROUND(SUM(order_amt),2) FROM facts "
                            "WHERE order_date>=DATE '2026-01-01' GROUP BY m ORDER BY m LIMIT 3"),
            "Q4": prefix + ("SELECT category_id,COUNT(*) FROM facts WHERE region_id<>9 AND order_amt IS NOT NULL "
                            "GROUP BY category_id ORDER BY category_id"),
            "Q5": prefix + ("SELECT ROUND(100.0*SUM(CASE WHEN order_amt IS NULL THEN 1 ELSE 0 END)/COUNT(*),3) "
                            "FROM facts")}


class Harness:
    def __init__(self, temp, fixture, records):
        from dataswarm.knowledge.client.engine_client import EngineError, KnowledgeEngineClient
        from dataswarm.knowledge.engine.access import db_connector
        from dataswarm.knowledge.engine.common import workspace_context, workspace_store
        from dataswarm.knowledge.engine.datasource import store
        from dataswarm.knowledge.service.v1 import registry
        from dataswarm.knowledge.service.v1.local import LocalTransport
        registry.load()
        self.error = EngineError
        # 经统一客户端调 /v1：不经过网络，但身份、校验、幂等和 envelope 与 HTTP 调用是同一套逻辑
        self.client = KnowledgeEngineClient(LocalTransport())
        self.store, self.dbc, self.wc, self.ws = store, db_connector, workspace_context, workspace_store
        self.temp, self.fixture, self.records = temp, fixture, records
        self.sources, self.secrets = {}, []

    def safe(self, value):
        text = str(value)
        for secret in self.secrets:
            text = text.replace(secret, "[REDACTED]")
        return text[:1500]

    def check(self, name, function):
        try:
            detail, status = function(), "passed"
        except Blocked as exc:
            detail, status = self.safe(exc), "blocked"
        except Exception as exc:  # noqa: BLE001 — 验收门禁要把任何异常记成 failed 并继续跑后续门禁
            detail, status = self.safe(f"{type(exc).__name__}: {exc}"), "failed"
        self.records.append({"gate": name, "status": status, "detail": detail})
        print(f"[{status.upper()}] {name}: {self.safe(detail)}", flush=True)
        return status == "passed"

    def _path(self, workspace, route):
        return "/v1/workspaces/" + quote(workspace, safe="") + route

    def request(self, method, route, workspace, body=None, expected=200, query=None):
        """Call one ``/v1`` operation; returns the envelope ``data`` (or the error for a refusal)."""
        try:
            result = self.client.call(method, self._path(workspace, route), query=query or None, body=body)
        except self.error as error:
            raw = error.code + ": " + error.message
            serialized = json.dumps(error.details, default=str)
            require(not any(secret in raw + serialized for secret in self.secrets),
                    "HTTP error exposed credentials")
            require(expected >= 400 and error.status == expected,
                    f"HTTP {error.status} {error.code}: {self.safe(raw)}")
            return error
        require(expected in (200, 201), f"Expected HTTP {expected} but the call succeeded")
        serialized = json.dumps(result, default=str)
        require(not any(secret in serialized for secret in self.secrets), "HTTP response exposed credentials")
        return result

    def rejection(self, method, route, workspace, body=None):
        """Call an operation the engine must refuse; returns the :class:`EngineError` it raised."""
        try:
            self.client.call(method, self._path(workspace, route), body=body)
        except self.error as error:
            return error
        raise AssertionError(f"The engine accepted {method} {route} in {workspace}")

    @contextmanager
    def scope(self, kind):
        # 数据源只属于登记它的工作空间，引擎层的后续读取都在这个空间里进行
        token = self.wc.set_current(self.sources[kind]["owner"])
        try:
            yield
        finally:
            self.wc.reset(token)

    def lifecycle(self, kind, config=None):
        owner, consumer, source_id = "owner-" + kind, "consumer-" + kind, "source-" + kind
        self.ws.create_workspace(owner, workspace_id=owner)
        self.ws.create_workspace(consumer, workspace_id=consumer)
        if kind == "ddl":
            initial = {"ddl_text": 'CREATE TABLE "sales/orders" (order_id BIGINT PRIMARY KEY)', "dialect": "postgres"}
            update = {"ddl_text": ('CREATE TABLE "sales/orders" (order_id BIGINT PRIMARY KEY, '
                                   'order_date DATE NOT NULL, region_id INTEGER NOT NULL, '
                                   'category_id INTEGER NOT NULL, order_amt DECIMAL(18,2), order_qty INTEGER NOT NULL, '
                                   'channel_name VARCHAR(16) NOT NULL)')}
        elif kind in ("parquet", "json"):
            path = self.fixture / f"fact_orders.{kind}"
            if not path.is_file():
                raise Blocked(f"Existing fact_orders.{kind} fixture is required")
            initial = {"location": str(path), "table_name": "initial_orders"}
            update = {"table_name": "fact_orders"}
        elif kind == "csv":
            initial_file = self.temp / "initial_orders.csv"
            shutil.copyfile(self.fixture / "fact_orders.csv", initial_file)
            initial, update = {"path": str(initial_file)}, {"path": str(self.fixture / "fact_orders.csv")}
        else:
            initial, update = dict(config), {"max_keys": 60000, "password": ""}
        body = {"source_id": source_id, "type": kind, **initial}
        created = self.request("POST", "/data-sources", owner, body, expected=201)
        require(created.get("source_id") == source_id and created.get("workspace_id") == owner,
                "Create did not register the owner source")
        require(created.get("schema_derivation") == {"status": "queued"}, "Create did not schedule schema enrichment")
        require(created.get("semantic_collection", {}).get("status") == "queued"
                and created["semantic_collection"].get("run_id"), "Create did not return a semantic task")
        source_path = "/data-sources/" + quote(source_id, safe="")
        updated = self.request("PATCH", source_path, owner, update)
        ref = updated["db_ref"]
        # 跨工作空间绑定已退役：没有 /v1 接口，数据源只属于登记它的工作空间
        retired = self.rejection("POST", "/data-sources:bind", consumer, {"source_id": source_id})
        require(retired.status == 404 and retired.code == "NOT_FOUND", "Retired bind still has a /v1 operation")
        refused = self.rejection("GET", source_path, consumer)
        require(refused.status == 404 and refused.code == "SOURCE_NOT_FOUND",
                "Another workspace could read the source")
        require(self.scheduled_semantic_runs[-1:] == [
            {"workspace_id": owner, "source_id": source_id, "trigger_type": "binding"}],
            "Semantic scheduling lost registered source arguments")
        stored = self.store.get_source(source_id, workspace_id=owner)
        if kind == "redis":
            require(stored["config"]["password"] == initial["password"], "Blank update lost Redis password")
        else:
            require(ref != created["db_ref"], "Update did not change the source reference")
        require(self.store.get_source(source_id, workspace_id=consumer) is None,
                "Other workspace unexpectedly owns a copy of the source")
        self.sources[kind] = {"ref": ref, "owner": owner, "consumer": consumer, "source_id": source_id}
        return "In-process /v1 create/update and retired cross-space bind persisted and restored source settings"

    def browse(self, kind):
        entry = self.sources[kind]
        workspace, source_id = entry["owner"], entry["source_id"]
        source_path = "/data-sources/" + quote(source_id, safe="")
        databases = self.request("GET", source_path + "/catalog/schemas", workspace)["items"]
        require(len(databases) == 1, "Expected one logical database for the source")
        name = databases[0]["name"]
        tables_path = source_path + "/catalog/tables"
        tables = self.request("GET", tables_path, workspace)["items"]
        require(len(tables) == 1, "Expected one fixture table")
        table = tables[0]["name"]
        entry["table"] = table
        # 选源只认 source_id：把完整连接引用编码后填进编号段查不到源。
        refused = self.rejection("GET", "/data-sources/" + quote(entry["ref"], safe="") + "/catalog/tables",
                                 workspace)
        require(refused.status == 404 and refused.code == "SOURCE_NOT_FOUND",
                "Encoded full ref still selected a source")
        table_path = tables_path + "/" + quote(table, safe="")
        detail = self.request("GET", table_path, workspace)["table"]
        fixture_columns = {"order_id", "order_date", "region_id", "category_id", "order_amt", "order_qty",
                           "channel_name"}
        require(fixture_columns <= {column["name"] for column in detail["columns"]},
                "Table detail lost fixture columns")
        preview_route = table_path + "/page"
        preview_query = {"limit": 3, "offset": 1}
        if kind == "ddl":
            require(detail.get("preview_supported") is False, "DDL preview capability advertised incorrectly")
            rejected = self.request("GET", preview_route, workspace, expected=400, query=preview_query)
            require("metadata-only" in rejected.message, "DDL preview rejection is not explicit")
        else:
            preview = self.request("GET", preview_route, workspace, query=preview_query)
            require(len(preview["rows"]) == 3 and len(preview["columns"]) >= 7, "HTTP preview shape incorrect")
            if kind == "redis":
                require(preview["total"] is None and preview["has_more"] is True,
                        "Sampled preview falsely reported a complete total")
        return {"database": name, "table": table, "columns": len(detail["columns"]),
                "preview": "metadata-only rejection" if kind == "ddl" else "3 rows / offset 1",
                "source_id_selected": True, "db_ref_not_a_selector": True, "encoded_table_slash": "/" in table}

    def analysis(self, kind):
        entry = self.sources[kind]
        with self.scope(kind):
            for label, sql in questions(entry["table"]).items():
                result = self.dbc.query(entry["ref"], sql, limit=10)
                require(normalized(result["rows"]) == EXPECTED[label],
                        f"{kind} {label} differs from CSV/Decimal baseline")
                require(not result.get("materialize_truncated"),
                        "Five-question analysis used incomplete materialization")
                require(not any(secret in json.dumps(result, default=str) for secret in self.secrets),
                        "Governance output exposed credentials")
        return {"questions": 5, "baseline": "CSV/std-library Decimal", "answers": EXPECTED}

    def knowledge(self, kind):
        from dataswarm.knowledge.engine.knowledge import schema_candidates
        from dataswarm.knowledge.engine.knowledge import store as knowledge
        entry = self.sources[kind]
        snapshot = self.request(
            "POST",
            "/data-sources/" + quote(entry["source_id"], safe="") + "/catalog/tables:schema-snapshot",
            entry["owner"], {},
        )
        require(snapshot["table_count"] == 1 and len(snapshot["tables"][0].get("columns", [])) >= 7,
                "Snapshot lost table schema")
        optional_error = snapshot["tables"][0].get("error", "")
        if optional_error:
            require("does not support list_indexes" in optional_error, "Unexpected schema snapshot failure")
        with self.scope(kind):
            derived = schema_candidates.derive_candidates(entry["ref"], source_id=entry["source_id"])
            require(not derived["failed_tables"] and derived["created_count"] > 0, "No schema candidates were derived")
            assets = knowledge.list_assets()
            require(len(assets) == derived["created_count"] and all(a["status"] == "candidate" for a in assets),
                    "Candidates were not persisted in owner SQLite")
            require(all(a["scope"]["source_ids"] == [entry["source_id"]] for a in assets),
                    "Candidate source scope incorrect")
            repeat = schema_candidates.derive_candidates(entry["ref"], source_id=entry["source_id"])
            require(repeat["created_count"] == 0, "Repeated derivation was not idempotent")
        return {"snapshot_tables": 1, "persisted_candidates": len(assets), "idempotent": True,
                "optional_metadata_boundary": optional_error or None}


def start_redis(stack, executable, temp, rows, harness, report):
    if executable is None or not executable.is_file():
        raise Blocked("Provide --redis-server or put an existing redis-server executable on PATH")
    import redis
    password = secrets.token_urlsafe(32)
    harness.secrets.append(password)
    with socket.socket() as reserve:
        reserve.bind(("127.0.0.1", 0))
        port = reserve.getsockname()[1]
    log = stack.enter_context((temp / "redis.log").open("w", encoding="utf-8"))
    process = subprocess.Popen([str(executable.resolve()), "--bind", "127.0.0.1", "--port", str(port),
                                "--save", "", "--appendonly", "no", "--requirepass", password, "--dir", str(temp)],
                               stdout=log, stderr=subprocess.STDOUT,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))

    def stop():
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
        report["owned_peer_stopped"] = process.poll() is not None
    stack.callback(stop)
    client = redis.Redis(host="127.0.0.1", port=port, password=password, decode_responses=True,
                         socket_timeout=3, socket_connect_timeout=1)
    stack.callback(client.close)
    deadline = time.monotonic() + 15
    while True:
        require(process.poll() is None, "Owned Redis exited before startup")
        try:
            if client.ping():
                break
        except redis.ConnectionError:
            if time.monotonic() >= deadline:
                raise TimeoutError("Owned Redis startup timed out")
            time.sleep(0.1)
    for offset in range(0, len(rows), 5000):
        with client.pipeline(transaction=False) as pipeline:
            for row in rows[offset:offset + 5000]:
                pipeline.hset(f"acceptance:order:{row['order_id']}", mapping={k: v for k, v in row.items() if v != ""})
            pipeline.execute()
    require(client.dbsize() == 50000, "Owned Redis fixture did not contain 50000 hashes")
    report["redis_version"] = client.info("server")["redis_version"]
    return {"host": "127.0.0.1", "port": port, "password": password, "db": 0,
            "datasets": "hash:acceptance:order:*", "max_keys": 61000, "materialize_limit": 60000}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sources", default="ddl,parquet,csv,json,redis")
    parser.add_argument("--fixture-dir", type=Path, default=OUTPUT / "fixture")
    parser.add_argument("--redis-server", type=Path, default=shutil.which("redis-server"),
                        help="Existing Redis executable; defaults to redis-server on PATH")
    parser.add_argument("--output", type=Path, default=OUTPUT / "batch17-result.json")
    args = parser.parse_args(argv)
    selected = args.sources.split(",")
    if (not selected or len(set(selected)) != len(selected)
            or set(selected) - {"ddl", "parquet", "csv", "json", "redis"}):
        parser.error("--sources must contain unique ddl,parquet,csv,json,redis values")
    records = []
    report = {"batch": 17, "started_at_utc": datetime.now(UTC).isoformat(), "sources": selected,
              "checks": records,
              "boundaries": [("Actual /v1 operations through KnowledgeEngineClient(LocalTransport()); "
                              "no browser or network HTTP listener is exercised."),
                             ("Deterministic SQL and persisted schema candidates are verified; "
                              "no LLM-generated analysis is claimed."),
                             ("DDL is metadata-only. Redis uses an owned Windows 5.0 peer; "
                              "remote TLS/ACL/Redis 7/8 are not covered."),
                             ("Background enrichment submission is captured without starting LLM tasks; "
                              "rule-based derivation/store run synchronously within temporary SQLite."),
                             ("Semantic task startup is captured; collection is covered by the "
                              "independent synchronous pipeline tests."),
                             "Unsupported optional indexes/DDL remain explicit snapshot metadata boundaries."],
              "owned_peer_stopped": None, "temporary_directory_removed": False}

    def finish():
        report["totals"] = {name: sum(item["status"] == name for item in records)
                            for name in ("passed", "failed", "blocked")}
        report["successful"] = not report["totals"]["failed"] and not report["totals"]["blocked"]
        report["finished_at_utc"] = datetime.now(UTC).isoformat()
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print("GATE_TOTALS: " + json.dumps({**report["totals"], "boundaries": len(report["boundaries"])}))
        print(f"Report: {args.output}")
        return 1 if report["totals"]["failed"] else 2 if report["totals"]["blocked"] else 0

    if "redis" in selected and (args.redis_server is None or not args.redis_server.is_file()):
        detail = "Provide --redis-server or put an existing redis-server executable on PATH; no sources were checked."
        records.append({"gate": "Redis prerequisite", "status": "blocked", "detail": detail})
        print(f"[BLOCKED] {detail}")
        return finish()
    OUTPUT.mkdir(parents=True, exist_ok=True)
    with ExitStack() as stack:
        temp = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="batch17-", dir=OUTPUT))).resolve()
        require(temp.is_relative_to(OUTPUT.resolve()), "Temporary directory escaped acceptance output")
        fixture = args.fixture_dir.resolve()
        stack.enter_context(patch.dict(os.environ, {}, clear=False))
        for key in tuple(os.environ):
            if key.startswith("REDIS_") or key in ("JIUWENSWARM_DATASOURCE_DB", "JIUWENSWARM_ORCH_DB",
                                                   "JIUWENSWARM_WORKSPACE_ID"):
                os.environ.pop(key)
        os.environ.update(JIUWENSWARM_DATA_ROOTS=os.pathsep.join((str(temp), str(fixture))),
                          JIUWENSWARM_DEPLOY_SCHEMA_DIR=str(ROOT / "deploy" / "schema"))
        from dataswarm.knowledge.engine.access import db_connector as dbc
        from dataswarm.knowledge.engine.access.connectors import duckdb_connector
        from dataswarm.knowledge.engine.common import workspace_context as wc
        from dataswarm.knowledge.engine.common import workspace_store as ws
        from dataswarm.knowledge.engine.knowledge import schema_enrichment
        from dataswarm.knowledge.engine.semantic import service as semantic_service
        blank = temp / "datasource.yaml"
        blank.write_text("{}\n", encoding="utf-8")
        stack.enter_context(patch.object(ws, "_config_dir", lambda: temp))
        stack.enter_context(patch.object(ws, "_registry_path", lambda: temp / "workspaces.db"))
        stack.enter_context(patch.object(wc, "_config_path", lambda: blank))
        stack.enter_context(patch.object(dbc, "_DATASOURCE_CONFIG", blank))
        stack.enter_context(patch.object(duckdb_connector, "_warehouse_base_dir", lambda: temp))
        queued = []

        def capture_submit(workspace_id, *, db_ref="", source_id=""):
            queued.append({"workspace_id": workspace_id, "db_ref": db_ref, "source_id": source_id})
            return {"status": "queued"}
        stack.enter_context(patch.object(schema_enrichment, "submit", capture_submit))
        semantic_runs = []
        def capture_semantic_run(source_id, workspace_id, *, trigger_type):
            semantic_runs.append({"workspace_id": workspace_id, "source_id": source_id,
                                  "trigger_type": trigger_type})
            return {"run_id": f"captured-semantic-{len(semantic_runs)}", "status": "queued"}
        stack.enter_context(patch.object(semantic_service, "start_run_for_binding",
                                         partial(capture_semantic_run, trigger_type="binding")))
        stack.enter_context(patch.object(semantic_service, "start_run_for_query",
                                         partial(capture_semantic_run, trigger_type="query_feedback")))
        if "redis" not in selected:
            stack.enter_context(patch.object(socket.socket, "connect",
                                             side_effect=AssertionError("Unexpected network access")))
        stack.callback(dbc.close_all)
        stack.callback(duckdb_connector.close_warehouses)
        # 登记数据源有副作用，必须带幂等键；幂等记录放内存，不写任何数据目录
        from dataswarm.knowledge.service.v1 import router
        from dataswarm.knowledge.service.v1.idempotency import MemoryIdempotencyStore
        stack.callback(router.set_store, None)
        router.set_store(MemoryIdempotencyStore())
        token = wc.set_current(None)
        stack.callback(wc.reset, token)
        harness = Harness(temp, fixture, records)
        harness.scheduled_semantic_runs = semantic_runs
        rows = []

        def baseline():
            rows.extend(fixture_rows(fixture / "fact_orders.csv"))
            return "50000 rows / 3571 nulls / 299 sentinel rows; all five CSV/Decimal answers match fixed constants"
        if harness.check("G0 independent fixture baseline", baseline):
            for kind in selected:
                config = None
                if kind == "redis":
                    try:
                        config = start_redis(stack, args.redis_server, temp, rows, harness, report)
                    except Exception as exc:  # noqa: BLE001 — 启动失败记为一条 failed 门禁后继续
                        harness.check("redis setup", lambda exc=exc: (_ for _ in ()).throw(exc))
                        continue

                def lifecycle_and_browse(kind=kind, config=config):
                    lifecycle = harness.lifecycle(kind, config)
                    return {"lifecycle": lifecycle, "browse": harness.browse(kind)}
                if not harness.check(kind + " in-process API lifecycle/catalog/detail/preview", lifecycle_and_browse):
                    continue
                if kind != "ddl":
                    harness.check(kind + " five analysis questions", lambda kind=kind: harness.analysis(kind))
                harness.check(kind + " schema snapshot and persisted candidates",
                              lambda kind=kind: harness.knowledge(kind))
        report["scheduled_derivations"] = len(queued)
        report["scheduled_derivation_requests"] = queued
        report["scheduled_semantic_runs"] = semantic_runs
    report["temporary_directory_removed"] = not temp.exists()
    return finish()


if __name__ == "__main__":
    raise SystemExit(main())
