# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Outdated publication, audit preservation and candidate recovery contracts."""
from __future__ import annotations

import json
import sqlite3
from dataclasses import replace
from pathlib import Path

import pytest

from dataswarm.knowledge.engine.metrics import store
from dataswarm.knowledge.engine.metrics.model import Binding, ExpressionSpec, MetricRevision
from dataswarm.knowledge.engine.semantic import impact, associations, source_changes
from dataswarm.knowledge.engine.semantic.fingerprint import ChangeEvent
from dataswarm.knowledge.engine.knowledge import store as knowledge
from dataswarm.knowledge.engine.common.schema.ensure import ensure_system_schema
from dataswarm.knowledge.engine.common import workspace_context


@pytest.fixture
def metadata(tmp_path, monkeypatch):
    path = tmp_path / 'availability.db'
    ref = f'sqlite://{path}'
    monkeypatch.setenv('JIUWENSWARM_ORCH_DB', ref)
    monkeypatch.setenv('JIUWENSWARM_DEPLOY_SCHEMA_DIR', str(Path(__file__).resolve().parents[3] / 'deploy/schema'))
    context = workspace_context.WorkspaceContext('ws', 'ws', '', ref)
    monkeypatch.setattr(workspace_context, 'current_workspace', lambda: context)
    monkeypatch.setattr(workspace_context, 'resolve', lambda workspace_id=None: context)
    monkeypatch.setattr(workspace_context, 'selected_workspace_id', lambda: 'ws')
    monkeypatch.setattr(workspace_context, 'is_yaml_workspace', lambda workspace_id: False)
    ensure_system_schema(ref)
    with sqlite3.connect(path) as conn:
        for sid in ('A', 'B'):
            conn.execute("INSERT INTO dw_datasources (source_id,workspace_id,physical_key,source_type,config,"
                         "db_ref,created_at,updated_at) VALUES (?,'ws',?,'sqlite','{}',?,'now','now')",
                         (sid, sid, f'sqlite://{sid}.db'))
    return path


def metric(key, dependencies=(), source='A'):
    definition = store.create_def(workspace_id='ws', metric_key=key, name=key)
    revision = MetricRevision(revision_id=f'rev-{key}', metric_id=definition.metric_id, workspace_id='ws',
                              revision_no=1, metric_type='derived' if dependencies else 'atomic',
                              expression=ExpressionSpec(unparsed_reason='impact fixture'), dependencies=dependencies,
                              status='published', created_at='now')
    store.create_revision(revision)
    store.set_current_revision(definition.metric_id, revision.revision_id)
    if not dependencies:
        store.create_binding(Binding(binding_id=f'b-{key}', revision_id=revision.revision_id, workspace_id='ws',
                                     datasource_ref=f'sqlite://{source}.db', source_table='db.orders',
                                     column_map={'amount': 'amount'}, verify_status='verified', created_at='now'))
    return store.get_def(definition.metric_id), revision


def asset(kind, scope, name=None):
    row = knowledge.create_candidate({'asset_type': kind, 'title': name or kind, 'content': 'definition',
                                      'source': {'origin': 'manual'}, 'scope': scope})
    # Fixture represents a previously published asset; publication validation is tested separately.
    with knowledge._connect() as conn:
        conn.execute("UPDATE dw_business_knowledge SET status='published' WHERE asset_id=?", (row['asset_id'],))
        conn.commit()
    return row


