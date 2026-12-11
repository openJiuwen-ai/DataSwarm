# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""M1 评测底座：fixture schema、元库准备、共享 YAML 加载。

设计文档：``docs/knowledge-schema-remediation-plan.md`` §2.1。
供用例按文件分工并行编写时共用同一套数据与环境契约（禁止各写各的 seed）。

约定：
- 元库：``JIUWENSWARM_ORCH_DB`` 指向 tmp SQLite + ``ensure_system_schema``；
- 源库：db_a / db_b / db_clone 三个 SQLite 文件（db_ref 形如 ``sqlite://<path>``）；
- 标注集与问题集：同目录下 ``knowledge_pairs.yaml`` / ``ambiguous_questions.yaml`` /
  ``control_questions.yaml``（AmbiQT 式构造，调研 §7.1）。
"""
from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

import yaml

FIXTURE_DIR = Path(__file__).resolve().parent
WORKSPACE = "ws-test"

#: 源库构造：库 → 表 → 列定义 + 行（按列顺序）。
SOURCE_SCHEMAS: dict[str, dict[str, dict[str, Any]]] = {
    "db_a": {
        "orders": {
            "columns": {
                "id": "INTEGER", "user_id": "TEXT", "amount": "REAL",
                "net_amount": "REAL", "status": "TEXT", "created_at": "TEXT",
            },
            "rows": [
                (1, "C0001", 100.0, 90.0, "待支付", "2026-01-01"),
                (2, "C0002", 200.0, 180.0, "已完成", "2026-01-02"),
                (3, "C0003", 50.0, 45.0, "待支付", "2026-01-03"),
                (4, "C0004", 300.0, 270.0, "已完成", "2026-01-04"),
            ],
        },
        "approvals": {
            "columns": {"id": "INTEGER", "order_id": "INTEGER", "status": "TEXT", "approver": "TEXT"},
            "rows": [(1, 1, "通过", "张三"), (2, 2, "驳回", "李四"), (3, 3, "通过", "王五")],
        },
        "crm": {
            "columns": {"id": "INTEGER", "customer_no": "TEXT", "name": "TEXT"},
            "rows": [(1, "C0001", "张三"), (2, "C0002", "李四"), (3, "C0003", "王五")],
        },
        "sales": {
            "columns": {"id": "INTEGER", "region": "TEXT", "amount": "REAL", "region_amount": "REAL"},
            "rows": [(1, "华东", 500.0, 300.0), (2, "华北", 400.0, 200.0), (3, "华南", 300.0, 150.0)],
        },
    },
    "db_b": {
        "orders": {
            "columns": {
                "id": "INTEGER", "user_id": "TEXT", "amount": "REAL",
                "status": "TEXT", "created_at": "TEXT",
            },
            "rows": [
                (1, "U001", 120.0, "待发货", "2026-02-01"),
                (2, "U002", 80.0, "已签收", "2026-02-02"),
                (3, "U003", 60.0, "待发货", "2026-02-03"),
            ],
        },
    },
    "db_clone": {
        # AmbiQT 式克隆：order_hdr 与 orders 同名列、近似语义（制造必然歧义）
        "order_hdr": {
            "columns": {
                "id": "INTEGER", "user_id": "TEXT", "amount": "REAL",
                "net_amount": "REAL", "status": "TEXT", "created_at": "TEXT",
            },
            "rows": [
                (1, "C0001", 100.0, 90.0, "待支付", "2026-03-01"),
                (2, "C0002", 200.0, 180.0, "已完成", "2026-03-02"),
            ],
        },
    },
}


def prepare_metadata_db(monkeypatch, tmp_path: Path) -> Path:
    """准备 tmp 元库（跑真 DDL）并打桩 workspace。

    Args:
        monkeypatch: pytest monkeypatch fixture。
        tmp_path: pytest tmp_path fixture。

    Returns:
        元库 SQLite 文件路径。
    """
    repo_root = Path(__file__).resolve().parents[4]
    db_path = tmp_path / "knowledge.db"
    monkeypatch.setenv("JIUWENSWARM_ORCH_DB", f"sqlite://{db_path}")
    monkeypatch.setenv("JIUWENSWARM_DEPLOY_SCHEMA_DIR", str(repo_root / "deploy" / "schema"))

    from dataswarm.knowledge.engine.common.schema.ensure import ensure_system_schema

    ensure_system_schema(f"sqlite://{db_path}")
    from dataswarm.knowledge.engine.common import workspace_context

    context = workspace_context.WorkspaceContext(WORKSPACE, WORKSPACE, "", f"sqlite://{db_path}")
    monkeypatch.setattr(workspace_context, "current_workspace", lambda: context)
    with sqlite3.connect(db_path) as conn:
        for source_id in SOURCE_SCHEMAS:
            conn.execute("INSERT INTO dw_datasources "
                         "(source_id,workspace_id,physical_key,source_type,config,db_ref,created_at,updated_at) "
                         "VALUES (?,?,?,?,?,?,?,?)",
                         (source_id, WORKSPACE, f"fixture:{source_id}", "sqlite", "{}",
                          f"sqlite://{tmp_path / (source_id + '.sqlite')}", "now", "now"))

    from dataswarm.knowledge.engine.glossary import db as glossary_db
    from dataswarm.knowledge.engine.glossary import sync as glossary_sync
    from dataswarm.knowledge.engine.knowledge import store

    monkeypatch.setattr(store, "_workspace", lambda: WORKSPACE)
    glossary_db._ensured_refs.clear()
    store._ensured_refs.clear()  # 进程内 ref 缓存跨测试隔离（与 glossary 同惯例）
    glossary_sync._reset_for_tests()
    return db_path


def seed_source_dbs(tmp_path: Path) -> dict[str, str]:
    """创建 db_a / db_b / db_clone 源库并灌入 fixture 数据。

    Returns:
        库名 → db_ref（``sqlite://<path>``）映射。
    """
    refs: dict[str, str] = {}
    for db_key, tables in SOURCE_SCHEMAS.items():
        db_path = tmp_path / f"{db_key}.sqlite"
        _create_source_db(db_path, tables)
        refs[db_key] = f"sqlite://{db_path}"
    return refs


def _create_source_db(path: Path, tables: dict[str, dict[str, Any]]) -> None:
    conn = sqlite3.connect(path)
    try:
        for table, spec in tables.items():
            columns: dict[str, str] = spec["columns"]
            col_defs = ", ".join(f'"{name}" {ctype}' for name, ctype in columns.items())
            conn.execute(f'CREATE TABLE IF NOT EXISTS "{table}" ({col_defs})')
            rows = spec.get("rows") or []
            if rows:
                col_names = ", ".join(f'"{name}"' for name in columns)
                placeholders = ", ".join("?" for _ in columns)
                conn.executemany(
                    f'INSERT INTO "{table}" ({col_names}) VALUES ({placeholders})', rows)
        conn.commit()
    finally:
        conn.close()


def seed_terms(terms: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """通过 glossary 权威库预置术语（name/definition/synonyms/...）。"""
    from dataswarm.knowledge.engine.glossary import db as glossary_db
    from dataswarm.knowledge.engine.common.meta_db import _connect, _exec, _fetch_one_dict

    conn = _connect()
    try:
        for term in terms:
            for source_id in (term.get("scope") or {}).get("source_ids") or []:
                if _fetch_one_dict(conn, "SELECT source_id FROM dw_datasources WHERE source_id=?", (source_id,)):
                    continue
                _exec(conn, "INSERT INTO dw_datasources "
                      "(source_id,workspace_id,physical_key,source_type,config,db_ref,created_at,updated_at) "
                      "VALUES (?,?,?,?,?,?,?,?)",
                      (source_id, WORKSPACE, f"fixture:{source_id}", "sqlite", "{}", "", "now", "now"))
        conn.commit()
    finally:
        conn.close()

    return [glossary_db.create_term(dict(term)) for term in terms]


def seed_candidate(data: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
    """通过 knowledge store 预置知识候选（scope/source 原样透传）。"""
    payload: dict[str, Any] = dict(data or {})
    payload.update(kwargs)
    from dataswarm.knowledge.engine.knowledge import store
    from dataswarm.knowledge.engine.common.meta_db import _connect, _exec, _fetch_one_dict

    conn = _connect()
    try:
        for source_id in (payload.get("scope") or {}).get("source_ids") or []:
            if _fetch_one_dict(conn, "SELECT source_id FROM dw_datasources WHERE source_id=?", (source_id,)):
                continue
            _exec(conn, "INSERT INTO dw_datasources "
                  "(source_id,workspace_id,physical_key,source_type,config,db_ref,created_at,updated_at) "
                  "VALUES (?,?,?,?,?,?,?,?)",
                  (source_id, WORKSPACE, f"fixture:{source_id}", "sqlite", "{}", "", "now", "now"))
        conn.commit()
    finally:
        conn.close()

    return store.create_candidate(payload)


def seed_document(
    *,
    text: str,
    evidence: list[dict[str, Any]] | None = None,
    name: str = "fixture.md",
    sha256: str = "hash",
    source_id: str = "",
) -> dict[str, Any]:
    """预置一份已解析的文档版本（走 ``documents._persist_document`` 真实落库路径）。

    文档通道消歧用例的共享文档种子：evidence 缺省为整段文本一条；显式传入时每条
    可含 ``text``（引句）与可选 ``start/end``（缺省经 ``_locate_quote`` 在原文定位），
    引句必须能在原文中命中（与抽取链的证据锚定契约一致）。

    Returns:
        第一段证据的 source 契约（document_id / document_version_id / evidence_id /
        evidence_span / evidence_quote），可直接并入候选 ``source``。
    """
    import uuid

    from dataswarm.knowledge.engine.knowledge.documents import _locate_quote, _persist_document

    version_id = f"dv-{uuid.uuid4().hex[:12]}"
    document_id = f"doc-{uuid.uuid4().hex[:12]}"
    entries: list[dict[str, Any]] = []
    for raw in evidence or [{"text": text}]:
        quote = str(raw.get("text") or text)
        start, end = raw.get("start"), raw.get("end")
        if start is None or end is None:
            start, end = _locate_quote(text, quote)
        entries.append(
            {"evidence_id": f"ev-{uuid.uuid4().hex[:8]}", "start": start, "end": end, "text": text[start:end]}
        )
    document = {
        "document_id": document_id,
        "version_id": version_id,
        "text": text,
        "evidence": entries,
        "source": {"source_id": source_id, "name": name, "sha256": sha256},
        "metadata": {},
        "quality": {},
    }
    _persist_document(document)
    first = entries[0]
    return {
        "document_id": document_id,
        "document_version_id": version_id,
        "evidence_id": first["evidence_id"],
        "evidence_span": {"start": first["start"], "end": first["end"]},
        "evidence_quote": first["text"],
    }


def load_pairs() -> list[dict[str, Any]]:
    """加载标注集（同义/镜像/异义/上下位/矛盾五类对）。"""
    return _load_yaml("knowledge_pairs.yaml")["pairs"]


def load_ambiguous_questions() -> list[dict[str, Any]]:
    """加载 AmbiQT 式歧义问题集（歧义组）。"""
    return _load_yaml("ambiguous_questions.yaml")["questions"]


def load_control_questions() -> list[dict[str, Any]]:
    """加载对照组问题集（显式域/单诉求/多诉求）。"""
    return _load_yaml("control_questions.yaml")["questions"]


def _load_yaml(name: str) -> dict[str, Any]:
    return yaml.safe_load((FIXTURE_DIR / name).read_text(encoding="utf-8")) or {}
