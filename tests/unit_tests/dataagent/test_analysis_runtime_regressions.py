# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Analysis dialect, quoted probe and rule scope regression tests."""

from types import SimpleNamespace
import duckdb
import pytest
from dataswarm.knowledge.engine.analysis import checks, explore
from dataswarm.knowledge.engine.knowledge import publication
from dataswarm.knowledge.engine.semantic.model import ColumnMeta, TableMeta
from dataswarm.knowledge.engine.common import workspace_context


@pytest.mark.parametrize("value", ["A_100", "A%200", "a!b", "O'Reilly", r"a\b"])
def test_probe_literal_special_values(monkeypatch, value):
    column = ColumnMeta("src", "duckdb", "main", "products", "code")
    table = TableMeta("src", "duckdb", "main", "products", columns=[column])
    snapshot = SimpleNamespace(source=SimpleNamespace(source_id="src"), tables=[table])
    monkeypatch.setattr(explore.semantic_link, "current_snapshots", lambda *_: ([], {"src": snapshot}))
    monkeypatch.setattr(workspace_context, "current_workspace", lambda: SimpleNamespace(workspace_id="ws"))
    with duckdb.connect() as conn:
        conn.execute("CREATE TABLE products(code VARCHAR)")
        conn.executemany("INSERT INTO products VALUES (?)", [(value,), ("AX100",), ("A9200",)])

        def query(_ref, sql, **kwargs):
            return {"ok": True, "columns": ["value", "cnt"], "rows": conn.execute(sql).fetchall()}

        monkeypatch.setattr(explore.sql_service, "run_sql", query)
        assert explore.probe_request({"source_id": "src", "table": "products", "column": "code", "like": value})[
            "values"
        ] == [value]


def test_duckdb_quoted_ghost_column_is_rejected(monkeypatch):
    from dataswarm.knowledge.engine.datasource import store as sources

    monkeypatch.setattr(sources, "list_sources_readonly", lambda **kwargs: [
        {"source_id": "src", "workspace_id": "ws", "source_type": "csv", "enabled": True,
         "db_ref": "duckdb://x", "config": {"location": "x"}}])
    monkeypatch.setattr(
        workspace_context, "current_workspace", lambda: SimpleNamespace(workspace_id="ws", business_db_ref="duckdb://x")
    )
    monkeypatch.setattr(checks, "_snapshot_scope_tables", lambda: {"orders": ["amount"]})
    result = checks.check_request({"sql": 'SELECT "ghost" FROM "orders"', "source_id": "src"})
    assert result["checks"][0]["status"] == "fail"
    assert checks.check_request({"sql": 'SELECT "amount" FROM "orders"', "source_id": "src"})["checks"][0]["status"] == "pass"


def test_qualified_and_quoted_rule_refs_normalize_with_source_scope(monkeypatch):
    def table(sid, database):
        return TableMeta(
            sid, "duckdb", database, "orders", columns=[ColumnMeta(sid, "duckdb", database, "orders", "status")]
        )

    first, duplicate, other = table("one", "sales.area"), table("two", "sales.area"), table("one", "archive")
    monkeypatch.setattr(
        checks.semantic_link,
        "current_snapshots",
        lambda *_: ([], {"one": SimpleNamespace(tables=[first, other]), "two": SimpleNamespace(tables=[duplicate])}),
    )
    asset = {
        "asset_type": "rule",
        "scope": {
            "source_ids": ["one"],
            "table_ids": ['"sales.area".orders'],
            "column_ids": ['"sales.area".orders.status'],
        },
    }
    normalized = publication.normalize_scope_refs(asset)
    assert normalized["scope"]["table_ids"] == [first.node_id]
    assert normalized["scope"]["column_ids"] == [first.columns[0].node_id]
    from dataswarm.knowledge.engine.knowledge import selection, store

    asset.update(asset_id="rule1", title="Paid only", content="status=paid", revision=2, source={})
    monkeypatch.setattr(selection, "visible_assets", lambda **_: [asset])
    monkeypatch.setattr(store, "list_assets", lambda **_: [])
    selected = selection.resolve_for_plan(
        {"source_id": "one", "components": [{"component_id": "c1", "material_refs": [first.columns[0].node_id]}]}
    )
    assert [row["asset_id"] for row in selected["rules"]] == ["rule1"]


@pytest.mark.parametrize("values,expected", [([1, "1"], "pass"), ([0, None], "pass"), ([1, 1], "fail")])
def test_group_key_preserves_distinct_scalar_types(values, expected):
    from dataswarm.knowledge.engine.analysis import result_check

    checked = result_check._check_group_key_uniqueness(
        "SELECT k, COUNT(*) FROM t GROUP BY k", [{"k": value} for value in values]
    )
    assert checked.status == expected


@pytest.mark.parametrize("sql", [
    "SELECT k, v FROM (SELECT k, SUM(v) v FROM t GROUP BY k) a UNION ALL SELECT k,v FROM t",
    "SELECT k, COUNT(*) FROM t GROUP BY ROLLUP(k)",
    "SELECT k, v FROM t WHERE k IN (SELECT k FROM t GROUP BY k)",
    "SELECT k, COUNT(*) FROM t GROUP BY k,v",
])
def test_nested_or_extended_grouping_does_not_impose_false_output_uniqueness(sql):
    from dataswarm.knowledge.engine.analysis import result_check

    result = result_check._check_group_key_uniqueness(sql, [{"k": "same"}, {"k": "same"}])
    assert result.status == "unknown"


def test_time_bounds_require_actual_matching_field_and_values():
    import sqlglot

    plan = {"dimension": "orders.created_at", "start": "2026-01-01", "end_exclusive": "2026-02-01"}
    for where in ["amount >= 0 AND amount < 100", "created_at >= '2025-01-01' AND created_at < '2025-02-01'",
                  "created_at >= '2026-01-01' OR created_at < '2026-02-01'", "amount BETWEEN 1 AND 10"]:
        assert checks._check_time_boundary(sqlglot.parse_one("SELECT * FROM orders WHERE " + where), plan).status == "unknown"
    sql = "SELECT * FROM orders WHERE created_at >= '2026-01-01' AND created_at < '2026-02-01' AND amount BETWEEN 1 AND 10"
    assert checks._check_time_boundary(sqlglot.parse_one(sql), plan).status == "pass"