@pytest.mark.parametrize('operation', ['column', 'table', 'type', 'delete', 'readdress'])
def test_impact_closure_and_knowledge_audit(metadata, operation):
    definition, revision = metric('sales')
    _, derived = metric('net', ('sales',))
    _, ratio = metric('ratio', ('net',))
    other, _ = metric('other', source='B')
    scope = {'source_ids': ['A', 'B'], 'physical_associations': [
        {'source_id': source, 'target_kind': 'column', 'target_id': f'col:sqlite:{source}:db.orders.amount'}
        for source in ('A', 'B')]}
    mapping = asset('mapping', scope)
    rule = asset('rule', {'metric_keys': ['ratio']}, 'indirect')
    logical = asset('rule', {'source_ids': ['A'], 'workspace_wide': True}, 'logical')
    example = asset('example', scope)
    if operation == 'delete':
        source_changes.delete_source('A', 'ws', 'delete-A')
    elif operation == 'readdress':
        source_changes.readdress_source('A', 'ws', {}, 'sqlite://new-A.db', '', 'move-A')
    else:
        object_id = 'tbl:sqlite:A:db.orders' if operation == 'table' else 'col:sqlite:A:db.orders.amount'
        event = ChangeEvent(object_id, 'tbl' if operation == 'table' else 'col',
                            'type_changed' if operation == 'type' else 'removed', 'high')
        impact.propagate('A', [event], 'sqlite://A.db')
        impact.propagate('A', [event], 'sqlite://A.db')
    assert store.published_revision(definition) is None
    for rev in (revision, derived, ratio):
        assert store.get_revision(rev.revision_id).status == 'outdated'
    assert store.published_revision(other) is not None
    assert knowledge.get_asset(mapping['asset_id'])['status'] == 'outdated'
    assert knowledge.get_asset(rule['asset_id'])['status'] == 'outdated'
    assert knowledge.get_asset(logical['asset_id'])['status'] == 'published'
    assert knowledge.get_asset(example['asset_id'])['status'] == 'published'
    with sqlite3.connect(metadata) as conn:
        statuses = conn.execute("SELECT source_id,status FROM dw_physical_associations WHERE asset_id=? "
                                "ORDER BY source_id", (mapping['asset_id'],)).fetchall()
        assert statuses == [('A', 'invalid'), ('B', 'active')]
        assert conn.execute("SELECT COUNT(*) FROM dw_knowledge_events WHERE asset_id=? AND action='outdated'",
                            (mapping['asset_id'],)).fetchone()[0] == 1


def test_current_outdated_never_falls_back_to_historical_published(metadata):
    definition, revision = metric('sales')
    current = replace(revision, revision_id='rev-new', revision_no=2, status='outdated')
    store.create_revision(current)
    store.set_current_revision(definition.metric_id, current.revision_id)
    definition = store.get_def(definition.metric_id)
    assert store.published_revision(definition) is None
    page = store.list_defs_page('ws', status='outdated')
    assert page['total'] == 1 and page['rows'][0]['has_published'] is False
    assert page['status_counts'] == {'published': 0, 'draft': 0, 'outdated': 1}
    assert store.list_defs_page('ws', status='published')['total'] == 0
    assert store.list_defs_page('ws', status='draft')['total'] == 0


def test_recovery_has_new_identity_and_preserves_incoming_refs(metadata):
    original = asset('rule', {'workspace_wide': True})
    with knowledge._connect() as conn:
        conn.execute("UPDATE dw_business_knowledge SET status='outdated' WHERE asset_id=?", (original['asset_id'],))
        conn.commit()
    incoming = asset('rule', {'entity_ids': [original['asset_id']]}, 'incoming')
    first = knowledge.clone_candidate(original['asset_id'])
    second = knowledge.clone_candidate(original['asset_id'])
    assert first['asset_id'] != original['asset_id']
    assert first['lineage_id'] == original['asset_id'] and first['version_no'] == 2
    assert second['version_no'] == 3 and first['validation'] == {}
    assert first['supersedes_asset_id'] == original['asset_id']
    assert knowledge.incoming_references(original['asset_id'])[0]['asset_id'] == incoming['asset_id']
    knowledge.transition(first['asset_id'], 'publish')
    with pytest.raises(ValueError, match='lineage'):
        knowledge.transition(second['asset_id'], 'publish')
    assert knowledge.get_asset(original['asset_id'])['status'] == 'outdated'
    assert knowledge.get_asset(incoming['asset_id'])['scope']['entity_ids'] == [original['asset_id']]


