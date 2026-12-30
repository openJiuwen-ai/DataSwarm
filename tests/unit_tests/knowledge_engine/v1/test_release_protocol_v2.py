from __future__ import annotations

import pytest

from dataswarm.knowledge.engine.release import protocol


def _doc() -> dict:
    return protocol.new_document(
        terms=[{"term_id": "term_a", "name": "销售额"}],
        metrics=[{"metric_key": "commerce.gmv", "revision_id": "rev_a"}],
        physical_contract={
            "sources": [{
                "source": "sales",
                "refs": [{
                    "source": "sales", "database": "sales_db", "table": "orders",
                    "column": "amount", "logical_type": "number",
                }],
            }],
        },
    )


def test_v2_document_has_content_addressed_release_id() -> None:
    document = _doc()
    assert document["format_version"] == 2
    assert document["protocol"] == protocol.PROTOCOL
    assert document["release_id"] == protocol.release_id(document)
    assert document["release_id"].startswith("rel_")
    assert protocol.logical_digest(document) == protocol.logical_digest({**document, "release_id": "rel_other"})


def test_v2_digest_is_independent_of_mapping_insertion_order() -> None:
    first = _doc()
    second = {
        "physical_contract": first["physical_contract"],
        "views": [], "knowledge": [], "metrics": first["metrics"], "joins": [],
        "relations": [], "entities": [], "terms": first["terms"],
        "protocol": protocol.PROTOCOL, "format_version": 2,
    }
    assert protocol.logical_digest(first) == protocol.logical_digest(second)


def test_v2_rejects_legacy_format() -> None:
    with pytest.raises(protocol.ProtocolError, match="format_version"):
        protocol.validate_document({"format_version": 1})


def test_v2_rejects_local_physical_node_ids() -> None:
    document = _doc()
    document["physical_contract"]["sources"][0]["refs"][0]["column"] = "col:mysql:sales:db.orders.amount"
    document["release_id"] = ""
    with pytest.raises(protocol.ProtocolError, match="local node id"):
        protocol.validate_document(document)


def test_v2_rejects_mismatched_contract_source() -> None:
    document = _doc()
    document["physical_contract"]["sources"][0]["refs"][0]["source"] = "inventory"
    document["release_id"] = ""
    with pytest.raises(protocol.ProtocolError, match="source"):
        protocol.validate_document(document)


def test_v2_rejects_nested_environment_fields() -> None:
    document = _doc()
    document["metrics"] = [{"metric_key": "commerce.gmv", "definition": {"workspace_id": "ws-a"}}]
    document["release_id"] = ""
    with pytest.raises(protocol.ProtocolError, match="禁止的环境字段"):
        protocol.validate_document(document)


def test_contract_cannot_omit_a_metric_column_or_a_semantic_reference():
    table = {'source': 'sales', 'database': 'main', 'table': 'orders'}
    metric = {'metric_key': 'sales.total', 'revision_id': 'rev1',
              'bindings': [{**table, 'columns': {'price': 'amount'}}]}
    with pytest.raises(protocol.ProtocolError, match='physical_contract'):
        protocol.new_document(metrics=[metric], physical_contract={'sources': [{'source': 'sales', 'refs': [table]}]})
    with pytest.raises(protocol.ProtocolError, match='physical_contract'):
        protocol.new_document(terms=[{'term_id': 't', 'physical_refs': [table]}])


def test_knowledge_keeps_evidence_but_rebinds_the_field_outside_the_archive():
    import json

    column = 'col:sqlite:sales:main.orders.amount'
    row = {'asset_id': 'rule', 'asset_type': 'rule', 'lineage_id': 'line', 'supersedes_asset_id': 'previous',
           'scope_json': json.dumps({'column_ids': [column], 'snapshot_ids': ['ss-old']}),
           'source_json': json.dumps({'origin': 'manual', 'document_path': '/path', 'evidence_quote': 'order',
                                      'schema': {'db_ref': 'sqlite://local', 'source_key': 'key', 'table': 'orders'}}),
           'payload_json': json.dumps({'field': column, 'operator': '=', 'value': 1})}
    document = protocol.from_rows({'knowledge_assets': [row]})
    body = protocol.canonical_bytes(document)
    assert all(text not in body for text in (b'col:', b'ss-old', b'/path', b'source_key', b'db_ref', b'previous'))
    rebound = protocol.runtime_assets(document, workspace_id='target', binding_refs=[{
        'source_name': 'sales', 'database_name': 'main', 'table_name': 'orders', 'column_name': 'amount',
        'resolved_column_id': 'col:mysql:sales:main.orders.amount'}])['knowledge_assets'][0]
    assert json.loads(rebound['payload_json'])['field'] == 'col:mysql:sales:main.orders.amount'
    assert json.loads(rebound['source_json'])['evidence_quote'] == 'order'
    assert rebound['lineage_id'] == 'line' and not rebound['supersedes_asset_id']
