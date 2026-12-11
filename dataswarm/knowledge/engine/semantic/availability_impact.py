# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Transactional publication eligibility after a dangerous physical event."""
from __future__ import annotations

import hashlib
import json
from typing import Any

from dataswarm.knowledge.engine.common import timeutil
from dataswarm.knowledge.engine.common.meta_db import _exec, _fetch_dicts

from .fingerprint import ChangeEvent


def apply(conn: Any, workspace_id: str, source_id: str, event: ChangeEvent,
          affected_revisions: set[str], parsed: dict | None) -> list[dict]:
    """Expire current revisions and published knowledge in the caller's transaction.

    Historical definitions and association rows remain unchanged except for the
    invalid status of targets that actually matched this event.
    """
    from .impact import _save_alert

    current = _fetch_dicts(conn, "SELECT d.metric_id,d.metric_key,r.revision_id,r.status,r.dependencies_json "
                          "FROM dw_metric_defs d JOIN dw_metric_revisions r "
                          "ON r.revision_id=d.current_revision_id WHERE d.workspace_id=?", (workspace_id,))
    reasons = {row['metric_key']: 'physical_dependency_invalid' for row in current
               if row['revision_id'] in affected_revisions and row['status'] in {'published', 'outdated'}}
    changed = True
    while changed:
        changed = False
        for row in current:
            if row['status'] not in {'published', 'outdated'} or row['metric_key'] in reasons:
                continue
            if set(json.loads(row['dependencies_json'] or '[]')).intersection(reasons):
                reasons[row['metric_key']] = 'upstream_metric_outdated'
                changed = True
    alerts = []
    for row in current:
        reason = reasons.get(row['metric_key'])
        if not reason or row['status'] != 'published':
            continue
        _exec(conn, "UPDATE dw_metric_revisions SET status='outdated' WHERE revision_id=? AND status='published'",
              (row['revision_id'],))
        identity = hashlib.sha256(f"{workspace_id}|{row['revision_id']}|{event.event_key}".encode('utf-8')).hexdigest()
        _exec(conn, "INSERT INTO dw_semantic_asset_impacts "
              "(impact_id,workspace_id,asset_kind,asset_id,event_id,source_id,reason,created_at) "
              "VALUES (?,?,'metric_revision',?,?,?,?,?)",
              (identity, workspace_id, row['revision_id'], event.event_key, source_id, reason, timeutil.now_iso()))
        alerts.append(_save_alert(source_id, event, row['metric_id'], reason, conn=conn))

    rows = _fetch_dicts(conn, "SELECT * FROM dw_business_knowledge WHERE workspace_id=? "
                       "AND asset_type IN ('mapping','rule') AND status='published'", (workspace_id,))
    knowledge_changed = False
    for row in rows:
        scope = json.loads(row['scope_json'] or '{}')
        payload = json.loads(row['payload_json'] or '{}')
        physical = _scope_matches(scope, payload, source_id, event.object_id, parsed)
        # An invalid association is also authoritative for legacy/pinned targets.
        invalid = _fetch_dicts(conn, "SELECT association_id FROM dw_physical_associations "
                              "WHERE workspace_id=? AND asset_kind='knowledge' AND asset_id=? "
                              "AND invalid_event_id=?", (workspace_id, row['asset_id'], event.event_key))
        indirect = row['asset_type'] == 'rule' and bool(set(scope.get('metric_keys') or []).intersection(reasons))
        declared_physical = any(scope.get(key) for key in ('physical_associations', 'column_ids', 'table_ids')) or bool(
            payload.get('field_refs') or payload.get('field'))
        if not (physical or invalid and declared_physical or indirect):
            continue
        reason = 'upstream_metric_outdated' if indirect else 'physical_dependency_invalid'
        validation = json.loads(row['validation_json'] or '{}')
        now = timeutil.now_iso()
        detail = {'reason': reason, 'event_id': event.event_key, 'source_id': source_id,
                  'object_id': event.object_id, 'outdated_at': now}
        validation['outdated'] = detail
        _exec(conn, "UPDATE dw_business_knowledge SET status='outdated',validation_json=?,"
              "revision=revision+1,updated_at=? WHERE workspace_id=? AND asset_id=? AND status='published'",
              (json.dumps(validation, ensure_ascii=False), now, workspace_id, row['asset_id']))
        from ..knowledge.store import record_event

        record_event(row['asset_id'], 'outdated', 'physical-impact', detail, conn=conn)
        knowledge_changed = True
    if alerts or knowledge_changed:
        from . import repository
        from dataswarm.knowledge.engine.common.meta_db import _fetch_one_dict

        change = _fetch_one_dict(conn, "SELECT operation_id,run_id FROM dw_semantic_change_events WHERE event_id=?",
                                (event.event_key,)) or {}
        operation = change.get("operation_id") or change.get("run_id") or event.event_key
        for target in ("semantic_graph", "semantic_vector"):
            repository.create_side_effect_task(event.event_key, operation, source_id, target, conn=conn)
    return alerts


def _scope_matches(scope: dict, payload: dict, source_id: str, object_id: str, parsed: dict | None) -> bool:
    explicit = scope.get('physical_associations') or []
    sources = set(scope.get('source_ids') or []) | {str(item['source_id']) for item in explicit}
    if sources and source_id not in sources:
        return False
    targets = [str(item['target_id']) for item in explicit if item['source_id'] == source_id]
    if not explicit:
        targets.extend(str(value) for key in ('column_ids', 'table_ids') for value in scope.get(key) or [])
    targets.extend(payload.get('field_refs') or ([payload['field']] if payload.get('field') else []))
    if parsed is None:
        # Provenance alone is not a physical dependency for a logical rule.
        return bool(targets)
    if not targets:
        return False
    # Legacy multi-source flat scopes cannot attribute their fields to A or B.
    if not explicit and len(sources) > 1:
        return True
    aliases = {object_id, parsed['fqn'], parsed['table']}
    if parsed.get('column'):
        aliases = {object_id, *(f"{table}.{parsed['column']}" for table in (parsed['fqn'], parsed['table']))}
    for value in targets:
        logical = value.split(':', 3)[-1] if value.startswith(('col:', 'tbl:', 'view:')) else value
        if value in aliases or logical in aliases:
            return True
        if not parsed.get('column') and any(logical.startswith(f'{table}.') for table in aliases):
            return True
        # A declared table includes all of its columns.
        if parsed.get('column') and logical in {parsed['fqn'], parsed['table']}:
            return True
    return False
