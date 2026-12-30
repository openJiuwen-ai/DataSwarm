from types import SimpleNamespace

from dataswarm.knowledge.engine.release import content, protocol


def test_v2_builder_adds_resolvable_manual_join(monkeypatch) -> None:
    legacy = {
        "assets": {
            "glossary_terms": [], "ontology_workbench": [], "metric_defs": [], "metric_revisions": [],
            "metric_bindings": [], "knowledge_assets": [],
            "semantic_join_status": [{"source_id": "sales", "join_node_id": "jp:1", "status": "verified"}],
        }
    }
    left = "col:sqlite:sales:sales_db.orders.customer_id"
    right = "col:sqlite:sales:sales_db.customers.id"
    join = SimpleNamespace(node_id="jp:1", left_column_id=left, right_column_id=right)
    monkeypatch.setattr(content, "collect_rows", lambda _workspace: legacy["assets"])
    from dataswarm.knowledge.engine.semantic import repository
    monkeypatch.setattr(repository, "latest_published_snapshot",
                        lambda _source, **kwargs: SimpleNamespace(joins=[join]))
    document = content.build_release_content("ws-a")
    protocol.validate_document(document)
    assert document["joins"][0]["status"] == "verified"
    assert document["joins"][0]["left"]["column"] == "customer_id"
