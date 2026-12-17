# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Every released source must carry versioned observations into model materials."""

from __future__ import annotations

import json
import sqlite3
from decimal import Decimal

import pytest

from dataswarm.knowledge.engine.analysis import field_context, fetch_service, service
from dataswarm.knowledge.engine.datasource.registry import get_source_type, list_source_types
from dataswarm.knowledge.engine.semantic import repository
from dataswarm.knowledge.engine.semantic.adapters import metadata_adapter_for
from dataswarm.knowledge.engine.semantic.adapters.base import CollectionOptions
from dataswarm.knowledge.engine.semantic.adapters.mysql import MySQLMetadataAdapter
from tests.unit_tests.dataagent.test_semantic_connector_adapter import FakeConnector, fake_adapter, source
from tests.unit_tests.dataagent.test_analysis_task_execution import runtime, _start, _plan  # noqa: F401


RELEASED = [row["type_id"] for row in list_source_types() if get_source_type(row["type_id"]).released]


@pytest.mark.parametrize("source_type", [tid for tid in RELEASED if tid != "mysql"])
def test_every_connector_profile_survives_storage_context_contract_and_model_projection(
    source_type,
    monkeypatch,
    semantic_db,
):
    row = source(source_type, database="default")
    fake = FakeConnector([{"name": "orders"}])
    adapter = fake_adapter(monkeypatch, row, fake)
    assert type(metadata_adapter_for(row)) is type(adapter)
    snapshot = adapter.collect(row, "run", "snapshot", CollectionOptions((), profile_sample_rows=2))
    repository.save_profiles(snapshot)
    table = snapshot.tables[0]
    payload = {
        "route": "full_context",
        "packs": {
            "schema_tables": [
                {
                    "source_id": row["source_id"],
                    "snapshot_id": snapshot.snapshot_id,
                    "table_id": table.node_id,
                    "table": table.name,
                    "columns": [{"name": col.name, "node_id": col.node_id} for col in table.columns],
                }
            ]
        },
    }
    monkeypatch.setattr(service, "_build_context", lambda *a, **kw: payload)
    context = service.build_context("检查订单数据", source_ids=[row["source_id"]])
    projected = fetch_service.model_materials(context)
    columns = {col["name"]: col["field_context"] for col in projected["packs"]["schema_tables"][0]["columns"]}
    if source_type == "ddl":
        assert all(col["status"] == "missing" for col in columns.values())
        assert not fake.queries and not fake.scans
    else:
        profile = columns["status"]
        assert profile["status"] == "observed"
        assert profile["profile"]["sample_rows"] == 2
        assert profile["profile"]["collection_status"] == "collected"
        assert profile["profile"]["distinct_count"] == 1
        assert columns["order_id"]["status"] == "missing"
        assert not columns["order_id"]["profile"]["numeric_profile"]
        assert not columns["order_id"]["observed_values"]
        assert columns["status"]["observed_values"] == [{"value": "open", "count": 2}]
        if get_source_type(source_type).engine in {"sampled", "staged"}:
            assert not profile["profile"]["complete"]
        assert columns["phone"]["status"] == "missing"
    assert not columns["phone"]["observed_values"]
    assert "must-not-persist" not in json.dumps(projected)
    assert not repository.read_field_profiles("another-source", "snapshot", [table.columns[0].node_id])
    assert not repository.read_field_profiles(row["source_id"], "another-snapshot", [table.columns[0].node_id])
    adapter.close()


@pytest.mark.parametrize("sample_rows", [2, 5])
def test_mysql_profile_statistics_share_one_population_and_persist_scope(tmp_path, semantic_db, sample_rows):
    # Execute the MySQL adapter's portable aggregates against real rows, including NULLs.
    # sample_rows=5 covers the whole table (scope=full); 2 truncates to a sample (bounded_rows).
    path = tmp_path / "profile.sqlite"
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE orders (amount DECIMAL, status VARCHAR, user_id INTEGER, phone VARCHAR)")
        conn.executemany(
            "INSERT INTO orders VALUES (?,?,?,?)",
            [(10, "open", 1, "private"), (None, None, 2, "private"), (30, "done", 3, "private")],
        )
    adapter = MySQLMetadataAdapter()
    snapshot = adapter.collect(
        {"source_id": "mysql-profile", "source_type": "sqlite", "db_ref": f"sqlite://{path}"},
        "run",
        "snapshot",
        CollectionOptions((), profile_sample_rows=sample_rows),
    )
    assert not snapshot.errors
    table = snapshot.tables[0]
    assert snapshot.scope["datasets"][table.node_id]["dataset"] == table.name
    assert snapshot.scope["datasets"][table.node_id]["sql_schema"] == table.database
    repository.save_profiles(snapshot)
    profiles = repository.read_field_profiles("mysql-profile", "snapshot", [col.node_id for col in table.columns])
    full = sample_rows >= 5
    amount, status, user_id = (profiles[table.columns[index].node_id] for index in range(3))
    assert amount["sample_rows"] == (3 if full else 2)
    assert bool(amount["complete"]) == full
    assert amount["population_scope"] == ("full" if full else "bounded_rows")
    assert amount["collection_status"] == "collected"
    assert amount["distinct_count"] == (2 if full else 1)
    assert amount["null_ratio"] == pytest.approx(1 / (3 if full else 2), abs=1e-6)
    assert Decimal(amount["numeric_profile"]["mean"]) == (20 if full else 10)
    assert amount["numeric_profile"]["non_null_rows"] == (2 if full else 1)
    assert len(amount["observed_values"]) == (2 if full else 1)
    # 码值列保留受控值字典；ID 即使样本不足也跳过通用画像。
    assert status["observed_values"]
    assert user_id["distinct_count"] is None
    assert user_id["collection_status"] == "skipped"
    assert not user_id["observed_values"] and not user_id["numeric_profile"]
    assert not profiles[table.columns[3].node_id]["observed_values"]


