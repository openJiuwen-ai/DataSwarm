# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""M2 T1 契约：dw_ontology_terms.scope_json 结构 / 写入通道 / 幂等补列。

覆盖（方案 §3.2 第 1 条）：
- fresh DB 建表后 scope_json 列存在且默认 '{}'；
- 旧 schema（无 scope_json）经 ensure 迁移后补列、存量行回填 '{}'；
- create_term 接受可选 scope，get_term/list_terms 返回解析后的 scope 与原始 scope_json；
- update_term_scope 的并集去重语义（T3 发布投影消费）。
"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from dataswarm.knowledge.engine.glossary import db as glossary_db
from dataswarm.knowledge.engine.common.schema.ensure import ensure_system_schema

_REPO_DEPLOY_SCHEMA = Path(__file__).resolve().parents[3] / "deploy" / "schema"

#: M2 之前的 dw_ontology_terms（无 scope_json），用于模拟存量库。
_LEGACY_DDL = """
CREATE TABLE "dw_ontology_terms" (
  "term_id" TEXT PRIMARY KEY,
  "name" TEXT NOT NULL,
  "definition" TEXT NOT NULL,
  "synonyms" TEXT NOT NULL DEFAULT '[]',
  "status" TEXT NOT NULL DEFAULT 'active',
  "owner" TEXT NOT NULL DEFAULT '',
  "source" TEXT NOT NULL DEFAULT 'manual',
  "tags" TEXT NOT NULL DEFAULT '',
  "fingerprint" TEXT NOT NULL DEFAULT '',
  "created_at" TEXT NOT NULL,
  "updated_at" TEXT NOT NULL
);
"""

_SCOPE = {
    "source_ids": ["db_a"],
    "table_ids": ["orders"],
    "column_ids": ["orders.status"],
}


@pytest.fixture()
def term_db(monkeypatch, tmp_path):
    db_path = tmp_path / "glossary_scope.db"
    monkeypatch.setenv("JIUWENSWARM_ORCH_DB", f"sqlite://{db_path}")
    monkeypatch.setenv("JIUWENSWARM_DEPLOY_SCHEMA_DIR", str(_REPO_DEPLOY_SCHEMA))
    ensure_system_schema(f"sqlite://{db_path}")
    glossary_db._ensured_refs.clear()  # 进程内 ref 缓存跨测试隔离
    # 多源物理关联：scope 的 source_ids 须匹配已注册源才能 roundtrip
    with sqlite3.connect(db_path) as conn:
        for sid in ("db_a", "db_b", "db_c"):
            conn.execute(
                "INSERT INTO dw_datasources (source_id,workspace_id,physical_key,source_type,config,"
                "db_ref,engine,enabled,config_version,created_at,updated_at)"
                " VALUES (?,?,?,'sqlite','{}',?,'sqlalchemy',1,1,'now','now')",
                (sid, "default", sid, f"sqlite:///{sid}.db"))
    return db_path


def _columns(db_path: Path) -> dict[str, str | None]:
    conn = sqlite3.connect(db_path)
    try:
        rows = conn.execute("PRAGMA table_info(dw_ontology_terms)").fetchall()
    finally:
        conn.close()
    return {row[1]: row[4] for row in rows}  # name → dflt_value


def test_fresh_schema_has_scope_json_default(term_db):
    columns = _columns(term_db)
    assert "scope_json" in columns
    assert columns["scope_json"] == "'{}'"


def test_legacy_schema_migration_adds_scope_json_and_backfills(monkeypatch, tmp_path):
    db_path = tmp_path / "legacy_glossary.db"
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(_LEGACY_DDL)
        conn.execute(
            """INSERT INTO dw_ontology_terms
               (term_id,name,definition,synonyms,status,owner,source,tags,fingerprint,
                created_at,updated_at)
               VALUES (?,?,?,'[]','active','','manual','','','2026-01-01T00:00:00','2026-01-01T00:00:00')""",
            ("term_legacy", "存量术语", "迁移前写入的词条"),
        )
        conn.commit()
    finally:
        conn.close()

    monkeypatch.setenv("JIUWENSWARM_ORCH_DB", f"sqlite://{db_path}")
    monkeypatch.setenv("JIUWENSWARM_DEPLOY_SCHEMA_DIR", str(_REPO_DEPLOY_SCHEMA))
    glossary_db._ensured_refs.clear()

    # 首次访问触发 ensure → 幂等补列（存量行 scope_json 回填 '{}'）
    legacy = glossary_db.get_term("term_legacy")
    assert legacy is not None
    assert legacy["scope_json"] == "{}"
    assert legacy["scope"] == {}
    assert "scope_json" in _columns(db_path)

    # 迁移后新写入通道可用
    created = glossary_db.create_term(
        {"name": "新术语", "definition": "迁移后写入", "scope": {"table_ids": ["orders"]}}
    )
    assert created["scope"] == {"table_ids": ["orders"]}


