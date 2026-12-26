# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""schema 接入派生知识链路的大表/多表规模用例（NFR-S1 ~ NFR-S8）。

设计文档：``docs/designs/knowledge-schema-ingestion-reliability.md`` §4（R4 提示词/采样预算、
R9 L1 规模优化）与 §5.2 用例表。纪律与 M1 相同：先红后绿。

红/绿预期：

- NFR-S1/S2/S4/S5/S6/S7/S8：现状已满足（绿），作为规模回归守门；
- NFR-S3：``_build_prompt`` 尚无 ``KNOWLEDGE_SCHEMA_PROMPT_MAX_CHARS`` 预算与
  truncate 标记（红，需 R4 实现后转绿）。

全部用例只读内存/元库，不真连业务库：反射走 ``db_connector`` 打桩；采样已改读
已发布语义快照（现场采样 ``_sample_rows`` 已随任务化重构移除），走快照桩。
"""

from __future__ import annotations

import os
import time
from types import SimpleNamespace

import pytest

from dataswarm.knowledge.engine.knowledge import lifecycle, schema_candidates, schema_enrichment, store
from dataswarm.knowledge.engine.knowledge.schema_candidates import derive_candidates
from dataswarm.knowledge.engine.knowledge.schema_enrichment import EnrichedColumn, EnrichmentResult
from tests.unit_tests.dataagent.fixtures.knowledge_fixture import (
    WORKSPACE,
    prepare_metadata_db,
)

#: NFR-S7 的宽松耗时预算（秒）：只挡 O(N²) 量级退化，不追精确性能。
#: 预算按全量并发跑的墙钟膨胀留裕量（单跑实测约 2-7s 波动）；O(N²) 退化
#: 在 200 规模下为分钟级，30s 仍能有效拦截。
_L1_SCALE_BUDGET_S = 30.0

#: 候选总量上限（``KNOWLEDGE_SCHEMA_DERIVE_MAX`` 缺省值）。
_TOTAL_CANDIDATE_CAP = 200


@pytest.fixture()
def scale_env(monkeypatch, tmp_path):
    """tmp 元库 + 打桩 workspace + 清空生命周期/任务内存态。"""
    prepare_metadata_db(monkeypatch, tmp_path)
    monkeypatch.setattr(lifecycle, "_TARGETS", {})
    schema_enrichment._JOBS.clear()
    return tmp_path


def _sqlite_ref(tmp_path) -> str:
    """业务库 db-ref：schema/sample 已被打桩，路径不必真实存在。"""
    return f"sqlite://{tmp_path / 'scale-src.sqlite'}"


def _text_column(name: str) -> dict:
    return {"name": name, "type": "TEXT", "null": True, "pk": False}


def _time_column(name: str = "stat_date") -> dict:
    """可被 L1 时间规则命中的列（普通文本列 L1 已不派生占位候选）。"""
    return _text_column(name)


def _wide_columns(count: int) -> list[dict]:
    """可被 ``_classify`` 命中为时间维度的宽表列（非主键/技术列）。"""
    return [_text_column(f"attr_{index:04d}_date") for index in range(count)]


def _patch_connector(
    monkeypatch, tables: dict[str, list[dict]], *, failing: set[str] | None = None
) -> None:
    """把 ``db_connector`` 的 tables/schema 换成纯内存反射。"""
    bad = set(failing or ())

    def _tables(_ref):
        return {"tables": list(tables)}

    def _schema(_ref, table):
        if table in bad:
            raise RuntimeError(f"reflection failed: {table}")
        return {"table": table, "columns": tables.get(table, [])}

    fake = SimpleNamespace(tables=_tables, schema=_schema)
    from dataswarm.knowledge.engine.common import db as dataagent_db

    monkeypatch.setattr(dataagent_db, "db_connector", fake)


def _seed_pending_candidates(identity: str, tables: list[str]) -> None:
    """预置待深化的 L1 候选（每表 1 个，未深化 / candidate / revision=1）。"""
    for table in tables:
        column = "biz_label"
        store.create_candidate(
            {
                "asset_type": "term",
                "title": f"{table}.{column}",
                "content": f"疑似业务维度（schema 推断）：{column} / {table}",
                "scope": {"table_ids": [table], "column_ids": [f"{table}.{column}"]},
                "source": {
                    "origin": "schema_auto",
                    "schema": {
                        "table": table,
                        "column": column,
                        "column_type": "TEXT",
                        "rule": "dimension",
                        "source_key": identity,
                    },
                    "schema_fingerprint": f"fp-{table}",
                    "confidence": 0.4,
                    "extractor_version": "schema-deriver-v2",
                },
                "owner": "schema-deriver",
            }
        )


def _snapshot_column(name: str, *, sensitive: bool = False) -> SimpleNamespace:
    """物理列桩：``top_k`` 预置 100 个 10KB 值，供取样边界用例验证截断与限量。"""
    return SimpleNamespace(
        name=name,
        comment="",
        nullable=True,
        column_key="",
        is_indexed=False,
        null_ratio=0.0,
        distinct_count=0,
        is_sensitive=sensitive,
        top_k=[{"value": "x" * 10_000} for _ in range(100)],
    )


def _patch_snapshot(monkeypatch, table: str, columns: list) -> None:
    """把语义快照换成纯内存桩——新架构 ``_enrich_table`` 的取样入口。"""
    snapshot = SimpleNamespace(
        snapshot_id="snap-scale-1",
        tables=[
            SimpleNamespace(
                name=table, comment="", node_id=f"node:{table}", columns=columns
            )
        ],
        joins=[],
    )
    from dataswarm.knowledge.engine.semantic import repository as semantic_repository

    monkeypatch.setattr(
        semantic_repository, "latest_published_snapshot", lambda _source_id: snapshot
    )


def _capture_samples(monkeypatch) -> dict:
    """捕获 ``_enrich_table`` 送进 ``_build_prompt`` 的 samples 实参。"""
    captured: dict = {}

    def _build(_table, _columns, samples):
        captured["samples"] = samples
        return ""

    monkeypatch.setattr(schema_enrichment, "_build_prompt", _build)
    return captured


def _fake_provider() -> SimpleNamespace:
    """空输出 provider：LLM 判定所有列均无业务概念（与 parallel 用例同款）。"""
    return SimpleNamespace(
        model="fake",
        generate_typed=lambda _prompt, _schema, **_kwargs: EnrichmentResult(columns=[]),
    )


def _seed_column_candidates(
    table: str, columns: list[str], *, source_id: str
) -> list[dict]:
    """种 scope 带 source_ids 的列候选（驱动 ``_enrich_table`` 的快照取样路径）。"""
    return [
        store.create_candidate(
            {
                "asset_type": "term",
                "title": f"{table}.{column}",
                "content": f"疑似业务维度（schema 推断）：{column} / {table}",
                "scope": {
                    "source_ids": [source_id],
                    "table_ids": [table],
                    "column_ids": [f"{table}.{column}"],
                },
                "source": {
                    "origin": "schema_auto",
                    "schema": {
                        "table": table,
                        "column": column,
                        "column_type": "TEXT",
                        "rule": "dimension",
                        "source_key": source_id,
                    },
                    "schema_fingerprint": f"fp-{table}-{column}",
                    "confidence": 0.4,
                    "extractor_version": "schema-deriver-v2",
                },
                "owner": "schema-deriver",
            }
        )
        for column in columns
    ]


# ── NFR-S1：1000 列宽表 L1 派生（绿）──────────────────────────────────────────


def test_nfr_s1_wide_table_caps_candidates_per_table(scale_env, monkeypatch):
    """NFR-S1：1000 列宽表 → 每表候选 ≤20、cap_reached=true、不崩溃。"""
    ref = _sqlite_ref(scale_env)
    _patch_connector(monkeypatch, {"wide_orders": _wide_columns(1000)})

    result = derive_candidates(ref, source_id="src-scale")

    assert result["ok"] is True
    assert result["tables_scanned"] == 1
    assert result["cap_reached"] is True
    assert result["created_count"] == schema_candidates._TERM_PER_TABLE_CAP
    per_table: dict[str, int] = {}
    for asset in result["created"]:
        table = asset["source"]["schema"]["table"]
        per_table[table] = per_table.get(table, 0) + 1
    assert max(per_table.values()) <= schema_candidates._TERM_PER_TABLE_CAP


# ── NFR-S2：500 张表 L1 派生（绿）─────────────────────────────────────────────


def test_nfr_s2_five_hundred_tables_respect_total_cap(scale_env, monkeypatch):
    """NFR-S2：500 张表 → 总候选 ≤200（total_cap）、cap_reached、tables_scanned 正确。"""
    monkeypatch.delenv("KNOWLEDGE_SCHEMA_DERIVE_MAX", raising=False)
    ref = _sqlite_ref(scale_env)
    tables = {f"t{index:03d}": [_time_column()] for index in range(500)}
    _patch_connector(monkeypatch, tables)

    result = derive_candidates(ref, source_id="src-scale")

    assert result["ok"] is True
    assert result["created_count"] == _TOTAL_CANDIDATE_CAP
    assert result["cap_reached"] is True
    # 当前契约：tables_scanned = 枚举表数 - 反射失败数（本轮无失败 → 全部 500）
    assert result["tables_scanned"] == 500
    assert (
        len({asset["source"]["schema"]["table"] for asset in result["created"]})
        == _TOTAL_CANDIDATE_CAP
    )


# ── NFR-S3：提示词预算（红）───────────────────────────────────────────────────


def test_nfr_s3_prompt_stays_within_budget_and_marks_truncation(monkeypatch):
    """NFR-S3（红）：20 列超长列名/类型 → prompt 长度 ≤ 预算且带 truncated 标记。

    现状 ``_build_prompt`` 无任何显式预算，超宽/超长 schema 直接拼进提示词
    （A6 风险）。R4 实现后本用例应转绿。
    """
    monkeypatch.delenv("KNOWLEDGE_SCHEMA_PROMPT_MAX_CHARS", raising=False)
    max_chars = int(os.environ.get("KNOWLEDGE_SCHEMA_PROMPT_MAX_CHARS", "12000"))
    long_name = "c" + "x" * 1999
    long_type = "VARCHAR(" + "9" * 1992 + ")"
    columns = [
        {"column": f"{long_name}{index:04d}", "column_type": long_type}
        for index in range(20)
    ]

    prompt = schema_enrichment._build_prompt("wide_table", columns, {})

    assert len(prompt) <= max_chars, f"prompt 长度 {len(prompt)} 超出预算 {max_chars}"
    assert "truncated" in prompt.lower()


# ── NFR-S4：超大采样值/多行（绿）──────────────────────────────────────────────


def test_nfr_s4_snapshot_sampling_bounds_rows_and_value_length(scale_env, monkeypatch):
    """NFR-S4：快照 top_k 超量超长（100 值 × 10KB）→ 每列 ≤5 值、单值 ≤40 字符、敏感列不进样。"""
    ref = _sqlite_ref(scale_env)
    plain_columns = [f"col_{index}" for index in range(9)]
    sensitive = "secret_col"
    _patch_snapshot(
        monkeypatch,
        "wide_orders",
        [_snapshot_column(name) for name in plain_columns]
        + [_snapshot_column(sensitive, sensitive=True)],
    )
    captured = _capture_samples(monkeypatch)
    assets = _seed_column_candidates(
        "wide_orders", plain_columns + [sensitive], source_id="src-scale"
    )

    schema_enrichment._enrich_table(_fake_provider(), ref, "wide_orders", assets)

    samples = captured["samples"]
    assert sorted(samples) == sorted(plain_columns)
    assert all(len(values) == 5 for values in samples.values())
    assert all(len(value) <= 40 for values in samples.values() for value in values)


# ── NFR-S5：100 张表 L2 深化（绿）─────────────────────────────────────────────


def test_nfr_s5_hundred_tables_l2_completes_without_duplicates(scale_env, monkeypatch):
    """NFR-S5：100 张表 L2 深化（快 mock）→ tables_done=tables_total=100，无重复。"""
    ref = _sqlite_ref(scale_env)
    identity = lifecycle.source_key(ref)
    tables = [f"t{index:03d}" for index in range(100)]
    _seed_pending_candidates(identity, tables)
    assert len(schema_enrichment._pending_tables(identity)) == 100

    monkeypatch.setattr(
        schema_candidates,
        "derive_candidates",
        lambda *_args, **_kwargs: {"created_count": 0},
    )
    from dataswarm.knowledge.engine.knowledge import extraction_llm

    monkeypatch.setattr(
        extraction_llm, "build_default_provider", lambda: SimpleNamespace(model="fake")
    )
    monkeypatch.setattr(
        schema_enrichment,
        "_source_flags",
        # 本文件验证列级候选的深化机制；表级实体候选由 test_schema_enrichment 的专门用例覆盖
        lambda *_args, **_kwargs: {"auto_enrich": True, "auto_publish": False, "derive_entities": False},
    )
    seen: list[str] = []

    def _fake_enrich(_provider, _ref, table, _assets):
        seen.append(table)
        return []

    monkeypatch.setattr(schema_enrichment, "_enrich_table", _fake_enrich)

    schema_enrichment._run_inner(WORKSPACE, ref, "src-scale")

    job = schema_enrichment.job_status(WORKSPACE)
    assert job is not None
    assert job["status"] == "complete"
    assert job["tables_total"] == 100
    assert job["tables_done"] == 100
    assert job["failed_tables"] == []
    assert len(seen) == len(set(seen)) == 100


# ── NFR-S6：大表反射失败隔离（绿）─────────────────────────────────────────────


def test_nfr_s6_reflection_failures_are_isolated(scale_env, monkeypatch):
    """NFR-S6：50 表中 5 张 schema() 抛异常 → ok=true、failed_tables=5、其余正常派生。"""
    ref = _sqlite_ref(scale_env)
    tables = {f"t{index:03d}": [_time_column()] for index in range(50)}
    failing = {f"t{index:03d}" for index in range(0, 50, 10)}
    assert len(failing) == 5
    _patch_connector(monkeypatch, tables, failing=failing)

    result = derive_candidates(ref, source_id="src-scale")

    assert result["ok"] is True
    assert set(result["failed_tables"]) == failing
    assert result["tables_scanned"] == 45
    assert result["created_count"] == 45


# ── NFR-S7：L1 规模基准（绿）─────────────────────────────────────────────────


def test_nfr_s7_l1_scale_completes_within_budget(scale_env, monkeypatch):
    """NFR-S7：200 候选 + 200 既有资产 → 派生在宽松预算内完成（防 O(N²) 退化）。"""
    ref = _sqlite_ref(scale_env)
    tables = {f"t{index:03d}": [_time_column()] for index in range(200)}
    _patch_connector(monkeypatch, tables)
    for index in range(200):
        store.create_candidate(
            {
                "asset_type": "term",
                "title": f"existing-{index:03d}",
                "content": "既有术语定义",
                "scope": {"workspace_wide": True},
                "source": {"origin": "manual"},
            }
        )

    started = time.monotonic()
    result = derive_candidates(ref, source_id="src-scale")
    elapsed = time.monotonic() - started

    assert result["created_count"] == _TOTAL_CANDIDATE_CAP
    assert elapsed < _L1_SCALE_BUDGET_S, (
        f"L1 派生耗时 {elapsed:.2f}s 超出 {_L1_SCALE_BUDGET_S}s 预算"
    )


# ── NFR-S8：宽表采样内存边界（绿）────────────────────────────────────────────


def test_nfr_s8_wide_table_sampling_memory_bounds(scale_env, monkeypatch):
    """NFR-S8：200 列宽表快照取样 → 每列 ≤5 值、单值 ≤40 字符。"""
    ref = _sqlite_ref(scale_env)
    columns = [f"wide_{index}" for index in range(200)]
    _patch_snapshot(
        monkeypatch, "wide_orders", [_snapshot_column(name) for name in columns]
    )
    captured = _capture_samples(monkeypatch)
    assets = _seed_column_candidates("wide_orders", columns, source_id="src-scale")

    schema_enrichment._enrich_table(_fake_provider(), ref, "wide_orders", assets)

    samples = captured["samples"]
    assert len(samples) == 200
    assert all(len(values) <= 5 for values in samples.values())
    assert all(len(value) <= 40 for values in samples.values() for value in values)


# ── L2 提示词预算：列多时分批覆盖而非丢弃尾部列 ──────────────────────────────


def test_l2_prompt_over_budget_splits_batches_without_dropping_columns(scale_env, monkeypatch):
    """宽表列多导致提示词超预算时拆成多批覆盖全部列，任何列都不被静默丢弃。"""
    ref = _sqlite_ref(scale_env)
    columns = [_text_column(f"attr_{index:03d}") for index in range(200)]
    connector = SimpleNamespace(
        tables=lambda _ref: {"tables": ["wide_orders"]},
        schema=lambda _ref, table: {"table": table, "columns": columns},
    )
    from dataswarm.knowledge.engine.common import db as dataagent_db

    monkeypatch.setattr(dataagent_db, "db_connector", connector)
    monkeypatch.setenv("KNOWLEDGE_SCHEMA_PROMPT_MAX_CHARS", "3000")
    known = {column["name"] for column in columns}
    prompts: list[str] = []

    class _AllColumnsProvider:
        model = "fake"

        def generate_typed(self, prompt, schema, *, temperature=0, max_retries=1):
            prompts.append(prompt)
            names = []
            for line in prompt.splitlines():
                if line.startswith("- "):
                    token = line[2:].split(" ", 1)[0]
                    if token in known:
                        names.append(token)
            return EnrichmentResult(
                columns=[
                    EnrichedColumn(column=name, definition=f"{name} 的业务定义", zh_name=f"业务{name}")
                    for name in names
                ]
            )

    applied = schema_enrichment._enrich_table(_AllColumnsProvider(), ref, "wide_orders", [])

    assert len(prompts) > 1, "超预算未拆批"
    assert all(len(prompt) <= 3000 for prompt in prompts)
    assets = store.list_assets()
    assert {a["source"]["schema"]["column"] for a in assets} == known
    assert len(applied) == len(known)
