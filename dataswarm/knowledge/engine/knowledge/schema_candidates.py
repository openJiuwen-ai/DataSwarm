# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Zero-LLM schema-driven candidate derivation.

从业务库表/列结构零 LLM 派生术语候选，进入 ``dw_business_knowledge``
候选区等待人工评审——解决知识库冷启动：没有文档可蒸馏时，schema 本身
就是第一候选来源。

指标候选派生于 2026-11-02 关闭（指标建模统一走指标系统，抽取链只产术语/
规则/映射/示例），数值列不再生成候选。

设计纪律：
- 纯规则、零 LLM、零网络副作用（除读 schema 反射外）
- 产出统一 ``origin='schema_auto'`` + 低置信（0.4），只进候选区，
  发布走 publish 评审流（candidate 可直接发布，人工审一次）与权威对齐（glossary / OSSIE）
- 幂等：同 (表, 列, 类型) 指纹重复派生不重建候选
- 保守：宁缺勿滥——技术列（id/key/code/hash 等）与主键列不产生候选
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from typing import Any

from . import store

# ── 规则表 ────────────────────────────────────────────────────────────────────

# 物理类型名 → 逻辑类型的归一表在 dialect_registry（接入扩展批次 0-B1）。
# 原实现在本模块硬编码 MySQL/Doris 口味的类型名集合，PG 报
# character varying / int4 / timestamptz
# 全都落不进去——不报错，而是静默漏派生整库候选。

# 时间维度词（timestamp 类刻意不收，粒度过细）
_TIME_RE = re.compile(r"(_dt|_ds|_date|_day|_month|_year|_week)$|^(dt|ds)$|(^|_)date($|_)", re.IGNORECASE)
# 技术列排除：主键/外键/编码/哈希/标记/链接等不产生业务术语候选
_TECH_RE = re.compile(
    r"(_id|_key|_code|_hash|_uuid|_guid|_flag|_url|_token|_no)$|^(id|is_|has_)",
    re.IGNORECASE,
)

_TERM_PER_TABLE_CAP = 20

# L1 正则派生的候选文案模板前缀（与 _classify 的两处生成点保持单一真相源）：
# 深化被 LLM 跳过的列保留该原文案，发布判断（自动发布消费面 / 孤儿补判定）
# 据此把它们排除在机器发布之外。
_TIME_TEMPLATE_PREFIX = "疑似时间维度（schema 推断）："
_DIMENSION_TEMPLATE_PREFIX = "疑似业务维度（schema 推断）："


def _base_type(ctype: str) -> str:
    return str(ctype or "").split("(")[0].strip().upper()


def _is_pk(column: dict) -> bool:
    return bool(column.get("pk"))


def _metadata_dialects(db_ref: str) -> tuple[str, ...]:
    """Resolve DDL type metadata without granting its reference SQL capability."""
    from dataswarm.knowledge.engine.access import dialect_registry as dr

    db_type = dr.db_type_of_ref(db_ref)
    if db_type != "ddl":
        return (db_type,)
    from ..datasource import store as source_store

    config = source_store.find_config_by_ref(db_ref, "ddl")
    if not config or not config.get("ddl_text"):
        raise ValueError("DDL source configuration not found in current workspace")
    dialect = str(config.get("dialect") or "").strip().lower()
    if dialect:
        dr.profile_for(dialect)  # Unknown metadata dialects must not silently guess.
        return (dialect,)
    # Auto-parsed DDL emits normalized SQLGlot types. Preserve vendor types
    # (e.g. MONEY / CITEXT / ENUM) only when all recognizing profiles agree.
    # This is type classification only; `ddl` remains unregistered for SQL.
    return ("postgres", "mysql", "tsql", "duckdb", "sqlite", "doris")


def _classify(table: str, column: dict, db_type: str | tuple[str, ...]) -> dict | None:
    """对单列应用派生规则；返回候选描述或 None（不派生）。

    类型判定走 ``dialect_registry.logical_type``（0-B1）：规则结构与阈值不变，
    只把「物理类型名是否在某个集合里」换成「逻辑类型是什么」，这样同一套规则
    对 PG / SQL Server 的类型名同样成立。``column_type`` 仍上报物理
    类型名，供人工评审时看原始形态。
    """
    from dataswarm.knowledge.engine.access import dialect_registry as _dr

    name = str(column.get("name") or "").strip()
    if not name or _is_pk(column) or _TECH_RE.search(name):
        return None
    base = _base_type(str(column.get("type") or ""))
    dialects = (db_type,) if isinstance(db_type, str) else db_type
    recognized = {_dr.logical_type(dialect, str(column.get("type") or "")) for dialect in dialects} - {_dr.OTHER}
    logical = recognized.pop() if len(recognized) == 1 else _dr.OTHER
    lower = name.lower()

    if logical == _dr.NUMERIC:
        # 指标候选派生已关闭（2026-11-02）：指标建模统一走指标系统，
        # 抽取链不再从数值列推断指标——疑似指标的列由人工在指标系统建模。
        return None
    if _TIME_RE.search(name) and "timestamp" not in lower:
        return {
            "asset_type": "term",
            "rule": "time",
            "column_type": base,
            "content": f"{_TIME_TEMPLATE_PREFIX}{name}（{base}，表 {table}）。时间粒度需人工确认。",
        }
    if logical == _dr.TEXT:
        return {
            "asset_type": "term",
            "rule": "dimension",
            "column_type": base,
            "content": f"{_DIMENSION_TEMPLATE_PREFIX}{name} 为 {base} 列，来自表 {table}，"
            "非主键/技术列。业务含义与取值需人工确认。",
        }
    return None


