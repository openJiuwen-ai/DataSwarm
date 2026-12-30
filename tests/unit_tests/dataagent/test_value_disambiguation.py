# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""A literal that exists in two columns must reach the agent as an ambiguity.

Found by the per-source end-to-end run (2026-11-10): "Washington 的销售额" was
answered with the State filter every time, although Washington is also a City.
The value dictionary held both entries, but neither route reported them:

- dw-analysis on a small catalog takes the full-read route, which skipped the
  value lookup and returned no ambiguities;
- nl2sql table recall never consulted the value dictionary.
"""
from __future__ import annotations

import importlib.util
import sys
import types
from pathlib import Path
from types import SimpleNamespace

import pytest

from dataswarm.knowledge.engine.analysis import full_context, recall, service as analysis_service
from dataswarm.knowledge.engine.analysis.model import ContextPacks, SchemaTablePack
from dataswarm.knowledge.engine.semantic import service as semantic_service

SOURCE = "src"
CITY = "col:hdfs:src:default.sales_orders.City"
STATE = "col:hdfs:src:default.sales_orders.State"
SALES = "col:hdfs:src:default.sales_orders.Sales"
TABLE_ID = "tbl:hdfs:src:default.sales_orders"


def _dictionary(rows_by_token):
    def recall_value_dict(source_id, token, limit=5):
        assert source_id == SOURCE
        return [dict(row, snapshot_id="snap-1", table_id=TABLE_ID)
                for row in rows_by_token.get(token.lower(), [])][:limit]
    return recall_value_dict


WASHINGTON = {
    "washington": [
        {"value_id": "v-city", "column_id": CITY, "value_text": "Washington", "match_type": "exact"},
        {"value_id": "v-state", "column_id": STATE, "value_text": "Washington", "match_type": "exact"},
    ],
}


def _full_packs():
    packs = ContextPacks()
    packs.schema_tables = [SchemaTablePack(
        table_id=TABLE_ID, table="sales_orders", source_id=SOURCE, snapshot_id="snap-1",
        columns=[{"name": name, "type": "VARCHAR", "comment": "", "node_id": node, "matched": False,
                  "value_candidates": []} for name, node in (("City", CITY), ("State", STATE), ("Sales", SALES))],
    )]
    packs.semantic_versions = {"release_id": None, "snapshots": [{"source_id": SOURCE, "snapshot_id": "snap-1"}]}
    return packs


@pytest.fixture
def full_read(monkeypatch):
    def install(rows_by_token):
        monkeypatch.setattr(full_context, "catalog",
                            lambda *_a: (_full_packs(), {"strategy": "full_context"}))
        monkeypatch.setattr(recall.semantic_repository, "recall_value_dict", _dictionary(rows_by_token))

        def run(question):
            warnings: list[str] = []
            response, _trace = analysis_service._full_context_gate(
                question, "initial", "ws", {SOURCE: SimpleNamespace(snapshot_id="snap-1")}, None, warnings)
            return response
        return run
    return install


def test_full_read_reports_a_value_found_under_two_columns(full_read):
    response = full_read(WASHINGTON)("Washington 的销售额是多少？")
    assert response["route"] == "full_context"
    (ambiguity,) = response["ambiguities"]
    assert ambiguity["kind"] == "value_polysemy"
    assert ambiguity["value"] == "Washington"
    assert ambiguity["columns"] == [CITY, STATE]
    columns = {c["name"]: c["value_candidates"] for c in response["packs"]["schema_tables"][0]["columns"]}
    assert columns == {"City": ["Washington"], "State": ["Washington"], "Sales": []}
    assert response["recall"]["values"]["channel_status"] == "ok"


def test_full_read_without_literals_keeps_no_ambiguity(full_read):
    response = full_read(WASHINGTON)("总销售额是多少？")
    assert response["ambiguities"] == []
    assert response["recall"]["values"]["channel_status"] == "no_hit"


def test_full_read_single_column_value_is_a_candidate_not_an_ambiguity(full_read):
    response = full_read({"texas": [WASHINGTON["washington"][1] | {"value_id": "v-tx", "value_text": "Texas"}]})(
        "Texas 的销售额")
    assert response["ambiguities"] == []
    columns = {c["name"]: c["value_candidates"] for c in response["packs"]["schema_tables"][0]["columns"]}
    assert columns["State"] == ["Texas"]


def test_full_read_never_calls_the_embedding_channel(full_read, monkeypatch):
    monkeypatch.setattr(recall, "_value_vector_hits", lambda *_a: pytest.fail("full read must not embed"))
    full_read(WASHINGTON)("Washington 的销售额是多少？")


@pytest.fixture
def bound_source(monkeypatch):
    from dataswarm.knowledge.engine.common import workspace_context

    monkeypatch.setattr(workspace_context, "current_workspace",
                        lambda *a, **k: SimpleNamespace(workspace_id="ws-1"))
    monkeypatch.setattr(semantic_service.datasource_store, "find_local_source",
                        lambda source_id, workspace_id=None: {
                            "source_id": SOURCE, "workspace_id": "ws-1",
                            "db_ref": "duckdb://orders.csv", "enabled": True,
                        } if source_id == SOURCE else None)
    rows = dict(WASHINGTON)
    rows["的销"] = [{"value_id": "v-noise", "column_id": CITY, "value_text": "的销x", "match_type": "substring"}]
    monkeypatch.setattr(semantic_service.repository, "recall_value_dict", _dictionary(rows))


def test_value_matches_groups_exact_values_for_selected_source(bound_source):
    result = semantic_service.value_matches(SOURCE, "Washington 的销售额")
    assert result["source_id"] == SOURCE
    assert result["ambiguous"] == [{"value": "Washington",
                                    "columns": ["sales_orders.City", "sales_orders.State"]}]
    exact = [m for m in result["values"] if m["match_type"] == "exact"]
    assert [(m["table"], m["column"]) for m in exact] == [("sales_orders", "City"),
                                                           ("sales_orders", "State")]
    assert result["values"][-1]["match_type"] == "substring"


def test_value_matches_substring_hits_never_make_an_ambiguity(bound_source):
    result = semantic_service.value_matches(SOURCE, "的销售额")
    assert result["ambiguous"] == []


def test_value_matches_rejects_ref_without_source_id(bound_source):
    with pytest.raises(ValueError, match="source_id is required"):
        semantic_service.value_matches("", "Washington", db_ref="duckdb://orders.csv")


@pytest.mark.parametrize("name,expected", [
    ("id", True), ("order_id", True), ("Customer ID", True), ("customer-id", True),
    ("CustomerId", True), ("CustomerID", True), ("Row ID", True),
    ("paid", False), ("valid", False), ("City", False), ("Customer Name", False), ("PAID", False),
])
def test_identifier_columns_are_recognised_in_every_naming_style(name, expected):
    assert semantic_service._is_identifier_column(name) is expected


SCRIPTS = Path(__file__).resolve().parents[3] / "dataswarm" / "skills" / "nl2sql" / "scripts"


def _recall_tables_module(monkeypatch, *, matches=None, fail=False):
    fields = {"sales_orders": ["Row ID", "City", "State", "Sales"], "returns": ["Order ID", "Returned"]}
    client = types.ModuleType("_db_client")

    def value_matches(query_text, limit=20):
        if fail:
            raise RuntimeError("service down")
        return matches
    client.__dict__.update(
        query=lambda *_a, **_k: pytest.fail("duckdb recall must not run SQL"),
        emit=print, emit_error=lambda kind, why: pytest.fail(f"{kind}: {why}"),
        classify_error=lambda exc: ("ERR", str(exc), None),
        database_name=lambda: "orders.csv", source_type=lambda: "duckdb",
        execution_context=lambda: {"sql_dialect": "duckdb", "capabilities": {"query": True}},
        duckdb_tables=lambda: list(fields),
        glossary_resolve=lambda *_a, **_k: {"matches": []},
        metric_recall=lambda *_a, **_k: {"candidates": [], "channel_status": "no_hit"},
        source_id=lambda: "src",
        field_context=lambda *_a, **_k: {"packs": {"schema_tables": []}, "warnings": []},
        semantic_vector_recall=lambda *_a, **_k: {"tables": []},
        schema=lambda table: {"columns": [{"name": c, "type": "VARCHAR"} for c in fields[table]]},
        schema_columns=lambda: {"tables": [{"table": table, "columns": [
            {"name": c, "type": "VARCHAR"} for c in names]} for table, names in fields.items()]},
        value_matches=value_matches,
        # 多源改造（族 A）：recall_tables 新增选源参数，假 _db_client 需提供同名空实现
        add_selection_args=lambda parser: None,
        apply_selection_args=lambda args: None,
    )
    monkeypatch.setitem(sys.modules, "_db_client", client)
    spec = importlib.util.spec_from_file_location("recall_tables_under_test", SCRIPTS / "recall_tables.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_recall_tables_finds_a_table_through_a_value_and_flags_the_ambiguity(monkeypatch):
    matches = {"values": [{"value": "Washington", "table": "sales_orders", "column": c,
                           "match_type": "exact"} for c in ("City", "State")],
               "ambiguous": [{"value": "Washington",
                              "columns": ["sales_orders.City", "sales_orders.State"]}],
               "warnings": []}
    result = _recall_tables_module(monkeypatch, matches=matches).recall_tables("Washington 的销售额是多少")
    assert [item["name"] for item in result["items"]] == ["sales_orders"]
    assert result["items"][0]["matched_on"] == ["value"]
    assert result["ambiguous_values"] == matches["ambiguous"]
    assert len(result["value_matches"]) == 2


def test_recall_tables_without_the_value_service_still_answers(monkeypatch):
    module = _recall_tables_module(monkeypatch, fail=True)
    result = module.recall_tables("returned")
    assert [item["name"] for item in result["items"]] == ["returns"]
    assert result["ambiguous_values"] == [] and result["value_matches"] == []
    assert "value_matches_unavailable" in result["warnings"]


def test_table_recall_exposes_published_metric_definition_before_sql(monkeypatch):
    module = _recall_tables_module(monkeypatch)
    candidate = {"metric_key": "sales.completed", "revision_id": "rev-1",
                 "definition": {"fixed_filters": [{"field": "status", "value": "completed"}]}}
    monkeypatch.setattr(module, "metric_recall", lambda q, limit: {
        "candidates": [candidate], "channel_status": "ok", "warnings": []})
    result = module.recall_tables("completed sales")
    assert result["metric_discovery"]["candidates"] == [candidate]


def test_metric_discovery_outage_is_distinct_from_no_match(monkeypatch):
    module = _recall_tables_module(monkeypatch)

    def unavailable(*args, **kwargs):
        raise RuntimeError("service unavailable")

    monkeypatch.setattr(module, "metric_recall", unavailable)
    result = module.recall_tables("returned")
    assert result["items"][0]["name"] == "returns"
    assert result["metric_discovery"]["channel_status"] == "unavailable"
    assert "metric_recall_unavailable" in result["warnings"]


def test_table_recall_without_a_selected_source_explains_how_to_fix_it(monkeypatch):
    """没有选定数据源时给出带补参数方法的失败信封，不带调用栈崩溃。"""
    module = _recall_tables_module(monkeypatch)
    errors = []

    def missing():
        raise ValueError("source_id is required for business access — pass --source-id "
                         "(list sources with: dwcli datasource current)")

    def emit_error(kind, why):
        errors.append((kind, why))
        raise SystemExit(1)

    monkeypatch.setattr(module, "source_id", missing)
    monkeypatch.setattr(module, "emit_error", emit_error)
    monkeypatch.setattr(sys, "argv", ["recall_tables.py", "--query", "orders"])
    with pytest.raises(SystemExit) as exc:
        module.main()
    assert exc.value.code == 1
    assert len(errors) == 1 and "--source-id" in errors[0][1]


@pytest.mark.parametrize("failure", [OSError("cannot start CLI"), __import__("subprocess").TimeoutExpired("dwcli", 1)])
def test_metric_transport_failure_does_not_cancel_table_recall(monkeypatch, failure):
    module = _recall_tables_module(monkeypatch)

    def unavailable(*args, **kwargs):
        raise failure

    monkeypatch.setattr(module, "metric_recall", unavailable)
    result = module.recall_tables("returned")
    assert result["items"][0]["name"] == "returns"
    assert result["metric_discovery"]["channel_status"] == "unavailable"


def test_catalog_ranking_batches_columns_and_keeps_late_column_hits(monkeypatch):
    module = _recall_tables_module(monkeypatch)
    calls = []

    def snapshot():
        calls.append("batch")
        return {"tables": [{"table": f"table_{i:03}", "columns": [
            {"name": "revenue" if i == 99 else "other", "type": "DOUBLE"}]} for i in range(100)]}

    monkeypatch.setattr(module, "schema_columns", snapshot)
    result = module._search_duckdb("revenue", 1)
    assert calls == ["batch"]
    assert [item["name"] for item in result["items"]] == ["table_099"]


def test_partial_schema_failure_preserves_good_tables_and_warnings(monkeypatch):
    module = _recall_tables_module(monkeypatch)
    monkeypatch.setattr(module, "schema_columns", lambda: {"tables": [
        {"table": "broken", "error": "schema unreadable"},
        {"table": "sales", "columns": [{"name": "amount", "type": "REAL"}]}]})
    result = module.recall_tables("sales")
    assert [item["name"] for item in result["items"]] == ["sales"]
    assert result["catalog_complete"] is False
    assert result["schema_errors"] == [{"table": "broken", "error": "schema unreadable"}]
    assert "catalog_schema_incomplete" in result["warnings"]


def test_all_failed_schema_is_an_error_not_empty_success(monkeypatch):
    module = _recall_tables_module(monkeypatch)
    monkeypatch.setattr(module, "schema_columns", lambda: {"tables": [{"table": "broken", "error": "unreadable"}]})
    errors = []

    def fail(kind, why):
        errors.append(kind)
        raise SystemExit(1)

    monkeypatch.setattr(module, "emit_error", fail)
    with pytest.raises(SystemExit):
        module.recall_tables("sales")
    assert errors == ["SCHEMA_ERROR"]


@pytest.mark.parametrize("error", [RuntimeError("service failed"), __import__("subprocess").TimeoutExpired("dwcli", 1)])
def test_required_schema_failure_uses_error_envelope(monkeypatch, error):
    module = _recall_tables_module(monkeypatch)
    errors = []

    def unavailable():
        raise error

    def emit(kind, why):
        errors.append((kind, why))
        raise SystemExit(1)

    monkeypatch.setattr(module, "schema_columns", unavailable)
    monkeypatch.setattr(module, "emit_error", emit)
    with pytest.raises(SystemExit):
        module.recall_tables("sales")
    assert errors and str(error) in errors[0][1]


def test_service_timeout_has_transport_guidance(monkeypatch):
    import importlib
    import subprocess

    monkeypatch.syspath_prepend(str(SCRIPTS.parent.parent / "_dw_common" / "scripts"))
    classifier = importlib.import_module("dw_error_classify")
    kind, message, retry = classifier.classify_error(subprocess.TimeoutExpired("dwcli", 2))
    assert kind == "SERVICE_TIMEOUT" and retry
    assert "CLI" in message and "LIMIT" not in classifier.SUGGESTIONS[kind]


def test_full_read_ambiguity_reaches_parent_and_task_model_materials(full_read):
    from dataswarm.knowledge.engine.analysis.fetch_service import _full_task_materials, model_materials

    context = full_read(WASHINGTON)("Washington 的销售额是多少？")
    for materials in (context, _full_task_materials(context)):
        projected = model_materials(materials)
        assert projected["ambiguities"] == context["ambiguities"]
        columns = {c["name"]: c["value_candidates"]
                   for c in projected["packs"]["schema_tables"][0]["columns"]}
        assert columns == {"City": ["Washington"], "State": ["Washington"], "Sales": []}


def test_glossary_binding_matches_only_the_selected_source_and_exact_table(monkeypatch):
    module = _recall_tables_module(monkeypatch)
    associations = [
        {"source_id": "src", "target_kind": "column", "target_id": "col:sqlite:src:main.orders.amount"},
        {"source_id": "other", "target_kind": "table", "target_id": "tbl:sqlite:other:main.returns"},
    ]
    monkeypatch.setattr(module, "glossary_resolve", lambda *a, **kw: {"matches": [{
        "score": 1, "term": {"name": "净收入", "scope": {"physical_associations": associations}}}]})
    monkeypatch.setattr(module, "schema_columns", lambda: {"tables": [
        {"table": name, "columns": [{"name": "amount", "type": "NUMERIC"}]}
        for name in ['"main"."orders"', '"other"."orders"', '"main"."returns"']]})
    found = module.recall_tables("净收入")
    assert [(i["name"], i["matched_on"]) for i in found["items"]] == [('"main"."orders"', ["glossary"])]

@pytest.mark.parametrize('channel', ['glossary_resolve', 'metric_recall'])
@pytest.mark.parametrize('code', ['RELEASE_NOT_FOUND', 'RELEASE_BINDING_UNAVAILABLE', 'RELEASE_REQUIRED_STRICT'])
def test_invalid_release_is_not_a_recall_degradation(monkeypatch, channel, code):
    module = _recall_tables_module(monkeypatch)

    def reject(*args, **kwargs):
        raise RuntimeError(f'{code}: request denied')

    monkeypatch.setattr(module, channel, reject)
    def abort(kind, why):
        assert kind == code and why.startswith(code)
        raise SystemExit(1)

    monkeypatch.setattr(module, 'emit_error', abort)
    monkeypatch.setattr(module, 'schema_columns', lambda: pytest.fail('catalog read after rejected version'))
    with pytest.raises(SystemExit, match='1'):
        module.recall_tables('sales')