def test_terms_keep_concepts_when_last_physical_target_is_invalid(metadata):
    from dataswarm.knowledge.engine.glossary import db
    with sqlite3.connect(metadata) as conn:
        scope = {'source_ids': ['A'], 'column_ids': ['db.orders.amount']}
        conn.execute("INSERT INTO dw_ontology_terms (term_id,name,definition,status,scope_json,created_at,updated_at) "
                     "VALUES ('term','Revenue','Concept','active',?,'now','now')", (json.dumps(scope),))
        associations.record_scope(conn, 'ws', 'term', 'term', scope)
    source_changes.delete_source('A', 'ws', 'delete-term')
    term = db.get_term('term')
    assert term['status'] == 'active' and term['scope']['column_ids'] == []
    assert json.loads(term['scope_json'])['column_ids'] == []


def test_mapping_dimensions_are_not_physical_targets(metadata):
    from dataswarm.knowledge.engine.knowledge.publication import validate_publication
    with pytest.raises(ValueError, match='physical targets'):
        validate_publication({'asset_type': 'mapping', 'scope': {'dimensions': ['region']},
                              'source': {'origin': 'manual'}})


def test_lagging_candidate_text_is_rejected_before_new_context(metadata):
    from dataswarm.knowledge.engine.semantic.eligibility import recheck_packs
    definition, revision = metric('sales')
    mapping = asset('mapping', {'source_ids': ['A'], 'column_ids': ['db.orders.amount']})
    packs = {'metrics_candidates': [{'metric_key': 'sales', 'revision_id': revision.revision_id,
                                     'definition': {'cached': 'old text'}}],
             'knowledge_assets': [{'asset_id': mapping['asset_id'], 'asset_type': 'mapping', 'content': 'cached old text'}]}
    impact.propagate('A', [ChangeEvent('col:sqlite:A:db.orders.amount', 'col', 'removed', 'high')], 'sqlite://A.db')
    rejected = recheck_packs('ws', packs)
    assert packs['metrics_candidates'] == [] and packs['knowledge_assets'] == []
    assert {item['kind'] for item in rejected} == {'metric', 'knowledge'}
    assert all('content' not in item and 'view' not in item for item in rejected)
    assert store.revision_outdated_details(revision.revision_id)[0]['event_id']
    assert knowledge.get_asset(mapping['asset_id'])['content'] == 'definition'


def test_failed_required_binding_and_outdated_revision_cannot_publish(metadata):
    from dataswarm.knowledge.engine.metrics.versioning import publish_release
    from dataswarm.knowledge.engine.metrics.errors import DefinitionError
    definition, old = metric('sales')
    revision = replace(old, revision_id='candidate-sales', revision_no=2, status='candidate',
                       expression=ExpressionSpec(resolved_dialect='sqlite', dialects={'sqlite': 'SUM(amount)'}))
    store.create_revision(revision)
    for name, status in (('ok', 'verified'), ('failed', 'failed')):
        store.create_binding(Binding(binding_id=name, revision_id=revision.revision_id, workspace_id='ws',
                                     datasource_ref='sqlite://A.db', source_table='db.orders',
                                     column_map={'amount': 'amount'}, verify_status=status, created_at='now'))
    with pytest.raises(DefinitionError, match='verified'):
        publish_release('ws', [revision.revision_id])
    store.update_revision_status(old.revision_id, 'outdated')
    with pytest.raises(DefinitionError, match='新建修订'):
        publish_release('ws', [old.revision_id])


def test_snapshot_failure_recorded_by_validation_blocks_release(metadata):
    from dataswarm.knowledge.engine.metrics.versioning import publish_release
    from dataswarm.knowledge.engine.metrics.errors import DefinitionError
    definition, old = metric('sales')
    candidate = replace(old, revision_id='candidate', revision_no=2, status='candidate',
                        expression=ExpressionSpec(resolved_dialect='sqlite', dialects={'sqlite': 'SUM(amount)'}))
    store.create_revision(candidate)
    store.create_binding(Binding(binding_id='candidate-binding', revision_id='candidate', workspace_id='ws',
                                 datasource_ref='sqlite://A.db', source_table='db.orders',
                                 column_map={'amount': 'amount'}, verify_status='verified', created_at='now'))
    with pytest.raises(DefinitionError, match='语义快照'):
        publish_release('ws', ['candidate'])
    assert store.list_bindings('candidate')[0].verify_status == 'failed'
    assert store.get_revision('candidate').status == 'candidate'
    assert not store.list_releases('ws')


