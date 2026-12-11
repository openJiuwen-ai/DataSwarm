# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Metadata authority for candidate IDs immediately before new Agent material."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class Eligibility:
    eligible: bool
    view: Any = None
    reason: str = ''


def current_metric(metric: Any, revision: Any) -> Eligibility:
    """Check current published identity, never falling back to historical releases."""
    if metric is None or metric.status == 'archived':
        return Eligibility(False, reason='metric_unavailable')
    if revision is None or metric.current_revision_id != revision.revision_id:
        return Eligibility(False, reason='revision_not_current')
    if revision.status != 'published':
        return Eligibility(False, reason=f'revision_{revision.status}')
    return Eligibility(True, revision)


def resolve(workspace_id: str, kind: str, asset_id: str, *, source_ids: list[str] | None = None,
            versions: dict | None = None, revision_id: str = '') -> Eligibility:
    """Resolve current metadata; rejected candidates carry reasons without body text.

    Args:
        workspace_id: Authorized current workspace.
        kind: metric, term, mapping, rule or knowledge; examples keep their path.
        asset_id: Metric key, term ID or knowledge asset ID.
        source_ids: Current authorized source range.
        versions: Scope version facts for knowledge applicability.
        revision_id: Optional candidate revision to reject stale index identities.
    Returns:
        Eligibility with a current view only for accepted material.
    """
    from dataswarm.knowledge.engine.common import workspace_context

    if kind in {'metric', 'term'} and (workspace_context.current_workspace().workspace_id or 'default') != workspace_id:
        return Eligibility(False, reason='workspace_mismatch')
    if kind == 'metric':
        from ..metrics import store, semantic_link

        metric = store.get_def_by_key(workspace_id, asset_id)
        revision = store.get_revision(metric.current_revision_id) if metric and metric.current_revision_id else None
        result = current_metric(metric, revision)
        if not result.eligible:
            return result
        if revision_id and revision_id != revision.revision_id:
            return Eligibility(False, reason='revision_changed')
        if source_ids is not None:
            source_map = semantic_link.resolve_source_map(workspace_id)
            bindings = store.list_bindings(revision.revision_id)
            if not bindings or any(b.verify_status == 'failed' or source_map.get(b.datasource_ref) not in source_ids
                                   for b in bindings):
                return Eligibility(False, reason='metric_source_or_binding_unavailable')
        return result
    if kind == 'term':
        from ..glossary import db

        term = db.get_term(asset_id)
        if not term or term.get('status') != 'active':
            return Eligibility(False, reason='term_not_active')
        if source_ids is not None:
            scope = dict(term['scope'])
            pairs = [item for item in scope.get('physical_associations') or [] if item['source_id'] in source_ids]
            scope.update(source_ids=sorted({item['source_id'] for item in pairs}), physical_associations=pairs)
            for kind, key in (('table', 'table_ids'), ('column', 'column_ids')):
                scope[key] = sorted({item['target_id'] for item in pairs if item['target_kind'] == kind})
            term = {**term, 'scope': scope}
        return Eligibility(True, term)
    from ..knowledge import store
    from ..knowledge.selection import scope_reason
    from . import associations

    if store._workspace() != workspace_id:
        return Eligibility(False, reason='workspace_mismatch')
    asset = store.get_asset(asset_id, active_only=True)
    if not asset or asset['status'] != 'published':
        return Eligibility(False, reason='knowledge_not_published')
    if kind in {'mapping', 'rule'} and asset['asset_type'] != kind:
        return Eligibility(False, reason='asset_kind_mismatch')
    if asset['asset_type'] == 'example':
        return Eligibility(True, asset)
    if asset['asset_type'] == 'rule' and asset['scope'].get('metric_keys'):
        from ..metrics import store as metric_store

        for key in asset['scope']['metric_keys']:
            metric = metric_store.get_def_by_key(workspace_id, key)
            revision = metric_store.get_revision(metric.current_revision_id) if metric and metric.current_revision_id else None
            if revision is not None and revision.status == 'outdated':
                return Eligibility(False, reason='upstream_metric_outdated')
    conn = store._connect()
    try:
        invalid = store._fetch_one_dict(conn, "SELECT association_id FROM dw_physical_associations "
                                       "WHERE workspace_id=? AND asset_kind='knowledge' AND asset_id=? "
                                       "AND status='invalid'", (workspace_id, asset_id))
        declared_physical = any(asset['scope'].get(key) for key in ('physical_associations', 'column_ids', 'table_ids'))
        if invalid and declared_physical and asset['asset_type'] in {'mapping', 'rule'}:
            return Eligibility(False, reason='physical_dependency_invalid')
        original_scope = asset['scope']
        asset['scope'] = associations.active_scope(conn, workspace_id, 'knowledge', asset_id, original_scope)
        if declared_physical:
            active_targets = {(item['source_id'], item['target_kind'], item['target_id'])
                              for item in asset['scope'].get('physical_associations') or []}
            required = {(item['source_id'], item['target_kind'], item['target_id'])
                        for item in original_scope.get('physical_associations') or []}
            if not active_targets or not required.issubset(active_targets):
                return Eligibility(False, reason='physical_dependency_unavailable')
    finally:
        conn.close()
    reason = scope_reason(asset['scope'], {'source_ids': source_ids or [], 'semantic_versions': versions or {},
                                          'release_id': (versions or {}).get('release_id')}, set())
    return Eligibility(False, reason=reason) if reason else Eligibility(True, asset)


