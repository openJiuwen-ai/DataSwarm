from dataswarm.knowledge.engine.release import protocol


def test_legacy_conversion_strips_workspace_and_physical_node_ids() -> None:
    legacy = {
        "format_version": 1,
        "assets": {
            "glossary_terms": [{
                "term_id": "term_a", "workspace_id": "ws-a", "name": "销售额",
                "definition": "金额", "synonyms": "[]",
                "scope_json": '{"source_ids":["sales"],"column_ids":["col:sqlite:sales:sales_db.orders.amount"]}',
            }],
            "ontology_workbench": [], "metric_defs": [], "metric_revisions": [],
            "metric_bindings": [], "knowledge_assets": [],
        },
    }
    document = protocol.from_rows(legacy["assets"])
    protocol.validate_document(document)
    assert document["release_id"].startswith("rel_")
    assert "workspace_id" not in document["terms"][0]
    assert document["physical_contract"]["sources"][0]["source"] == "sales"
    assert document["physical_contract"]["sources"][0]["refs"][1]["column"] == "amount"