def test_dependency_cycle_missing_and_cross_source_rejected(metadata):
    from dataswarm.knowledge.engine.metrics.versioning.publish import _publication_closure
    from dataswarm.knowledge.engine.metrics.errors import DefinitionError
    _, left = metric('left', ('right',))
    _, right = metric('right', ('left',))
    with pytest.raises(DefinitionError, match='成环'):
        _publication_closure('ws', [left, right])
    with pytest.raises(DefinitionError, match='未发布'):
        _publication_closure('ws', [replace(left, dependencies=('missing',))])
    metric('A')
    metric('B', source='B')
    with pytest.raises(DefinitionError, match='单源'):
        _publication_closure('ws', [replace(left, dependencies=('A', 'B'))])


def test_impact_rollback_restores_status_and_audit(metadata, monkeypatch):
    definition, revision = metric('sales')
    mapping = asset('mapping', {'source_ids': ['A'], 'column_ids': ['db.orders.amount']})
    monkeypatch.setattr(source_changes, '_invalidate_associations', lambda *_: (_ for _ in ()).throw(RuntimeError('fail')))
    with pytest.raises(RuntimeError, match='fail'):
        source_changes.delete_source('A', 'ws', 'rollback')
    assert store.published_revision(definition) is not None
    assert knowledge.get_asset(mapping['asset_id'])['status'] == 'published'
    assert store.revision_outdated_details(revision.revision_id) == []
    assert store.list_bindings(revision.revision_id)[0].verify_status == 'verified'


def test_concurrent_lineage_publish_has_one_winner(metadata):
    from concurrent.futures import ThreadPoolExecutor
    from dataswarm.knowledge.engine.knowledge import lifecycle
    original = asset('rule', {'workspace_wide': True})
    with sqlite3.connect(metadata) as conn:
        conn.execute("UPDATE dw_business_knowledge SET status='outdated' WHERE asset_id=?", (original['asset_id'],))
    candidates = [knowledge.clone_candidate(original['asset_id']) for _ in range(2)]
    # Test the DB lock across callers without relying on the process-local wrapper.
    assert lifecycle.current()
    def publish(candidate):
        try:
            knowledge.transition(candidate['asset_id'], 'publish')
            return 'published'
        except ValueError as error:
            assert 'lineage' in str(error)
            return 'rejected'
    with ThreadPoolExecutor(max_workers=2) as executor:
        assert sorted(executor.map(publish, candidates)) == ['published', 'rejected']


def test_lineage_migration_preserves_legacy_rows_and_is_idempotent(metadata):
    import runpy

    migrate = runpy.run_path(str(Path(__file__).resolve().parents[3] /
                                'scripts/dw-ops/migrate_semantic_availability.py'))['migrate']
    legacy = asset('mapping', {'dimensions': ['region']})
    rule = asset('rule', {'workspace_wide': True})
    with sqlite3.connect(metadata) as conn:
        # Emulate the previous table schema while retaining all real data.
        for name in ('lineage_id', 'version_no', 'supersedes_asset_id'):
            conn.execute(f'ALTER TABLE dw_business_knowledge DROP COLUMN {name}')
    result = migrate(f'sqlite://{metadata}')
    assert result == {'columns_added': 3, 'mappings_outdated': 1}
    old = knowledge.get_asset(legacy['asset_id'])
    assert old['status'] == 'outdated' and old['content'] == legacy['content']
    assert old['lineage_id'] == old['asset_id'] and old['version_no'] == 1
    assert old['validation']['outdated']['reason'] == 'mapping_physical_targets_missing'
    assert knowledge.get_asset(rule['asset_id'])['status'] == 'published'
    assert migrate(f'sqlite://{metadata}') == {'columns_added': 0, 'mappings_outdated': 0}


