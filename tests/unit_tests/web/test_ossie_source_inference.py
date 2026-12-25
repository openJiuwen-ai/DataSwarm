# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""OSSIE content-only HTTP imports share authorized source and dialect resolution."""
import json
import sqlite3
from copy import deepcopy

import pytest
import yaml

from dataswarm.knowledge.engine.metrics import ossie, semantic_link, store
from tests.unit_tests.web.conftest import OSSIE_EXAMPLE, WORKSPACE, write_published_snapshot
from tests.unit_tests.web.test_metrics_v2_api import PREFIX, FakeHandler


def _extension(node, **values):
    extensions = node.setdefault("custom_extensions", [])
    entry = next((e for e in extensions if e["vendor_name"] == "DATASWARM"), None)
    if entry is None:
        entry = {"vendor_name": "DATASWARM", "data": '{"profile_version":"1.0"}'}
        extensions.append(entry)
    data = json.loads(entry["data"])
    data.update(values)
    entry["data"] = json.dumps(data)


def _document():
    return yaml.safe_load(OSSIE_EXAMPLE.read_text(encoding="utf-8"))


def _post(document, **options):
    handler = FakeHandler(f"{PREFIX}:import-ossie", {"content": yaml.safe_dump(document), **options})
    handler._serve("POST")
    return handler.response


def _bindings():
    return [binding for metric in store.list_defs(WORKSPACE)
            for revision in store.list_revisions(metric.metric_id)
            for binding in store.list_bindings(revision.revision_id)]


def test_content_only_legacy_alias_infers_source_and_reimport_is_idempotent(e2e):
    first = _post(_document())
    assert first.status == 200, first.payload
    assert len(_bindings()) == 3
    assert all(b.datasource_ref == e2e["business_ref"] for b in _bindings())
    second = _post(_document())
    assert second.status == 200, second.payload
    assert second.payload["created"] is False
    assert second.payload["bindings"] == first.payload["bindings"]
    assert len(_bindings()) == 3


@pytest.mark.parametrize("level", ["model", "dataset"])
def test_source_id_declaration_without_alias(e2e, level):
    doc = _document()
    _extension(doc["datasets"][0], datasource_alias="")
    _extension(doc if level == "model" else doc["datasets"][0], source_id="biz_sales")
    result = _post(doc)
    assert result.status == 200, result.payload
    assert all(b.datasource_ref == e2e["business_ref"] for b in _bindings())


def test_explicit_mapping_controls_both_dialect_and_binding(e2e):
    doc = _document()
    _extension(doc, source_id="portable_sales")
    _extension(doc["datasets"][0], datasource_alias="old_sales", source_id="portable_sales")
    result = _post(doc, source_bindings={"portable_sales": "biz_sales"})
    assert result.status == 200, result.payload
    assert all(b.datasource_ref == e2e["business_ref"] for b in _bindings())


@pytest.mark.parametrize("options", [{"source_id": "biz_sales"},
                                      {"source_id": "biz_sales", "target_db_type": "sqlite"}])
def test_request_source_is_used_for_binding(e2e, options):
    doc = _document()
    _extension(doc["datasets"][0], datasource_alias="portable_sales")
    result = _post(doc, **options)
    assert result.status == 200, result.payload
    assert all(b.datasource_ref == e2e["business_ref"] for b in _bindings())


@pytest.mark.parametrize("change", ["missing", "disabled", "foreign", "ambiguous", "dialect"])
def test_invalid_source_fails_before_writing_metrics(e2e, change):
    doc = _document()
    if change == "missing":
        _extension(doc, source_id="unavailable")
    elif change == "dialect":
        _extension(doc, target_db_type="mysql")
    else:
        with sqlite3.connect(e2e["tmp_path"] / "meta.db") as conn:
            if change == "disabled":
                conn.execute("UPDATE dw_datasources SET enabled=0")
            elif change == "foreign":
                conn.execute("UPDATE dw_datasources SET workspace_id='another'")
            else:
                conn.execute("UPDATE dw_datasources SET name='legacy'")
                conn.execute("INSERT INTO dw_datasources "
                             "(source_id,workspace_id,source_type,name,config,db_ref,physical_key,created_at,updated_at) "
                             "SELECT 'second',workspace_id,source_type,name,config,db_ref,'second',created_at,updated_at "
                             "FROM dw_datasources")
        if change == "ambiguous":
            _extension(doc["datasets"][0], datasource_alias="legacy")
    result = _post(doc)
    # 源解析不通过是 422 QUERY_PLAN_INVALID：请求格式没问题，是映射和方言对不上
    assert result.status == 422, result.payload
    assert store.list_defs(WORKSPACE) == []


def test_dialect_alone_never_authorizes_a_missing_source(e2e):
    doc = _document()
    _extension(doc["datasets"][0], datasource_alias="")
    result = _post(doc, target_db_type="sqlite")
    # 源解析不通过是 422 QUERY_PLAN_INVALID：请求格式没问题，是映射和方言对不上
    assert result.status == 422, result.payload
    assert store.list_defs(WORKSPACE) == []


