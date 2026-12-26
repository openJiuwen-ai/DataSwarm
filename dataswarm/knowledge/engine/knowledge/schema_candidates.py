# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Zero-LLM schema-driven candidate derivation.

从业务库表/列结构零 LLM 派生术语候选，进入 ``dw_business_knowledge``
候选区等待人工评审——解决知识库冷启动：没有文档可蒸馏时，schema 本身
就是第一候选来源。

指标候选派生于 2026-11-02 关闭（指标建模统一走指标系统，抽取链只产术语/
规则/映射/示例），数值列不再生成候选。

普通文本列不再生成 L1 术语占位（2026-12-21）：这类列是否有业务含义由 L2
模型基于表结构、注释和样例判断，模型给出定义时才创建候选；L1 只保留可
静态识别的时间维度占位。

表级实体候选（2026-12-14）：不是每张表都派生。一张表是否代表业务对象由
``_is_table_entity`` 判断——有标识列、除标识和技术列之外至少一列有业务含义、
表名不像临时/备份/日志表；满足才为这张表派生一条绑定到整张表的术语候选
（``rule='entity'``，``schema.column`` 留空）。它是否真的成为实体，最终由模型
深化和发布评审决定；没有定义、没有发布的候选不会出现在本体工作台的实体里。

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

# 表级实体候选：只有像业务对象的表才派生，见 _is_table_entity
_TABLE_ENTITY_MARK = "<table>"  # 指纹里代替列名，与列级候选互不冲突
_TABLE_ENTITY_MIN_ATTRIBUTES = 1  # 只有标识列的纯关联表不派生
# 明显不是业务对象的表：临时、备份、日志、审计、归档、快照
_TABLE_SKIP_RE = re.compile(r"(^|_)(tmp|temp|bak|backup|log|logs|audit|archive|snapshot)s?(_|\d|$)", re.IGNORECASE)
# 标识列：主键之外的名称信号，部分数据源不上报主键
_IDENTITY_RE = re.compile(r"(^id$|_id$|_key$|_no$|_code$)", re.IGNORECASE)

# L1 正则派生的候选文案模板前缀：深化被 LLM 跳过的列保留该原文案，发布判断
# （自动发布消费面 / 孤儿补判定）据此把它们排除在机器发布之外。
# 维度前缀保留用于识别历史版本留下的维度占位候选（L1 已不再生成）。
_TIME_TEMPLATE_PREFIX = "疑似时间维度（schema 推断）："
_DIMENSION_TEMPLATE_PREFIX = "疑似业务维度（schema 推断）："
_ENTITY_TEMPLATE_PREFIX = "疑似业务实体（schema 推断）："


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


def column_kind(column: dict, db_type: str | tuple[str, ...]) -> str | None:
    """判定列属于哪类术语候选：``time`` / ``dimension`` / None（不派生）。

    类型判定走 ``dialect_registry.logical_type``（0-B1）：同一套规则对 PG /
    SQL Server 的类型名同样成立。主键、技术列、数值列返回 None。

    ``dimension`` 只用于 L2 深化时告诉模型这是文本业务列；L1 不再为它们
    生成占位候选，是否创建候选由模型判断决定。
    """
    from dataswarm.knowledge.engine.access import dialect_registry as _dr

    name = str(column.get("name") or "").strip()
    if not name or _is_pk(column) or _TECH_RE.search(name):
        return None
    dialects = (db_type,) if isinstance(db_type, str) else db_type
    recognized = {_dr.logical_type(dialect, str(column.get("type") or "")) for dialect in dialects} - {_dr.OTHER}
    logical = recognized.pop() if len(recognized) == 1 else _dr.OTHER
    if logical == _dr.NUMERIC:
        # 指标候选派生已关闭（2026-11-02）：指标建模统一走指标系统，
        # 抽取链不再从数值列推断指标——疑似指标的列由人工在指标系统建模。
        return None
    if _TIME_RE.search(name) and "timestamp" not in name.lower():
        return "time"
    if logical == _dr.TEXT:
        return "dimension"
    return None


