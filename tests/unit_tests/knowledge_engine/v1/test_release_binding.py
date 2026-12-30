from __future__ import annotations

from dataswarm.knowledge.engine.release import binding, protocol
from dataswarm.knowledge.engine.semantic.model import ColumnMeta, DataSourceMeta, MetadataSnapshot, TableMeta


def _snapshot() -> MetadataSnapshot:
    return MetadataSnapshot(
        snapshot_id="snapshot:sales:1",
        run_id="run-1", scope={"binding_generation": 3},
        source=DataSourceMeta("sales", "sqlite", "sqlite://sales"),
        tables=[TableMeta(
            source_id="sales", source_type="sqlite", database="sales_db", name="orders",
            columns=[ColumnMeta("sales", "sqlite", "sales_db", "orders", "amount", data_type="INTEGER")],
        )],
    )


def _document() -> dict:
    return protocol.new_document(physical_contract={"sources": [{
        "source": "sales",
        "refs": [{"source": "sales", "database": "sales_db", "table": "orders",
                  "column": "amount", "logical_type": "number"}],
    }]})


def _sources() -> list[dict]:
    return [{"source_id": "sales", "enabled": True, "binding_generation": 3}]


def test_binding_resolves_same_named_source_table_and_column() -> None:
    result = binding.resolve(_document(), "ws-a", sources=_sources(), snapshot_loader=lambda _sid: _snapshot())
    assert result["status"] == binding.READY
    assert result["refs"][0]["resolved_column_id"] == "col:sqlite:sales:sales_db.orders.amount"
    assert result["refs"][0]["resolved_snapshot_id"] == "snapshot:sales:1"


def test_binding_missing_source_is_unbound() -> None:
    result = binding.resolve(_document(), "ws-a", sources=[], snapshot_loader=lambda _sid: _snapshot())
    assert result["status"] == binding.UNBOUND
    assert result["reason_code"] == "SOURCE_NOT_FOUND"


def test_binding_missing_snapshot_is_unbound() -> None:
    result = binding.resolve(_document(), "ws-a", sources=_sources(), snapshot_loader=lambda _sid: None)
    assert result["status"] == binding.UNBOUND
    assert result["reason_code"] == "SNAPSHOT_NOT_AVAILABLE"


def test_binding_missing_column_is_unbound() -> None:
    snapshot = _snapshot()
    snapshot.tables[0].columns.clear()
    result = binding.resolve(_document(), "ws-a", sources=_sources(), snapshot_loader=lambda _sid: snapshot)
    assert result["status"] == binding.UNBOUND
    assert result["reason_code"] == "COLUMN_NOT_FOUND"


def test_binding_event_matches_only_referenced_column() -> None:
    from types import SimpleNamespace

    ref = {"source_name": "sales", "database_name": "sales_db", "table_name": "orders",
           "column_name": "amount", "logical_type": "number"}
    removed = SimpleNamespace(object_kind="col", object_id="col:sqlite:sales:sales_db.orders.amount",
                              change_type="removed")
    unrelated = SimpleNamespace(object_kind="col", object_id="col:sqlite:sales:sales_db.orders.region",
                                change_type="removed")
    assert binding._event_matches_ref(ref, "sales", removed)
    assert not binding._event_matches_ref(ref, "sales", unrelated)


def test_binding_event_type_change_keeps_compatible_type() -> None:
    from types import SimpleNamespace

    ref = {"source_name": "sales", "database_name": "sales_db", "table_name": "orders",
           "column_name": "amount", "logical_type": "number"}
    event = SimpleNamespace(object_kind="col", object_id="col:sqlite:sales:sales_db.orders.amount",
                            change_type="type_changed", details={"new_data_type": "BIGINT"})
    assert not binding._event_matches_ref(ref, "sales", event)


def test_binding_physical_event_changes_binding_not_release() -> None:
    import sqlite3
    from types import SimpleNamespace

    from dataswarm.knowledge.engine.release import binding_store

    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript("""
    CREATE TABLE dw_workspace_release_bindings (
      workspace_id TEXT NOT NULL, release_id TEXT NOT NULL, status TEXT NOT NULL,
      reason_code TEXT NOT NULL DEFAULT '', reason_detail TEXT NOT NULL DEFAULT '',
      checked_at TEXT, bound_at TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
      PRIMARY KEY(workspace_id, release_id));
    CREATE TABLE dw_workspace_release_binding_refs (
      workspace_id TEXT NOT NULL, release_id TEXT NOT NULL, ref_id TEXT NOT NULL,
      source_name TEXT NOT NULL, database_name TEXT NOT NULL DEFAULT '', table_name TEXT NOT NULL DEFAULT '',
      column_name TEXT NOT NULL DEFAULT '', logical_type TEXT NOT NULL DEFAULT '',
      resolved_source_id TEXT NOT NULL DEFAULT '', resolved_table_id TEXT NOT NULL DEFAULT '',
      resolved_column_id TEXT NOT NULL DEFAULT '', resolved_snapshot_id TEXT NOT NULL DEFAULT '',
      resolved_generation INTEGER, created_at TEXT NOT NULL,
      PRIMARY KEY(workspace_id, release_id, ref_id));
    """)
    binding_store.upsert(conn, workspace_id="ws-a", release_id="rel-a", status="ready", bound_at="t0")
    result = binding.resolve(_document(), "ws-a", sources=_sources(), snapshot_loader=lambda _sid: _snapshot())
    binding_store.replace_refs(conn, "ws-a", "rel-a", result["refs"])
    event = SimpleNamespace(object_kind="col", object_id="col:sqlite:sales:sales_db.orders.amount",
                            change_type="removed", event_key="event-a")
    affected = binding.invalidate_for_events(conn, "ws-a", "sales", [event])
    assert affected == ["rel-a"]
    row = conn.execute("SELECT status,reason_code FROM dw_workspace_release_bindings").fetchone()
    assert row[0] == "unbound" and row[1] == "PHYSICAL_REFERENCE_UNAVAILABLE"


def test_binding_is_exact_and_column_removal_does_not_break_a_table_only_dependency():
    from types import SimpleNamespace

    snap = _snapshot()
    snap.tables[0].name = 'ORDERS'
    assert binding.resolve(_document(), 'ws-a', sources=_sources(), snapshot_loader=lambda _: snap)[
        'reason_code'] == 'TABLE_NOT_FOUND'
    assert not binding._type_compatible('number', 'POINT')
    event = SimpleNamespace(object_kind='col', object_id='col:sqlite:sales:sales_db.orders.amount',
                            change_type='removed')
    ref = {'source_name': 'sales', 'database_name': 'sales_db', 'table_name': 'orders'}
    assert not binding._event_matches_ref(ref, 'sales', event)


def test_binding_rejects_published_snapshot_from_previous_source_address():
    sources = _sources()
    sources[0]["binding_generation"] += 1
    result = binding.resolve(_document(), "ws-a", sources=sources, snapshot_loader=lambda _: _snapshot())
    assert (result["status"], result["reason_code"]) == ("unbound", "SOURCE_GENERATION_CHANGED")