def test_count_star_uses_unique_dimension_dataset(e2e):
    doc = _document()
    doc["datasets"].append({"name": "unrelated", "source": "app.unrelated", "fields": []})
    _extension(doc, source_id="biz_sales")
    metric = doc["metrics"][1]
    metric["expression"]["dialects"][0]["expression"] = "COUNT(*)"
    result = _post(doc)
    assert result.status == 200, result.payload
    assert len(_bindings()) == 3
    assert all(b.source_table == "orders" for b in _bindings())


def test_multiple_expression_datasets_are_not_arbitrarily_bound():
    doc = _document()
    doc["datasets"].append({"name": "other", "source": "app.other", "fields": []})
    doc["metrics"][0]["expression"]["dialects"][0]["expression"] = "SUM(orders.amount_cny + other.amount)"
    model = ossie.parse_ossie(yaml.safe_dump(doc))
    revisions = ossie.to_revisions(model, WORKSPACE)
    bindings = ossie.resolve_bindings(model, WORKSPACE,
                                     dict(zip([model.metric_key_of(m) for m in model.metrics], revisions)),
                                     datasource_resolver=lambda alias: "sqlite:///test.db")
    assert bindings[0].verify_status == "unbound"


@pytest.mark.parametrize("dimensions", ["conflicting", "explicit", "invalid"])
def test_count_star_dataset_resolution_is_unambiguous(dimensions):
    doc = _document()
    doc["datasets"].append({"name": "other", "source": "app.other", "fields": []})
    metric = doc["metrics"][0]
    metric["expression"]["dialects"][0]["expression"] = "COUNT(*)"
    _extension(metric, allowed_dimensions=["other.region"],
               dataset="orders" if dimensions == "explicit" else "missing" if dimensions == "invalid" else "")
    model = ossie.parse_ossie(yaml.safe_dump(doc))
    revisions = ossie.to_revisions(model, WORKSPACE)
    by_key = dict(zip([model.metric_key_of(m) for m in model.metrics], revisions))
    if dimensions == "invalid":
        with pytest.raises(ossie.OssieSchemaError, match="dataset"):
            ossie.resolve_bindings(model, WORKSPACE, by_key, datasource_resolver=lambda alias: "ref")
    else:
        bindings = ossie.resolve_bindings(model, WORKSPACE, by_key, datasource_resolver=lambda alias: "ref")
        assert bindings[0].source_table == ("orders" if dimensions == "explicit" else "")


def test_each_dataset_uses_its_own_source_and_dialect(e2e, monkeypatch):
    from dataswarm.knowledge.engine.datasource import access

    second_ref = f"sqlite://{e2e['tmp_path'] / 'second.db'}"
    with sqlite3.connect(e2e["tmp_path"] / "meta.db") as conn:
        conn.execute("INSERT INTO dw_datasources "
                     "(source_id,workspace_id,source_type,name,config,db_ref,physical_key,created_at,updated_at) "
                     "SELECT 'second',workspace_id,source_type,'second',config,?,'second',created_at,updated_at "
                     "FROM dw_datasources", (second_ref,))
    original_context = access.ResolvedSource.public_context

    def public_context(source):
        context = original_context(source)
        if source.row["source_id"] == "second":
            context["sql_dialect"] = "snowflake"
        return context

    monkeypatch.setattr(access.ResolvedSource, "public_context", public_context)
    doc = _document()
    _extension(doc, source_id="biz_sales")
    dataset = deepcopy(doc["datasets"][0])
    dataset["name"] = "other"
    _extension(dataset, source_id="second")
    doc["datasets"].append(dataset)
    metric = deepcopy(doc["metrics"][0])
    metric["name"] = "other_total"
    metric["expression"]["dialects"] = [
        {"dialect": "ANSI_SQL", "expression": "SUM(other.amount_cny)"},
        {"dialect": "SNOWFLAKE", "expression": "SUM(other.amount_cny) + 1"}]
    _extension(metric, metric_key="commerce.other_total", default_time_dimension="other.paid_at",
               allowed_dimensions=["other.region"])
    doc["metrics"].append(metric)
    result = _post(doc)
    assert result.status == 200, result.payload
    definition = store.get_def_by_key(WORKSPACE, "commerce.other_total")
    revision = store.list_revisions(definition.metric_id)[0]
    assert revision.expression.resolved_dialect == "SNOWFLAKE"
    assert store.list_bindings(revision.revision_id)[0].datasource_ref == second_ref
    other_bindings = [b for b in _bindings() if b.revision_id != revision.revision_id]
    assert all(b.datasource_ref == e2e["business_ref"] for b in other_bindings)


