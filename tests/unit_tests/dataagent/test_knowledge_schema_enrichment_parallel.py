# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""schema 接入派生知识链路：并行表级领取/去重用例（NFR-T11，先红后绿）。

设计文档：``docs/designs/knowledge-schema-ingestion-reliability.md`` §4 R3（受控并行）。
契约：并行 worker 开始一张表前必须原子领取；``_pending_tables`` 只是快照，
两个 worker 不得重复处理同一张物理表（指纹幂等防不了重复 LLM 调用）。

预期红（需 R3 实现后转绿）：

- 并行度开关 ``KNOWLEDGE_SCHEMA_ENRICH_PARALLELISM=2`` 当前无效，实际串行，
  观察到的最大并发为 1；
- 快照副本（同一物理表出现在两个 group key 下）当前会被处理两次，无领取去重。
"""

from __future__ import annotations

import os
import threading
import time

from dataswarm.knowledge.engine.knowledge import extraction_llm, lifecycle, schema_enrichment, store
from dataswarm.knowledge.engine.knowledge.schema_enrichment import EnrichmentResult
from tests.unit_tests.dataagent.fixtures.knowledge_fixture import (
    WORKSPACE,
    prepare_metadata_db,
    seed_candidate,
)


class _StaticProvider:
    """稳定成功的最小 provider：LLM 判定所有列均无业务概念（空输出）。"""

    model = "fake-enricher"

    def generate_typed(self, prompt, schema, *, temperature=0, max_retries=1):
        return EnrichmentResult(columns=[])


def _prepare(monkeypatch, tmp_path) -> tuple[str, str]:
    """tmp 元库 + 打桩 L1/激活/开关/生命周期（并行与领取是本文件唯一关注点）。"""
    prepare_metadata_db(monkeypatch, tmp_path)
    monkeypatch.setattr(lifecycle, "_TARGETS", {})
    monkeypatch.setattr(lifecycle, "check", lambda: None)
    monkeypatch.setattr(
        schema_enrichment,
        "_source_flags",
        lambda *_args, **_kwargs: {"auto_enrich": True, "auto_publish": False},
    )
    monkeypatch.setattr(
        store,
        "sync_activation",
        lambda *_args, **_kwargs: {"deactivated": 0, "reactivated": 0},
    )

    from dataswarm.knowledge.engine.knowledge import schema_candidates

    monkeypatch.setattr(
        schema_candidates,
        "derive_candidates",
        lambda *_args, **_kwargs: {
            "ok": True,
            "created": [],
            "created_count": 0,
            "tables_scanned": 0,
            "skipped_existing": 0,
            "failed_tables": [],
            "cap_reached": False,
            "rule_counts": {},
        },
    )
    schema_enrichment._JOBS.clear()
    db_ref = f"sqlite://{(tmp_path / 'business.db').as_posix()}"
    return db_ref, lifecycle.source_key(db_ref)


def _patch_provider(monkeypatch, provider) -> None:
    monkeypatch.setattr(extraction_llm, "build_default_provider", lambda: provider)


def _seed_table(table: str, columns: list[str], *, db_ref: str, source_key: str) -> None:
    """预置 origin=schema_auto 的 term 候选（每列一条，revision=1、candidate）。"""
    for column in columns:
        seed_candidate(
            {
                "asset_type": "term",
                "title": f"{table}.{column}",
                "content": f"疑似业务维度（schema 推断）：{column}",
                "scope": {"table_ids": [table], "column_ids": [f"{table}.{column}"]},
                "source": {
                    "origin": "schema_auto",
                    "schema": {
                        "table": table,
                        "column": column,
                        "column_type": "TEXT",
                        "db_ref": db_ref,
                        "source_key": source_key,
                    },
                    "schema_fingerprint": f"fp-{table}-{column}",
                    "confidence": 0.4,
                    "extractor_version": "schema-deriver-v2",
                },
                "owner": "schema-deriver",
            }
        )


def _run(db_ref: str) -> dict:
    schema_enrichment._run_inner(WORKSPACE, db_ref, "src-1")
    job = schema_enrichment.job_status(WORKSPACE)
    assert job is not None
    return job


# ── NFR-T11a 并行度（预期红：开关无效，当前串行）────────────────────────────


def test_nfr_t11_parallel_runs_two_tables_concurrently(monkeypatch, tmp_path):
    """``KNOWLEDGE_SCHEMA_ENRICH_PARALLELISM=2`` 时两张表应真正重叠处理。"""
    db_ref, source_key = _prepare(monkeypatch, tmp_path)
    tables = [f"t{index:02d}" for index in range(6)]
    for table in tables:
        _seed_table(table, ["status"], db_ref=db_ref, source_key=source_key)
    monkeypatch.setenv("KNOWLEDGE_SCHEMA_ENRICH_PARALLELISM", "2")
    _patch_provider(monkeypatch, _StaticProvider())

    lock = threading.Lock()
    active = 0
    max_active = 0
    seen: list[str] = []

    def fake_enrich(_provider, _ref, table, _assets):
        nonlocal active, max_active
        with lock:
            seen.append(table)
            active += 1
            max_active = max(max_active, active)
        try:
            time.sleep(0.15)
        finally:
            with lock:
                active -= 1
        return []

    monkeypatch.setattr(schema_enrichment, "_enrich_table", fake_enrich)

    job = _run(db_ref)

    # 每张表恰好一次（无重复领取）
    assert sorted(seen) == tables, f"表未恰好处理一次：{seen}"
    # 并行度生效：两个 worker 的表处理区间应重叠
    assert max_active == 2, f"并行度未生效：最大并发 {max_active}"
    assert job["tables_done"] == job["tables_total"] == len(tables), job
    assert job["failed_tables"] == [], job


# ── NFR-T11b 快照重复领取去重（预期红：无表级领取锁）───────────────────────


def test_nfr_t11_duplicate_snapshot_is_claim_deduped(monkeypatch, tmp_path):
    """两个 group key 指向同一物理表时，只能发生一次 ``_enrich_table``。"""
    db_ref, source_key = _prepare(monkeypatch, tmp_path)
    _seed_table("orders", ["status", "channel"], db_ref=db_ref, source_key=source_key)
    _patch_provider(monkeypatch, _StaticProvider())

    assets = [
        asset
        for asset in store.list_assets()
        if ((asset.get("source") or {}).get("schema") or {}).get("table") == "orders"
    ]
    assert len(assets) == 2
    # 快照副本：同一物理表（source.schema.table == "orders"）挂在两个 group key 下
    groups = {"orders": [assets[0]], "orders_duplicate": [assets[1]]}
    monkeypatch.setattr(schema_enrichment, "_pending_tables", lambda *_args, **_kwargs: groups)

    calls: list[tuple[str, tuple[str, ...]]] = []

    def fake_enrich(_provider, _ref, table, group_assets):
        calls.append((table, tuple(asset["asset_id"] for asset in group_assets)))
        return []

    monkeypatch.setattr(schema_enrichment, "_enrich_table", fake_enrich)

    _run(db_ref)

    assert len(calls) == 1, f"同一物理表被重复领取/深化：{calls}"


def test_parallel_worker_inherits_workspace_context(monkeypatch, tmp_path):
    """回归：ThreadPool worker 必须继承派发线程的 ContextVar（多工作空间根因）。

    修复前 worker 内 ``workspace_context.selected_workspace_id()`` 为 None，
    ``store._workspace()`` 在多工作空间下抛 WorkspaceContextRequired。
    """
    from types import SimpleNamespace

    from dataswarm.knowledge.engine.common import workspace_context

    db_ref, source_key = _prepare(monkeypatch, tmp_path)
    _seed_table("orders", ["status"], db_ref=db_ref, source_key=source_key)
    monkeypatch.setattr(
        workspace_context,
        "resolve",
        lambda wid=None: SimpleNamespace(
            workspace_id=wid or WORKSPACE,
            business_db_ref=db_ref,
            metadata_db_ref=os.environ["JIUWENSWARM_ORCH_DB"],
        ),
    )
    token = workspace_context.set_current(WORKSPACE)
    captured: list[str | None] = []
    try:
        monkeypatch.setattr(
            schema_enrichment,
            "_enrich_table",
            lambda *_args, **_kwargs: captured.append(
                workspace_context.selected_workspace_id()
            ) or [],
        )
        _patch_provider(monkeypatch, _StaticProvider())
        monkeypatch.setenv("KNOWLEDGE_SCHEMA_ENRICH_PARALLELISM", "1")
        schema_enrichment._run_inner(WORKSPACE, db_ref, "src")
    finally:
        workspace_context.reset(token)
    assert captured == [WORKSPACE], f"worker 丢失工作空间上下文: {captured}"