def test_mysql_near_unique_columns_skip_value_dictionary(tmp_path, semantic_db):
    """样本量足够时，近唯一列（distinct 占比 ≥90%）跳过 top_k，码值列保留。"""
    path = tmp_path / "profile.sqlite"
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE orders (reference VARCHAR, status VARCHAR)")
        conn.executemany(
            "INSERT INTO orders VALUES (?,?)", [(index, "open" if index % 2 else "done") for index in range(1, 13)]
        )
    adapter = MySQLMetadataAdapter()
    snapshot = adapter.collect(
        {"source_id": "mysql-unique", "source_type": "sqlite", "db_ref": f"sqlite://{path}"},
        "run",
        "snapshot",
        CollectionOptions((), profile_sample_rows=100),
    )
    assert not snapshot.errors
    table = snapshot.tables[0]
    repository.save_profiles(snapshot)
    profiles = repository.read_field_profiles("mysql-unique", "snapshot", [col.node_id for col in table.columns])
    reference, status = profiles[table.columns[0].node_id], profiles[table.columns[1].node_id]
    assert reference["sample_rows"] == 12
    assert reference["distinct_count"] == 12
    assert not reference["observed_values"]
    assert status["distinct_count"] == 2
    assert status["observed_values"]


@pytest.mark.parametrize("collection_status", ["skipped", "failed"])
def test_uncollected_profile_is_missing(monkeypatch, collection_status):
    monkeypatch.setattr(
        repository,
        "read_field_profiles",
        lambda *args: {"col": {"collection_status": collection_status, "null_ratio": None}},
    )
    result = field_context.attach(
        {
            "packs": {
                "schema_tables": [
                    {"table": "orders", "source_id": "src", "snapshot_id": "snapshot", "columns": [{"node_id": "col"}]}
                ]
            }
        }
    )
    assert result["packs"]["schema_tables"][0]["columns"][0]["field_context"]["status"] == "missing"


def test_worker_model_request_contains_field_profiles(runtime, monkeypatch):  # noqa: F811
    """Inspect the actual provider request after prepare, merge and projection."""
    from types import SimpleNamespace
    from dataswarm.knowledge.engine.analysis import task_store
    from tests.unit_tests.dataagent import scripted_worker as worker
    from dataswarm.knowledge.engine.analysis.contracts import FetchAction

    aid = _start()
    body = _plan(aid)
    with task_store.mutate(aid) as state:
        state["context"]["route"] = "full_context"
        state["context"]["packs"]["schema_tables"][0]["columns"] = [
            {
                "name": "amount",
                "field_context": {
                    "status": "observed",
                    "snapshot_id": "s1",
                    "profile": {
                        "sample_rows": 2,
                        "population_scope": "bounded_rows",
                        "complete": False,
                        "numeric_profile": {"min": "10", "max": "30", "mean": "20"},
                    },
                },
            }
        ]
    requests = []

    class Provider:
        output_budget = 1024
        timeout_s = 60
        last_completion = SimpleNamespace(input_tokens=10, output_tokens=10)

        def generate_typed_messages(self, messages, *_args, on_messages, **_kwargs):
            prompt = json.dumps(messages, ensure_ascii=False)
            self.before_request(prompt)
            materials = json.loads(messages[1]["content"].split("任务与材料：\n", 1)[1])
            fields = materials["materials"]["packs"]["schema_tables"][0]["columns"][0]["field_context"]
            assert fields["profile"]["numeric_profile"]["mean"] == "20"
            assert fields["profile"]["population_scope"] == "bounded_rows"
            assert not fields["profile"]["complete"]
            requests.append(prompt)
            value = FetchAction(action="cannot_execute", reason="仅检查模型画像输入")
            on_messages(messages + [{"role": "assistant", "content": value.model_dump_json()}])
            return value

    monkeypatch.setattr(worker, "build_default_provider", Provider)
    worker.run(body)
    assert len(requests) == 1


def test_large_excel_materials_keep_statistics_and_sampling_scope():
    """Large catalogs must retain usable profiles without mutating the stored context."""
    field = {
        "status": "observed",
        "snapshot_id": "excel-snapshot",
        "profile": {
            "sample_rows": 10000,
            "complete": False,
            "population_scope": "bounded_rows",
            "numeric_profile": {"min": "1", "max": "9", "mean": "5"},
        },
        "observed_values": [{"value": "x" * 21000, "count": 1}],
    }
    context = {
        "route": "full_context",
        "packs": {"schema_tables": [{"table": "sheet", "columns": [{"name": "amount", "field_context": field}]}]},
    }
    projected = fetch_service.model_materials(context)
    actual = projected["packs"]["schema_tables"][0]["columns"][0]["field_context"]
    assert actual["profile"] == field["profile"]
    assert actual["status"] == "observed" and actual["snapshot_id"] == "excel-snapshot"
    assert actual["observed_values_omitted"] and "observed_values" not in actual
    assert field["observed_values"][0]["value"] == "x" * 21000