def test_mapping_publication_pins_current_target_and_recovery_can_keep_only_B(metadata):
    from dataswarm.knowledge.engine.semantic import repository
    from dataswarm.knowledge.engine.semantic.model import ColumnMeta, DataSourceMeta, DatabaseMeta, MetadataSnapshot, TableMeta
    for sid in ('A', 'B'):
        snapshot = MetadataSnapshot(f'snapshot-{sid}', f'run-{sid}', DataSourceMeta(sid, 'sqlite', f'sqlite://{sid}.db'),
            [DatabaseMeta(sid, 'sqlite', 'db')], [TableMeta(sid, 'sqlite', 'db', 'orders', columns=[
                ColumnMeta(sid, 'sqlite', 'db', 'orders', 'amount', 'decimal', 'decimal', 1)])])
        repository.save_snapshot(snapshot, 'published')
    original = knowledge.create_candidate({'asset_type': 'mapping', 'title': 'Amount mapping', 'content': 'Definition',
        'source': {'origin': 'manual'}, 'scope': {'source_ids': ['A'], 'column_ids': ['orders.amount']},
        'payload': {'field_refs': ['orders.amount'], 'entries': [
            {'code': '1', 'label': 'One', 'evidence_ref': 'manual_review'}]}})
    published = knowledge.transition(original['asset_id'], 'publish')
    assert published['scope']['column_ids'] == ['col:sqlite:A:db.orders.amount']
    assert published['scope']['physical_associations'][0]['binding_generation'] == 1
    impact.propagate('A', [ChangeEvent('col:sqlite:A:db.orders.amount', 'col', 'removed', 'high')], 'sqlite://A.db')
    clone = knowledge.clone_candidate(original['asset_id'])
    knowledge.update_candidate(clone['asset_id'], {'scope': {'source_ids': ['B'], 'column_ids': ['orders.amount']}})
    restored = knowledge.transition(clone['asset_id'], 'publish')
    assert restored['scope']['source_ids'] == ['B']
    assert knowledge.get_asset(original['asset_id'])['status'] == 'outdated'
    with sqlite3.connect(metadata) as conn:
        assert conn.execute("SELECT source_id,status FROM dw_physical_associations WHERE asset_id=?",
                            (original['asset_id'],)).fetchall() == [('A', 'invalid')]
        assert conn.execute("SELECT source_id,status FROM dw_physical_associations WHERE asset_id=?",
                            (clone['asset_id'],)).fetchall() == [('B', 'active')]


def test_typed_filter_has_pinned_dependency_and_ignores_unrelated_source(metadata):
    from dataswarm.knowledge.engine.semantic import repository
    from dataswarm.knowledge.engine.semantic.model import ColumnMeta, DataSourceMeta, DatabaseMeta, MetadataSnapshot, TableMeta
    snapshot = MetadataSnapshot('snapshot-B', 'run-B', DataSourceMeta('B', 'sqlite', 'sqlite://B.db'),
        [DatabaseMeta('B', 'sqlite', 'db')], [TableMeta('B', 'sqlite', 'db', 'orders', columns=[
            ColumnMeta('B', 'sqlite', 'db', 'orders', 'amount', 'decimal', 'decimal', 1)])])
    repository.save_snapshot(snapshot, 'published')
    row = knowledge.create_candidate({'asset_type': 'rule', 'title': 'Positive amounts', 'content': 'Amount > 0',
        'source': {'origin': 'manual'}, 'scope': {'workspace_wide': True},
        'payload': {'mode': 'fixed_filter', 'field': 'orders.amount', 'operator': '>', 'value': 0,
                    'evidence_ref': 'manual_review'}})
    published = knowledge.transition(row['asset_id'], 'publish')
    assert published['scope']['physical_associations'][0]['source_id'] == 'B'
    source_changes.delete_source('A', 'ws', 'unrelated-delete')
    assert knowledge.get_asset(row['asset_id'])['status'] == 'published'
    source_changes.delete_source('B', 'ws', 'typed-delete')
    assert knowledge.get_asset(row['asset_id'])['status'] == 'outdated'