def candidate_columns(db_ref: str, columns: list[dict]) -> list[dict]:
    """从表结构中筛出可参与术语深化的列（时间列与文本业务列）。

    Args:
        db_ref: 业务库 db-ref，用于解析物理类型方言。
        columns: 表列定义，每列含 ``name`` / ``type``，可含 ``pk``。

    Returns:
        ``[{column, column_type, rule}]``，保持表原始列序。
    """
    db_type = _metadata_dialects(db_ref)
    result: list[dict] = []
    for column in columns:
        kind = column_kind(column, db_type)
        if kind is None:
            continue
        result.append(
            {
                "column": str(column.get("name") or "").strip(),
                "column_type": _base_type(str(column.get("type") or "")),
                "rule": kind,
            }
        )
    return result


def _classify(table: str, column: dict, db_type: str | tuple[str, ...]) -> dict | None:
    """对单列应用 L1 派生规则；返回候选描述或 None（不派生）。

    L1 只派生时间维度占位候选；普通文本列不再生成「疑似业务维度」占位，
    由 L2 模型判断是否有业务含义（``candidate_columns`` 提供候选列清单）。
    """
    if column_kind(column, db_type) != "time":
        return None
    name = str(column.get("name") or "").strip()
    base = _base_type(str(column.get("type") or ""))
    return {
        "asset_type": "term",
        "rule": "time",
        "column_type": base,
        "content": f"{_TIME_TEMPLATE_PREFIX}{name}（{base}，表 {table}）。时间粒度需人工确认。",
    }


def is_l1_template(content: str) -> bool:
    """候选内容是否仍是 L1 正则派生的模板原文（深化被 LLM 跳过的列或表）。"""
    return str(content or "").startswith(
        (_TIME_TEMPLATE_PREFIX, _DIMENSION_TEMPLATE_PREFIX, _ENTITY_TEMPLATE_PREFIX)
    )


def _is_table_entity(table: str, columns: list[dict]) -> bool:
    """判断一张表是否值得派生表级实体候选。

    业务对象的每一行有稳定的身份，并带有有业务含义的属性。只有标识列的纯关联表，
    以及临时、备份、日志类的表不派生。

    Args:
        table: 物理表名。
        columns: 表的列定义；每列至少含 ``name``，可以含 ``pk``。

    Returns:
        值得派生实体候选时为 True。
    """
    if _TABLE_SKIP_RE.search(table):
        return False
    named = [str(column.get("name") or "").strip() for column in columns]
    if not any(column.get("pk") or _IDENTITY_RE.search(name) for column, name in zip(columns, named)):
        return False
    attributes = sum(
        1
        for column, name in zip(columns, named)
        if name and not column.get("pk") and not _TECH_RE.search(name)
    )
    return attributes >= _TABLE_ENTITY_MIN_ATTRIBUTES


def _table_entity_candidate(
    db_ref: str, table: str, source_id: str, identity: str, fingerprint: str
) -> dict:
    """为一张像业务对象的表创建绑定到整张表的术语候选。"""
    from dataswarm.knowledge.engine.common.workspace_context import sanitize_ref

    scope: dict[str, list[str]] = {"table_ids": [table]}
    if source_id:
        scope["source_ids"] = [source_id]
    candidate = store.create_candidate(
        {
            "asset_type": "term",
            "title": ".".join(part for part in (source_id, table) if part),
            "content": (
                f"{_ENTITY_TEMPLATE_PREFIX}{table} 是数据中的一张表，每一行可能对应一个业务对象。"
                "业务名称与含义需人工确认。"
            ),
            "scope": scope,
            "source": {
                "origin": "schema_auto",
                "schema": {
                    "table": table,
                    "column": "",
                    "rule": "entity",
                    "db_ref": sanitize_ref(db_ref),
                    "source_key": identity,
                },
                "schema_fingerprint": fingerprint,
                "confidence": 0.4,
                "extractor_version": "schema-deriver-v2",
            },
            "owner": "schema-deriver",
        }
    )
    candidate["conflicts"] = store.conflicts(candidate)
    return candidate


def fingerprint(table: str, column: str) -> str:
    """候选幂等指纹：同 (表, 列) 派生不重复创建。"""
    return hashlib.sha256(json.dumps(["schema_auto", table, column], ensure_ascii=False).encode()).hexdigest()[:20]