def test_legacy_schema_create_first_triggers_migration(monkeypatch, tmp_path):
    """存量库首次操作是 create_term 时也必须先补列（不能依赖 get/list 触发）。"""
    db_path = tmp_path / "legacy_create_first.db"
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(_LEGACY_DDL)
        conn.commit()
    finally:
        conn.close()

    monkeypatch.setenv("JIUWENSWARM_ORCH_DB", f"sqlite://{db_path}")
    monkeypatch.setenv("JIUWENSWARM_DEPLOY_SCHEMA_DIR", str(_REPO_DEPLOY_SCHEMA))
    glossary_db._ensured_refs.clear()
    # 多源：scope 解析需 dw_datasources 源注册（legacy DDL 只建了术语表），ensure 补全后再注册
    ensure_system_schema(f"sqlite://{db_path}")
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "INSERT INTO dw_datasources (source_id,workspace_id,physical_key,source_type,config,"
            "db_ref,engine,enabled,config_version,created_at,updated_at)"
            " VALUES ('db_a','default','db_a','sqlite','{}','sqlite:///db_a.db','sqlalchemy',1,1,'now','now')")

    created = glossary_db.create_term(
        {"name": "首次写入", "definition": "存量库直接 create", "scope": {"source_ids": ["db_a"]}}
    )
    assert created["scope"]["source_ids"] == ["db_a"]
    assert "scope_json" in _columns(db_path)


def test_create_get_list_scope_roundtrip(term_db):
    created = glossary_db.create_term(
        {"name": "订单状态", "definition": "订单在交易流程中的状态", "scope": _SCOPE}
    )
    # 多源：scope 为物理关联活性视图——逻辑字段从 physical_associations 推导，
    # 并附带 physical_associations 字段（active_scope 反向推导结果）
    assert {k: created["scope"][k] for k in ("source_ids", "table_ids", "column_ids")} == _SCOPE
    assert created["scope"]["physical_associations"]
    assert {k: json.loads(created["scope_json"])[k] for k in ("source_ids", "table_ids", "column_ids")} == _SCOPE

    fetched = glossary_db.get_term(created["term_id"])
    assert fetched is not None
    assert {k: fetched["scope"][k] for k in ("source_ids", "table_ids", "column_ids")} == _SCOPE
    assert fetched["scope"]["physical_associations"]

    listed = {term["term_id"]: term for term in glossary_db.list_terms()}
    assert {k: listed[created["term_id"]]["scope"][k] for k in ("source_ids", "table_ids", "column_ids")} == _SCOPE

    # 不传 scope 的存量调用方拿到空 scope（默认 '{}'）
    plain = glossary_db.create_term({"name": "无来源术语", "definition": "定义"})
    assert plain["scope"] == {}
    assert plain["scope_json"] == "{}"


def test_update_term_scope_unions_and_dedupes(term_db):
    created = glossary_db.create_term(
        {"name": "订单状态", "definition": "订单在交易流程中的状态", "scope": _SCOPE}
    )

    updated = glossary_db.update_term_scope(
        created["term_id"],
        {
            # 单源：table/column 明确归属该源，union 才能完整 roundtrip
            # （多源 source_ids 不编码 table→source 归属，_targets 只记 source 级）
            "source_ids": ["db_a"],
            "table_ids": ["orders", "approvals"],
            "column_ids": ["orders.status", "orders.amount"],
        },
    )
    assert updated is not None
    assert updated["scope"]["source_ids"] == ["db_a"]  # 并集去重
    # active_scope 反向推导时排序（确定性），故 table/column 按字母序返回
    assert updated["scope"]["table_ids"] == ["approvals", "orders"]
    assert updated["scope"]["column_ids"] == ["orders.amount", "orders.status"]
    # 只动 scope：定义/别名/指纹不变
    assert updated["definition"] == created["definition"]
    assert updated["synonyms_list"] == created["synonyms_list"]
    assert updated["fingerprint"] == created["fingerprint"]

    replaced = glossary_db.update_term_scope(
        created["term_id"], {"source_ids": ["db_c"]}, union=False
    )
    assert replaced is not None
    assert replaced["scope"]["source_ids"] == ["db_c"]  # 整体替换：旧关联失效，只留新源

    assert glossary_db.update_term_scope("term_missing", {"source_ids": ["db_a"]}) is None