def test_snapshot_pointer_and_impact_use_one_external_transaction(metadata):
    from dataswarm.knowledge.engine.semantic import repository
    from dataswarm.knowledge.engine.semantic.model import DataSourceMeta, MetadataSnapshot
    definition, revision = metric('sales')
    snapshot = MetadataSnapshot('new-snapshot', 'run-A', DataSourceMeta('A', 'sqlite', 'sqlite://A.db'), [], [])
    event = ChangeEvent('col:sqlite:A:db.orders.amount', 'col', 'removed', 'high')
    conn = knowledge._connect()
    try:
        conn.execute('BEGIN IMMEDIATE')
        repository.save_snapshot(snapshot, 'published', enforce_generation=True, conn=conn)
        impact.propagate('A', [event], 'sqlite://A.db', conn=conn)
        conn.rollback()
    finally:
        conn.close()
    assert store.published_revision(definition) is not None
    assert repository.current_source('A')['current_snapshot_id'] == ''
    assert repository.latest_published_snapshot('A') is None
    with sqlite3.connect(metadata) as conn:
        assert conn.execute('SELECT COUNT(*) FROM dw_semantic_side_effect_tasks').fetchone()[0] == 0


def test_semantic_side_effects_retry_after_impact_without_delaying_recall(metadata, monkeypatch):
    from datetime import datetime, timedelta, timezone
    from dataswarm.knowledge.engine.semantic import side_effects
    definition, revision = metric('sales')
    source_changes.delete_source('A', 'ws', 'cleanup-assets')
    assert store.published_revision(definition) is None
    targets = []
    def clean(task, *_):
        targets.append(task['target'])
        if task['target'] == 'semantic_graph' and targets.count('semantic_graph') == 1:
            raise RuntimeError('graph offline')
    monkeypatch.setattr(side_effects, '_clean', clean)
    now = datetime.now(timezone.utc)
    first = side_effects.run_pending('ws', now=now)
    assert sum(item['status'] == 'retry' for item in first) == 1
    assert {'semantic_graph', 'semantic_vector'} <= set(targets)
    assert store.published_revision(definition) is None
    second = side_effects.run_pending('ws', now=now + timedelta(minutes=2))
    assert [item['status'] for item in second] == ['complete']


def test_both_metadata_dialects_include_recovery_and_impact_fields():
    import re
    ddl = Path(__file__).resolve().parents[3] / 'deploy/schema/ddl'
    for table, required in (
        ('dw_business_knowledge', {'lineage_id', 'version_no', 'supersedes_asset_id'}),
        ('dw_semantic_asset_impacts', {'workspace_id', 'asset_kind', 'asset_id', 'event_id', 'reason', 'created_at'}),
    ):
        columns = []
        for dialect in ('sqlite', 'mysql'):
            text = (ddl / f'{table}.ddl.{dialect}.sql').read_text(encoding='utf-8')
            columns.append(set(re.findall(r'^\s*[`"]([a-z_]+)[`"]', text, re.M)))
        assert columns[0] == columns[1] and required <= columns[0]