def column_candidate_data(
    table: str,
    column: str,
    column_type: str,
    rule: str,
    *,
    source_id: str,
    identity: str,
    db_ref: str,
    content: str,
    title: str | None = None,
) -> dict:
    """构造列级术语候选的创建数据（L1 时间占位与 L2 模型新定义共用）。"""
    from dataswarm.knowledge.engine.common.workspace_context import sanitize_ref

    scope: dict[str, list[str]] = {
        "table_ids": [table],
        "column_ids": [f"{table}.{column}"],
    }
    if source_id:
        scope["source_ids"] = [source_id]
    physical_title = ".".join(part for part in (source_id, table, column) if part)
    return {
        "asset_type": "term",
        "title": title or physical_title,
        "content": content,
        "scope": scope,
        "source": {
            "origin": "schema_auto",
            "schema": {
                "table": table,
                "column": column,
                "column_type": column_type,
                "rule": rule,
                "db_ref": sanitize_ref(db_ref),
                "source_key": identity,
            },
            "schema_fingerprint": fingerprint(table, column),
            "confidence": 0.4,
            "extractor_version": "schema-deriver-v2",
        },
        "owner": "schema-deriver",
    }


def derive_candidates(
    db_ref: str,
    *,
    tables: list[str] | None = None,
    source_id: str = "",
    table_entities: bool = False,
    schema_cache: dict[str, list[dict]] | None = None,
) -> dict[str, Any]:
    """扫描 ``db_ref`` 的表/列结构，零 LLM 生成术语候选。

    Args:
        db_ref: 业务库 db-ref（无凭据指针形态）。
        tables: 限定表清单；缺省扫描全表。
        source_id: 可选数据源 id，写入 scope.source_ids 供评审过滤。
        table_entities: 是否为像业务对象的表派生表级实体候选，判断见 ``_is_table_entity``。
        schema_cache: 可选任务内反射缓存（表名 → 原始列定义）；提供时把成功反射的
            列清单写入，供同一任务的 L2 发现与深化复用，避免重复反射。

    Returns:
        {ok, db_ref, tables_scanned, created, skipped_existing, cap_reached,
         rule_counts, entity_candidates, entity_skipped_tables}；单表反射失败计入
        ``failed_tables`` 不中断整体。``entity_skipped_tables`` 列出没有派生实体的表。
    """
    from ..common import db as _da_db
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
    entity_skipped: list[str] = []
    cap_reached = False

    for name in names:
        lifecycle.check()
        term_count = 0
        try:
            columns = db_connector.schema(db_ref, name).get("columns", [])
        except Exception:  # noqa: BLE001 — 单表失败隔离（同 schema_snapshot）
            failed.append(name)
            continue
        if schema_cache is not None:
            schema_cache[name] = list(columns)
        if table_entities and len(created) < total_cap:
            table_fingerprint = fingerprint(name, _TABLE_ENTITY_MARK)
            if table_fingerprint in existing:
                skipped += 1
            elif not _is_table_entity(name, columns):
                entity_skipped.append(name)
            else:
                created.append(_table_entity_candidate(db_ref, name, source_id, identity, table_fingerprint))
                existing.add(table_fingerprint)
                rule_counts["entity"] = rule_counts.get("entity", 0) + 1
        for column in columns:
            hit = _classify(name, column, db_type)
            if hit is None:
                continue
            if term_count >= _TERM_PER_TABLE_CAP:
                cap_reached = True
                continue
            col = str(column.get("name") or "")
            fp = fingerprint(name, col)
            if fp in existing:
                skipped += 1
                continue
            if len(created) >= total_cap:
                cap_reached = True
                break
            candidate_data = column_candidate_data(
                name,
                col,
                hit["column_type"],
                hit["rule"],
                source_id=source_id,
                identity=identity,
                db_ref=db_ref,
                content=hit["content"],
            )
            candidate = store.create_candidate(candidate_data)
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
        "entity_candidates": rule_counts.get("entity", 0),
        "entity_skipped_tables": entity_skipped,
    }
