from dataswarm.knowledge.engine.release import protocol


def test_v2_runtime_assets_provide_existing_metric_reader_shapes() -> None:
    document = protocol.new_document(metrics=[{
        "metric_id": "metric_a", "metric_key": "commerce.gmv", "name": "销售额",
        "revision_id": "revision_a", "definition": {"expression_json": "{}"},
        "bindings": [{"source": "sales", "database": "sales_db", "table": "orders", "columns": {"amount": "amount"}}],
    }], physical_contract={"sources": [{"source": "sales", "refs": [
        {"source": "sales", "database": "sales_db", "table": "orders"},
        {"source": "sales", "database": "sales_db", "table": "orders", "column": "amount"},
    ]}]})
    assets = protocol.runtime_assets(document, workspace_id="ws-a")
    assert assets["metric_defs"][0]["current_revision_id"] == "revision_a"
    assert assets["metric_bindings"][0]["source_table"] == "sales_db.orders"
    assert assets["metric_verified_sql"] == []