def test_outdated_metric_is_rejected_by_vector_graph_and_selected_detail(metadata, monkeypatch):
    from dataswarm.knowledge.engine.analysis import recall, context_pack, graph_expand
    from dataswarm.knowledge.engine.analysis.model import ContextPacks
    from dataswarm.knowledge.engine.metrics import embedding
    from types import SimpleNamespace

    definition, revision = metric('sales')
    impact.propagate('A', [ChangeEvent('col:sqlite:A:db.orders.amount', 'col', 'type_changed', 'high')], 'sqlite://A.db')
    monkeypatch.setattr(embedding, 'emb_available', lambda: True)
    monkeypatch.setattr(embedding, 'query_vectors', lambda _: SimpleNamespace(ok=True, vectors=((1.0,),)))
    monkeypatch.setattr(embedding, 'load_or_build', lambda **_: object())
    monkeypatch.setattr(embedding, 'rank', lambda *_: [('sales', .99, 0)])
    warnings = []
    assert recall._metric_vector_hits('Sales', 'ws', warnings) == []
    assert 'metric_not_published:sales' in warnings
    expansion = graph_expand.Expansion()
    graph_expand._add_metric_candidate(expansion, 'ws', 'sales', 'graph:stale')
    assert expansion.metrics == [] and expansion.dropped
    packs = ContextPacks()
    context_pack.fill_selected_metrics(packs, 'ws', ['sales'])
    assert packs.metrics_selected[0]['error']
    assert 'definition_ref' not in packs.metrics_selected[0]


def test_credentials_rotation_does_not_generate_physical_impact(metadata):
    definition, revision = metric('sales')
    assert impact.propagate('A', [ChangeEvent('source:A', 'source', 'credentials_rotated', 'info')], 'sqlite://A.db') == []
    assert store.published_revision(definition) is not None
    assert store.list_bindings(revision.revision_id)[0].verify_status == 'verified'


def test_new_revision_inherits_failed_binding_but_cannot_publish(metadata):
    from dataswarm.knowledge.engine.metrics import versioning
    from dataswarm.knowledge.engine.metrics.errors import DefinitionError
    definition, revision = metric('sales')
    impact.propagate('A', [ChangeEvent('col:sqlite:A:db.orders.amount', 'col', 'removed', 'high')], 'sqlite://A.db')
    created = versioning.create_revision('ws', 'sales', {'expression': 'SUM(amount)', 'expression_dialect': 'sqlite'},
                                         target_db_type='sqlite')
    assert created['revision'].revision_id != revision.revision_id
    assert created['binding'].verify_status == 'failed'
    with pytest.raises(DefinitionError, match='verified'):
        versioning.publish_release('ws', [created['revision'].revision_id])
    assert store.get_def(definition.metric_id).current_revision_id == revision.revision_id


def test_release_summary_preserves_manifest_and_unaffected_members(metadata):
    from dataswarm.knowledge.engine.metrics.model import Release
    from dataswarm.knowledge.service.v1.domains.metrics import _release_summary
    left, affected = metric('left')
    right, unaffected = metric('right', source='B')
    manifest = {'revision_ids': [affected.revision_id, unaffected.revision_id], 'audit': 'original'}
    release = Release('release', 'ws', status='published', revision_ids=(affected.revision_id, unaffected.revision_id),
                      manifest=manifest)
    store.create_release(release)
    source_changes.delete_source('A', 'ws', 'partial-release')
    summary = _release_summary(store.get_release('release'))
    assert summary['status'] == 'published' and summary['manifest'] == manifest
    assert summary['effective_member_count'] == summary['outdated_member_count'] == 1
    assert summary['availability_status'] == 'partially_outdated'
    assert store.published_revision(right) is not None


def test_rule_cannot_publish_if_metric_becomes_outdated_during_review(metadata, monkeypatch):
    from dataswarm.knowledge.engine.knowledge import publication
    metric('sales')
    row = knowledge.create_candidate({'asset_type': 'rule', 'title': 'Rule for sales', 'content': 'Sales definition',
                                      'source': {'origin': 'manual'}, 'scope': {'metric_keys': ['sales']}})
    original = publication.rule_metric_dependencies
    def dependencies(asset):
        result = original(asset)
        source_changes.delete_source('A', 'ws', 'delete-during-rule-review')
        return result
    monkeypatch.setattr(publication, 'rule_metric_dependencies', dependencies)
    with pytest.raises(ValueError, match='metric source changed'):
        knowledge.transition(row['asset_id'], 'publish')
    assert knowledge.get_asset(row['asset_id'])['status'] == 'candidate'
    assert knowledge.list_assets(status='published', asset_type='rule') == []
