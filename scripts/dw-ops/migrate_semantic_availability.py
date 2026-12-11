#!/usr/bin/env python3
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Explicit, idempotent knowledge lineage migration for SQLite/MySQL metadata."""
from __future__ import annotations

import argparse
import json
import sys
import uuid

from dataswarm.knowledge.engine.access import db_connector
from dataswarm.knowledge.engine.common.meta_db import _exec, _fetch_dicts
from dataswarm.knowledge.engine.common import timeutil


def migrate(db_ref: str) -> dict:
    """Add lineage identity and expire legacy mappings lacking physical targets.

    Args:
        db_ref: Explicit metadata database; no default workspace is migrated.
    Returns:
        Counts of added columns and targetless mappings marked outdated.
    """
    from dataswarm.knowledge.engine.common.schema.ensure import ensure_system_schema

    ensure_system_schema(db_ref)
    sqlite = db_connector.parse_db_ref(db_ref)['type'] == 'sqlite'
    conn, _ = db_connector._acquire(db_ref, read_only=False)
    try:
        rows = _fetch_dicts(conn, 'PRAGMA table_info(dw_business_knowledge)' if sqlite
                            else 'SHOW COLUMNS FROM dw_business_knowledge')
        names = {row['name'] if sqlite else row['Field'] for row in rows}
        added = 0
        for name, datatype in (('lineage_id', "TEXT" if sqlite else "VARCHAR(64)"),
                               ('version_no', 'INTEGER' if sqlite else 'INT'),
                               ('supersedes_asset_id', "TEXT" if sqlite else "VARCHAR(64)")):
            if name not in names:
                default = '1' if name == 'version_no' else "''"
                _exec(conn, f'ALTER TABLE dw_business_knowledge ADD COLUMN {name} {datatype} NOT NULL DEFAULT {default}')
                added += 1
        _exec(conn, "UPDATE dw_business_knowledge SET lineage_id=asset_id WHERE lineage_id=''")
        outdated = 0
        for row in _fetch_dicts(conn, "SELECT * FROM dw_business_knowledge WHERE asset_type='mapping' AND status='published'"):
            scope = json.loads(row['scope_json'] or '{}')
            targets = scope.get('table_ids') or scope.get('column_ids') or [
                item for item in scope.get('physical_associations') or [] if item.get('target_kind') in {'table', 'column'}]
            if targets:
                continue
            now = timeutil.now_iso()
            detail = {'reason': 'mapping_physical_targets_missing', 'event_id': 'semantic-availability-migration',
                      'outdated_at': now}
            validation = json.loads(row['validation_json'] or '{}')
            validation['outdated'] = detail
            _exec(conn, "UPDATE dw_business_knowledge SET status='outdated',validation_json=?,updated_at=?,"
                  "revision=revision+1 WHERE asset_id=? AND workspace_id=? AND status='published'",
                  (json.dumps(validation, ensure_ascii=False), now, row['asset_id'], row['workspace_id']))
            _exec(conn, "INSERT INTO dw_knowledge_events "
                  "(event_id,workspace_id,asset_id,action,actor,payload_json,created_at) VALUES (?,?,?,?,?,?,?)",
                  (f"ke_{uuid.uuid4().hex}", row['workspace_id'], row['asset_id'], 'outdated',
                   'semantic-availability-migration', json.dumps(detail, ensure_ascii=False), now))
            outdated += 1
        conn.commit()
        return {'columns_added': added, 'mappings_outdated': outdated}
    except Exception:
        conn.rollback()
        raise
    finally:
        db_connector._release(conn)


if __name__ == '__main__':
    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db-ref', required=True)
    args = parser.parse_args()
    print(json.dumps(migrate(args.db_ref), ensure_ascii=False))