def test_explicit_dialect_does_not_skip_source_authorization(e2e):
    result = _post(_document(), source_id="unavailable", target_db_type="sqlite")
    # 源解析不通过是 422 QUERY_PLAN_INVALID：请求格式没问题，是映射和方言对不上
    assert result.status == 422, result.payload
    assert store.list_defs(WORKSPACE) == []


def test_reimport_cannot_silently_rebind_existing_revision(e2e):
    assert _post(_document()).status == 200
    with sqlite3.connect(e2e["tmp_path"] / "meta.db") as conn:
        conn.execute("INSERT INTO dw_datasources "
                     "(source_id,workspace_id,source_type,name,config,db_ref,physical_key,created_at,updated_at) "
                     "SELECT 'second',workspace_id,source_type,'second',config,?,'second',created_at,updated_at "
                     "FROM dw_datasources", (f"sqlite://{e2e['tmp_path'] / 'second.db'}",))
    result = _post(_document(), source_id="second")
    # 源解析不通过是 422 QUERY_PLAN_INVALID：请求格式没问题，是映射和方言对不上
    assert result.status == 422, result.payload
    assert len(_bindings()) == 3
    assert all(b.datasource_ref == e2e["business_ref"] for b in _bindings())


@pytest.mark.parametrize("referenced", [False, True])
def test_missing_dataset_column_only_blocks_metrics_that_require_it(e2e, referenced):
    doc = _document()
    doc["datasets"][0]["fields"].append({
        "name": "missing_derived_flag", "datatype": "Integer",
        "expression": {"dialects": [{"dialect": "ANSI_SQL", "expression": "missing_derived_flag"}]}})
    if referenced:
        doc["metrics"][0]["expression"]["dialects"][0]["expression"] = "SUM(orders.missing_derived_flag)"
    result = _post(doc)
    assert result.status == 200, result.payload
    write_published_snapshot(e2e)
    bindings = _bindings()
    warnings = []
    semantic_link.ensure_semantic_refs(WORKSPACE, {b.revision_id: [b] for b in bindings}, warnings)
    failed = [b for b in _bindings() if b.verify_status == "failed"]
    assert len(failed) == int(referenced), [(b.source_table, b.verify_detail) for b in failed]
    if referenced:
        assert "missing_derived_flag" in failed[0].verify_detail


def test_reimport_repairs_legacy_candidate_maps_and_revalidates(e2e):
    result = _post(_document())
    assert result.status == 200
    before_ids = result.payload["bindings"]
    with sqlite3.connect(e2e["tmp_path"] / "meta.db") as conn:
        for binding in _bindings():
            legacy_map = {**binding.column_map, "missing_derived_flag": "missing_derived_flag"}
            conn.execute("UPDATE dw_metric_bindings SET column_map_json=?,verify_status='failed',verify_detail=? "
                         "WHERE binding_id=?", (json.dumps(legacy_map), "missing column", binding.binding_id))
    write_published_snapshot(e2e)
    result = _post(_document())
    assert result.status == 200, result.payload
    assert result.payload["bindings"] == before_ids
    assert len(_bindings()) == 3
    assert all(b.verify_status == "verified" for b in _bindings())
    assert all("missing_derived_flag" not in b.column_map for b in _bindings())


def test_reimport_does_not_rewrite_published_binding_maps(e2e):
    assert _post(_document()).status == 200
    with sqlite3.connect(e2e["tmp_path"] / "meta.db") as conn:
        for binding in _bindings():
            legacy_map = {**binding.column_map, "missing_derived_flag": "missing_derived_flag"}
            conn.execute("UPDATE dw_metric_bindings SET column_map_json=? WHERE binding_id=?",
                         (json.dumps(legacy_map), binding.binding_id))
        conn.execute("UPDATE dw_metric_revisions SET status='published'")
    result = _post(_document())
    assert result.status == 200, result.payload
    assert all("missing_derived_flag" in b.column_map for b in _bindings())


@pytest.mark.parametrize("concurrent_change", ["published", "source_changed"])
def test_candidate_map_update_rechecks_revision_and_physical_identity(e2e, concurrent_change):
    from dataswarm.knowledge.engine.metrics.errors import DefinitionError

    assert _post(_document()).status == 200
    binding = _bindings()[0]
    with sqlite3.connect(e2e["tmp_path"] / "meta.db") as conn:
        if concurrent_change == "published":
            conn.execute("UPDATE dw_metric_revisions SET status='published' WHERE revision_id=?",
                         (binding.revision_id,))
        else:
            conn.execute("UPDATE dw_metric_bindings SET datasource_ref='changed' WHERE binding_id=?",
                         (binding.binding_id,))
    columns = dict(list(binding.column_map.items())[:1])
    with pytest.raises(DefinitionError, match="候选绑定"):
        store.narrow_candidate_binding(binding, columns)
    assert store.list_bindings(binding.revision_id)[0].column_map == binding.column_map