def recheck_packs(workspace_id: str, packs: dict, *, source_ids: list[str] | None = None) -> list[dict]:
    """Refresh newly assembled material once; never rewrite an in-flight dialogue.

    Returns:
        Rejected identities and reasons only, suitable for retrieval trace.
    """
    rejected = []
    versions = packs.get('semantic_versions') or {}
    for key, kind, id_field in (('metrics_candidates', 'metric', 'metric_key'),
                                ('metrics_selected', 'metric', 'metric_key'), ('glossary', 'term', 'term_id'),
                                ('knowledge_assets', 'knowledge', 'asset_id'), ('knowledge_rules', 'rule', 'asset_id')):
        retained = []
        for candidate in packs.get(key) or []:
            asset_id = candidate.get(id_field)
            if not asset_id:
                continue
            # Existing examples retain their separate plan-selection contract.
            if candidate.get('asset_type') == 'example':
                retained.append(candidate)
                continue
            result = resolve(workspace_id, kind, asset_id, versions=versions,
                             source_ids=source_ids if kind == 'term' else None,
                             revision_id=candidate.get('revision_id') or '')
            if not result.eligible:
                rejected.append({'kind': kind, 'id': asset_id, 'reason': result.reason})
                continue
            if kind == 'metric':
                revision = result.view
                candidate = {**candidate, 'revision_id': revision.revision_id,
                             'display_name': revision.display_name or asset_id}
                if key == 'metrics_candidates':
                    candidate['definition'] = revision.definition_payload()
            elif kind == 'term':
                term = result.view
                from ..glossary.recall import human_qualified_name

                columns = term['scope'].get('column_ids') or []
                candidate = {**candidate, 'name': term['name'], 'definition': term['definition'],
                             'synonyms': term.get('synonyms_list') or [],
                             'qualified_name': human_qualified_name(columns[0]) if columns else ''}
                # Physical hints from older matches must not outlive their association.
                candidate['source'] = {name: term['scope'].get(name) or []
                                       for name in ('source_ids', 'table_ids', 'column_ids')}
            else:
                from ..knowledge.selection import asset_view

                candidate = asset_view(result.view)
            if source_ids and kind in {'knowledge', 'rule'}:
                scope = candidate.get('scope') or {}
                if scope.get('source_ids') and not set(source_ids).intersection(scope['source_ids']):
                    rejected.append({'kind': kind, 'id': asset_id, 'reason': 'source_scope_mismatch'})
                    continue
            retained.append(candidate)
        if key in packs:
            packs[key] = retained
    return rejected
