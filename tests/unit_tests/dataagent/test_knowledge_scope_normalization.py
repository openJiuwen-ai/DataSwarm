# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Normalization reuses parsing and snapshots without caching physical matches."""

from collections import Counter
from types import SimpleNamespace

import pytest
import sqlglot

from dataswarm.knowledge.engine.knowledge import publication, selection
from dataswarm.knowledge.engine.metrics import semantic_link
from dataswarm.knowledge.engine.semantic.model import ColumnMeta, TableMeta


@pytest.fixture(autouse=True)
def clear_parse_caches(monkeypatch):
    monkeypatch.setattr(selection, "visible_assets", lambda **_: selection.store.list_assets(status="published"))
    publication._column_identifier_parts.cache_clear()
    publication._table_identifier_parts.cache_clear()
    yield
    publication._column_identifier_parts.cache_clear()
    publication._table_identifier_parts.cache_clear()


def _table(source="src", kind="mysql", database="main", name="orders"):
    return TableMeta(
        source,
        kind,
        database,
        name,
        columns=[ColumnMeta(source, kind, database, name, f"column_{i}") for i in range(120)],
    )


def _asset(aid="rule", **scope):
    return {
        "asset_id": aid,
        "asset_type": "rule",
        "title": aid,
        "content": "rule",
        "revision": 1,
        "source": {},
        "scope": {"column_ids": ["orders.column_0"], **scope},
    }


def test_many_assets_share_one_snapshot_read_and_one_parse(monkeypatch):
    table = _table()
    calls = Counter()
    parse = sqlglot.parse_one

    def counted_parse(value, **kwargs):
        calls[(value, kwargs["read"])] += 1
        return parse(value, **kwargs)

    def snapshots(_warnings):
        calls["snapshots"] += 1
        return [], {"src": SimpleNamespace(tables=[table])}

    monkeypatch.setattr(sqlglot, "parse_one", counted_parse)
    monkeypatch.setattr(semantic_link, "current_snapshots", snapshots)
    monkeypatch.setattr(selection.store, "list_assets", lambda **_: [_asset(f"r{i}") for i in range(25)])
    result = selection.resolve_for_plan(
        {
            "components": [
                {
                    "component_id": "c1",
                    "material_refs": [table.columns[0].node_id],
                }
            ]
        }
    )
    assert len(result["rules"]) == 25
    assert calls["snapshots"] == 1
    assert calls[("orders.column_0", "mysql")] == 1


def test_dialects_are_cached_separately_and_ambiguity_stays_unresolved(monkeypatch):
    mysql, duckdb = _table(kind="mysql"), _table(source="other", kind="duckdb")
    calls = Counter()
    parse = sqlglot.parse_one

    def counted_parse(value, **kwargs):
        if value == "orders.column_0":
            calls[kwargs["read"]] += 1
        return parse(value, **kwargs)

    monkeypatch.setattr(sqlglot, "parse_one", counted_parse)
    snapshots = {"src": SimpleNamespace(tables=[mysql]), "other": SimpleNamespace(tables=[duckdb])}
    asset = _asset()
    assert publication.normalize_scope_refs(asset, snapshots=snapshots) == asset
    pinned = publication.normalize_scope_refs(_asset(source_ids=["other"]), snapshots=snapshots)
    assert pinned["scope"]["column_ids"] == [duckdb.columns[0].node_id]
    assert calls == {"mysql": 1, "duckdb": 1}


def test_cached_parse_does_not_cache_matches_from_old_snapshots():
    first, replacement = _table(database="old"), _table(database="new")
    asset = _asset()
    for table in (first, replacement):
        normalized = publication.normalize_scope_refs(asset, snapshots={"src": SimpleNamespace(tables=[table])})
        assert normalized["scope"]["column_ids"] == [table.columns[0].node_id]


def test_unavailable_snapshots_are_only_attempted_once(monkeypatch):
    calls = []

    def fail(_warnings):
        calls.append(True)
        raise RuntimeError("snapshot unavailable")

    monkeypatch.setattr(semantic_link, "current_snapshots", fail)
    monkeypatch.setattr(selection.store, "list_assets", lambda **_: [_asset(f"r{i}") for i in range(25)])
    result = selection.resolve_for_plan({"components": [{"component_id": "c1", "material_refs": ["orders.column_0"]}]})
    assert len(calls) == 1
    assert len(result["rules"]) == 25
    assert all(row["scope"]["column_ids"] == ["orders.column_0"] for row in result["rules"])


def test_nonphysical_assets_do_not_fetch_snapshots(monkeypatch):
    monkeypatch.setattr(semantic_link, "current_snapshots", lambda *_: pytest.fail("unnecessary snapshot read"))
    monkeypatch.setattr(selection.store, "list_assets", lambda **_: [_asset(column_ids=[], metric_keys=["revenue"])])
    assert selection.resolve_for_plan({"components": [{"selected_metrics": ["revenue"]}]})["rules"]
    assert publication.normalize_scope_refs(_asset(), snapshots={})["scope"]["column_ids"] == ["orders.column_0"]


def test_invalid_refs_are_parsed_once_and_left_untouched(monkeypatch):
    parse = sqlglot.parse_one
    calls = []

    def counted_parse(value, **kwargs):
        calls.append(value)
        return parse(value, **kwargs)

    monkeypatch.setattr(sqlglot, "parse_one", counted_parse)
    asset = _asset(column_ids=["(", "("])
    assert publication.normalize_scope_refs(asset, snapshots={"src": SimpleNamespace(tables=[_table()])}) == asset
    assert calls == ["("]


@pytest.mark.parametrize("kind", ["ddl", "mysql"])
def test_structure_only_scope_pins_table_and_column_without_query_dialect(kind):
    table = _table(kind=kind, name="order.details")
    asset = _asset(column_ids=['"order.details"."column_0"'], table_ids=['"order.details"'], source_ids=["src"])
    if kind == "mysql":
        asset["scope"]["column_ids"] = ["`order.details`.`column_0`"]
        asset["scope"]["table_ids"] = ["`order.details`"]
    normalized = publication.normalize_scope_refs(asset, snapshots={"src": SimpleNamespace(tables=[table])})
    assert normalized["scope"]["column_ids"] == [table.columns[0].node_id]
    assert normalized["scope"]["table_ids"] == [table.node_id]


@pytest.mark.parametrize("quote_open,quote_close", [('"', '"'), ("`", "`"), ("[", "]")])
def test_ddl_scope_accepts_declared_identifier_quotes(quote_open, quote_close):
    table = _table(kind="ddl", name="order.details")
    table_ref = quote_open + table.name + quote_close
    column_ref = table_ref + "." + quote_open + "column_0" + quote_close
    asset = _asset(column_ids=[column_ref], table_ids=[table_ref], source_ids=["src"])
    normalized = publication.normalize_scope_refs(asset, snapshots={"src": SimpleNamespace(tables=[table])})
    assert normalized["scope"]["column_ids"] == [table.columns[0].node_id]
    assert normalized["scope"]["table_ids"] == [table.node_id]