def is_l1_template(content: str) -> bool:
    """候选内容是否仍是 L1 正则派生的模板原文（深化被 LLM 跳过的列）。"""
    return str(content or "").startswith((_TIME_TEMPLATE_PREFIX, _DIMENSION_TEMPLATE_PREFIX))


def _fingerprint(table: str, column: str) -> str:
    return hashlib.sha256(json.dumps(["schema_auto", table, column], ensure_ascii=False).encode()).hexdigest()[:20]


def derive_candidates(db_ref: str, *, tables: list[str] | None = None, source_id: str = "") -> dict[str, Any]:
    """扫描 ``db_ref`` 的表/列结构，零 LLM 生成术语候选。

    Args:
        db_ref: 业务库 db-ref（无凭据指针形态）。
        tables: 限定表清单；缺省扫描全表。
        source_id: 可选数据源 id，写入 scope.source_ids 供评审过滤。

    Returns:
        {ok, db_ref, tables_scanned, created, skipped_existing, cap_reached,
         rule_counts}；单表反射失败计入 ``failed_tables`` 不中断整体。
    """
    from ..common import db as _da_db
    from dataswarm.knowledge.engine.common.workspace_context import sanitize_ref
    from . import lifecycle

    source_id = str(source_id or "").strip()
    db_connector = _da_db.db_connector
    # SQL/sample sources use their registered type aliases. DDL has no SQL
    # dialect capability: resolve only its saved metadata dialect in this scope.
    db_type = _metadata_dialects(db_ref)
    if tables:
        names = [str(t) for t in tables]
    else:
        raw = db_connector.tables(db_ref)
        names = [
            t if isinstance(t, str) else str(t.get("table_name") or t.get("name") or "")
            for t in (raw.get("tables", []) if isinstance(raw, dict) else list(raw or []))
        ]
        names = [n for n in names if n]

    total_cap = max(0, int(os.environ.get("KNOWLEDGE_SCHEMA_DERIVE_MAX", "200")))
    identity = lifecycle.source_key(db_ref)
    existing = {a["source"].get("schema_fingerprint") for a in store.list_assets() if a.get("source_ref") == identity}
    created: list[dict] = []
    skipped, failed = 0, []
    rule_counts: dict[str, int] = {}
    cap_reached = False

    for name in names:
        lifecycle.check()
        term_count = 0
        try:
            columns = db_connector.schema(db_ref, name).get("columns", [])
        except Exception:  # noqa: BLE001 — 单表失败隔离（同 schema_snapshot）
            failed.append(name)
            continue
        for column in columns:
            hit = _classify(name, column, db_type)
            if hit is None:
                continue
            if term_count >= _TERM_PER_TABLE_CAP:
                cap_reached = True
                continue
            col = str(column.get("name") or "")
            fp = _fingerprint(name, col)
            if fp in existing:
                skipped += 1
                continue
            if len(created) >= total_cap:
                cap_reached = True
                break
            scope: dict[str, list[str]] = {
                "table_ids": [name],
                "column_ids": [f"{name}.{col}"],
            }
            if source_id:
                scope["source_ids"] = [source_id]
            source = {
                "origin": "schema_auto",
                "schema": {
                    "table": name,
                    "column": col,
                    "column_type": hit["column_type"],
                    "rule": hit["rule"],
                    "db_ref": sanitize_ref(db_ref),
                    "source_key": identity,
                },
                "schema_fingerprint": fp,
                "confidence": 0.4,
                "extractor_version": "schema-deriver-v2",
            }
            physical_title = ".".join(part for part in (source_id, name, col) if part)
            candidate = store.create_candidate(
                {
                    "asset_type": hit["asset_type"],
                    "title": physical_title,
                    "content": hit["content"],
                    "scope": scope,
                    "source": source,
                    "owner": "schema-deriver",
                }
            )
            candidate["conflicts"] = store.conflicts(candidate)
            created.append(candidate)
            existing.add(fp)
            term_count += 1
            rule_counts[hit["rule"]] = rule_counts.get(hit["rule"], 0) + 1
        if len(created) >= total_cap:
            cap_reached = True
            break

    return {
        "ok": True,
        "db_ref": db_ref,
        "tables_scanned": len(names) - len(failed),
        "created": created,
        "created_count": len(created),
        "skipped_existing": skipped,
        "failed_tables": failed,
        "cap_reached": cap_reached,
        "rule_counts": rule_counts,
    }
