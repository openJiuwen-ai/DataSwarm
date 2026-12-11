# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Probe regressions staged with the later analysis batch."""

from types import SimpleNamespace
import pytest
from dataswarm.knowledge.engine.analysis import explore
from tests.unit_tests.dataagent.test_knowledge_binding_regressions import isolated as _isolated


@pytest.fixture
def isolated(monkeypatch, tmp_path):
    return _isolated.__wrapped__(monkeypatch, tmp_path)


def test_probe_and_join_resolve_schema_and_quoted_identifiers(isolated, monkeypatch):
    import duckdb
    from dataswarm.knowledge.engine.analysis import explore
    from dataswarm.knowledge.engine.semantic.model import ColumnMeta, TableMeta

    connection = duckdb.connect(":memory:")
    try:
        connection.execute('CREATE SCHEMA "sales.area"')
        connection.execute('CREATE TABLE "sales.area".orders(status VARCHAR)')
        connection.execute("INSERT INTO \"sales.area\".orders VALUES ('paid')")
        connection.execute("CREATE TABLE main.orders(status VARCHAR)")
        tables = [
            TableMeta(
                "source",
                "duckdb",
                schema,
                "orders",
                columns=[ColumnMeta("source", "duckdb", schema, "orders", "status", data_type="VARCHAR")],
            )
            for schema in ("main", "sales.area")
        ]
        snapshot = SimpleNamespace(source=SimpleNamespace(source_id="source"), tables=tables)
        monkeypatch.setattr(explore.semantic_link, "current_snapshots", lambda *_: ([], {"source": snapshot}))

        def query(_ref, sql, **_kwargs):
            rows = connection.execute(sql).fetchall()
            return {"ok": True, "columns": [d[0] for d in connection.description], "rows": rows}

        monkeypatch.setattr(explore.sql_service, "run_sql", query)
        with pytest.raises(ValueError, match="schema"):
            explore.probe_request({"source_id": "source", "table": "orders", "column": "status"})
        for name in ('"sales.area"."orders"', tables[1].node_id):
            assert explore.probe_request({"source_id": "source", "table": name, "column": "STATUS"})["values"] == [
                "paid"
            ]
        joined = explore.check_join_request(
            {
                "source_id": "source",
                "left": {"table": tables[1].node_id, "column": "status"},
                "right": {"table": '"sales.area"."orders"', "column": "status"},
                "sample": True,
            }
        )
        assert joined["inclusion_ratio"] == 1.0
    finally:
        connection.close()


def test_file_dataset_uses_execution_mapping_instead_of_display_database(isolated, monkeypatch):
    from dataswarm.knowledge.engine.analysis import explore
    from dataswarm.knowledge.engine.semantic.model import ColumnMeta, TableMeta

    table = TableMeta(
        "csv",
        "csv",
        "display",
        "orders",
        engine="duckdb",
        columns=[ColumnMeta("csv", "csv", "display", "orders", "status")],
    )
    snapshot = SimpleNamespace(
        source=SimpleNamespace(source_id="csv"),
        tables=[table],
        scope={"datasets": {table.node_id: {"dataset": "orders", "sql_schema": None}}},
    )
    monkeypatch.setattr(explore.semantic_link, "current_snapshots", lambda *_: ([], {"csv": snapshot}))
    statements = []

    def query(_ref, sql, **_kwargs):
        statements.append(sql)
        return {"ok": True, "columns": ["value", "cnt"], "rows": [["paid", 1]]}

    monkeypatch.setattr(explore.sql_service, "run_sql", query)
    assert explore.probe_request({"source_id": "csv", "table": "orders", "column": "status"})["values"] == ["paid"]
    assert 'FROM "orders"' in statements[0] and '"display"' not in statements[0]


@pytest.mark.parametrize("dataset", [{}, {"dataset": ""}, [], {"dataset": 1}, {"dataset": "t", "sql_schema": []}])
def test_probe_invalid_dataset_mapping_is_value_error(dataset):
    snapshot = SimpleNamespace(scope={"datasets": {"node": dataset}})
    with pytest.raises(ValueError, match="采集元数据"):
        explore._table_sql(snapshot, SimpleNamespace(node_id="node", name="t"), "mysql")


@pytest.mark.parametrize("shadow_default_schema", [False, True])
def test_probe_reaches_nondefault_schema(isolated, monkeypatch, shadow_default_schema):
    import duckdb
    from dataswarm.knowledge.engine.analysis import explore
    from dataswarm.knowledge.engine.semantic.model import ColumnMeta, TableMeta

    connection = duckdb.connect(":memory:")
    try:
        connection.execute("CREATE SCHEMA sales")
        connection.execute("CREATE TABLE sales.orders(status VARCHAR)")
        connection.execute("INSERT INTO sales.orders VALUES ('paid')")
        if shadow_default_schema:
            connection.execute("CREATE TABLE main.orders(status VARCHAR)")
            connection.execute("INSERT INTO main.orders VALUES ('wrong-schema-value')")
        column = ColumnMeta("source", "duckdb", "sales", "orders", "status")
        table = TableMeta("source", "duckdb", "sales", "orders", columns=[column])
        snapshot = SimpleNamespace(source=SimpleNamespace(source_id="source"), tables=[table])
        monkeypatch.setattr(
            explore.semantic_link,
            "current_snapshots",
            lambda *_: ([], {"source": snapshot}),
        )

        def real_query(_ref, sql, **_kwargs):
            try:
                rows = connection.execute(sql).fetchall()
                return {
                    "ok": True,
                    "columns": [d[0] for d in connection.description],
                    "rows": rows,
                }
            except Exception as exc:
                return {"ok": False, "error": str(exc)}

        monkeypatch.setattr(explore.sql_service, "run_sql", real_query)
        result = explore.probe_request({"source_id": "source", "table": "orders", "column": "status"})
        assert result["values"] == ["paid"]
    finally:
        connection.close()
