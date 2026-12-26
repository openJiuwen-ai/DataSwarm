# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""schema 接入派生知识链路：可靠性与超时用例（NFR-T1 ~ NFR-T10，先红后绿）。

设计文档：``docs/designs/knowledge-schema-ingestion-reliability.md`` §4（R1/R2/R6/R7）
与 §5.1 用例表。

预期红（需 R1/R2/R6/R7 实现后转绿）：T1 单表超时、T4 瞬时重试、T5 退避、
T6 熔断、T7 partial；其余（T2/T3/T8/T9/T10）是现状已满足的回归守门。

用例纪律与 M1 相同：红必须是 NotImplementedError / AssertionError，不得是
ImportError / collection error。打桩点不可用时停止并报告契约缺口。
"""

from __future__ import annotations

import time

import pytest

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


def _setup(monkeypatch, tmp_path) -> tuple[str, str]:
    """准备 tmp 元库并打桩本用例不关心的链路（L1 派生/激活/开关/生命周期）。

    Returns:
        (db_ref, source_key)：业务库指针与物理身份（预置候选的 source_ref）。
    """
    prepare_metadata_db(monkeypatch, tmp_path)
    monkeypatch.setattr(lifecycle, "_TARGETS", {})
    # 生命周期 fence 与本批可靠性断言无关：统一放行（不触发 Superseded）
    monkeypatch.setattr(lifecycle, "check", lambda: None)
    monkeypatch.setattr(
        schema_enrichment,
        "_source_flags",
        # 本文件验证列级候选的深化机制；表级实体候选由 test_schema_enrichment 的专门用例覆盖
        lambda *_args, **_kwargs: {"auto_enrich": True, "auto_publish": False, "derive_entities": False},
    )
    monkeypatch.setattr(
        store,
        "sync_activation",
        lambda *_args, **_kwargs: {"deactivated": 0, "reactivated": 0},
    )

    from dataswarm.knowledge.engine.knowledge import schema_candidates

    # L1 正则派生单独有测试；这里预置候选，避免真连业务库反射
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


def _seed_table(
    table: str,
    columns: list[str],
    *,
    db_ref: str,
    source_key: str,
    source_ids: list[str] | None = None,
) -> None:
    """预置 origin=schema_auto 的 term 候选（每列一条，revision=1、candidate）。"""
    for column in columns:
        scope = {"table_ids": [table], "column_ids": [f"{table}.{column}"]}
        if source_ids:
            scope["source_ids"] = list(source_ids)
        seed_candidate(
            {
                "asset_type": "term",
                "title": f"{table}.{column}",
                "content": f"疑似业务维度（schema 推断）：{column}",
                "scope": scope,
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


def _enriched_tables() -> set[str]:
    return {
        ((asset.get("source") or {}).get("schema") or {}).get("table")
        for asset in store.list_assets()
        if ((asset.get("source") or {}).get("enriched"))
    }


# ── NFR-T1 单表超时（预期红：无单表级预算）───────────────────────────────────


def test_nfr_t1_single_table_timeout_does_not_block_next_table(monkeypatch, tmp_path):
    """慢表超过单表预算即记 timeout 失败，下一张表继续，总耗时不含慢表时长。"""
    db_ref, source_key = _setup(monkeypatch, tmp_path)
    _seed_table("orders", ["status"], db_ref=db_ref, source_key=source_key)
    _seed_table("payments", ["channel"], db_ref=db_ref, source_key=source_key)
    monkeypatch.setenv("KNOWLEDGE_SCHEMA_TABLE_TIMEOUT_S", "0.1")
    _patch_provider(monkeypatch, _StaticProvider())

    seen: list[str] = []

    def fake_enrich(_provider, _ref, table, _assets):
        seen.append(table)
        if table == "orders":
            time.sleep(0.5)
        return []

    monkeypatch.setattr(schema_enrichment, "_enrich_table", fake_enrich)

    started = time.monotonic()
    job = _run(db_ref)
    elapsed = time.monotonic() - started

    assert "payments" in seen, f"慢表阻塞了后续表：{seen}"
    failures = [item for item in job["failed_tables"] if item.startswith("orders:")]
    assert failures, f"慢表未记入 failed_tables: {job}"
    assert "timeout" in failures[0].lower(), failures[0]
    assert elapsed < 0.4, f"单表超时未抢占：总耗时 {elapsed:.2f}s"


# ── NFR-T2 任务级超时（预期绿：现有 deadline 逐表检查）──────────────────────


def test_nfr_t2_task_deadline_ends_before_all_tables(monkeypatch, tmp_path):
    """任务预算耗尽时在表间停止，状态 timeout，已完成表保留。"""
    db_ref, source_key = _setup(monkeypatch, tmp_path)
    tables = [f"t{index:02d}" for index in range(5)]
    for table in tables:
        _seed_table(table, ["status"], db_ref=db_ref, source_key=source_key)
    monkeypatch.setenv("KNOWLEDGE_SCHEMA_ENRICH_TIMEOUT_S", "1")
    _patch_provider(monkeypatch, _StaticProvider())

    seen: list[str] = []

    def fake_enrich(_provider, _ref, table, _assets):
        seen.append(table)
        time.sleep(0.3)
        return []

    monkeypatch.setattr(schema_enrichment, "_enrich_table", fake_enrich)

    started = time.monotonic()
    job = _run(db_ref)
    elapsed = time.monotonic() - started

    assert job["status"] == "timeout", job
    assert 0 < job["tables_done"] < len(tables), job
    # 已完成表保留：实际处理的表恰为 tables_done 前缀
    assert len(seen) == job["tables_done"]
    assert set(seen) == set(tables[: job["tables_done"]])
    assert elapsed < 1.5, f"任务级超时未生效：总耗时 {elapsed:.2f}s"


# ── NFR-T3 采样超时隔离（预期绿：单表失败隔离 + _public_error 分类）─────────


def test_nfr_t3_snapshot_read_timeout_isolated_per_table(monkeypatch, tmp_path):
    """一张表快照读取超时只失败该表，其他表照常深化。

    新架构：现场采样（旧 ``_sample_rows``）已由已发布语义快照取样替代，
    超时注入点随之迁移到 ``latest_published_snapshot``。orders 种子带
    ``source_ids`` 触发快照路径；payments 无 ``source_ids``，不读快照。
    """
    db_ref, source_key = _setup(monkeypatch, tmp_path)
    _seed_table(
        "orders",
        ["status"],
        db_ref=db_ref,
        source_key=source_key,
        source_ids=["src-broken"],
    )
    _seed_table("payments", ["channel"], db_ref=db_ref, source_key=source_key)
    _patch_provider(monkeypatch, _StaticProvider())

    def fake_snapshot(_source_id):
        raise TimeoutError("snapshot read timed out")

    from dataswarm.knowledge.engine.semantic import repository as semantic_repository

    monkeypatch.setattr(semantic_repository, "latest_published_snapshot", fake_snapshot)

    job = _run(db_ref)

    failures = [item for item in job["failed_tables"] if item.startswith("orders:")]
    assert failures, f"采样超时未记入 failed_tables: {job}"
    assert "timeout" in failures[0].lower(), failures[0]
    assert "payments" in _enriched_tables()
    assert "orders" not in _enriched_tables()
    assert job["status"] != "failed", job


# ── NFR-T4 瞬时超时重试（预期红：无瞬时错误重试）────────────────────────────


class _RecoveringProvider:
    """前 ``failures`` 次抛 TimeoutError，之后返回合法 EnrichmentResult。"""

    model = "fake-enricher"

    def __init__(self, failures: int = 2):
        self.failures = failures
        self.calls = 0

    def generate_typed(self, prompt, schema, *, temperature=0, max_retries=1):
        self.calls += 1
        if self.calls <= self.failures:
            raise TimeoutError("transient gateway timeout")
        return EnrichmentResult(columns=[])


def test_nfr_t4_transient_timeout_is_retried_to_success(monkeypatch, tmp_path):
    """瞬时 TimeoutError 重试后该表最终 enriched。"""
    db_ref, source_key = _setup(monkeypatch, tmp_path)
    _seed_table("orders", ["status"], db_ref=db_ref, source_key=source_key)
    monkeypatch.setenv("KNOWLEDGE_SCHEMA_RETRY_MAX_ATTEMPTS", "3")
    provider = _RecoveringProvider()
    _patch_provider(monkeypatch, provider)

    job = _run(db_ref)

    assert provider.calls >= 3, f"瞬时超时未重试：仅调用 {provider.calls} 次"
    assert job["status"] == "complete", job
    assert "orders" in _enriched_tables()


# ── NFR-T5 重试退避（预期红：立即重打，无退避）──────────────────────────────


class _AlwaysTimeoutProvider:
    model = "fake-enricher"

    def __init__(self):
        self.calls = 0

    def generate_typed(self, prompt, schema, *, temperature=0, max_retries=1):
        self.calls += 1
        raise TimeoutError("gateway timeout")


def test_nfr_t5_retries_back_off_instead_of_hammering(monkeypatch, tmp_path):
    """重试之间存在指数退避等待（至少两次重试，延迟有增长）。"""
    db_ref, source_key = _setup(monkeypatch, tmp_path)
    _seed_table("orders", ["status"], db_ref=db_ref, source_key=source_key)
    base = 0.01
    monkeypatch.setenv("KNOWLEDGE_SCHEMA_RETRY_BASE_S", str(base))
    monkeypatch.setenv("KNOWLEDGE_SCHEMA_RETRY_CAP_S", "1")
    monkeypatch.setenv("KNOWLEDGE_SCHEMA_RETRY_MAX_ATTEMPTS", "4")
    _patch_provider(monkeypatch, _AlwaysTimeoutProvider())

    sleeps: list[float] = []
    monkeypatch.setattr(time, "sleep", lambda delay: sleeps.append(delay))

    _run(db_ref)

    assert len(sleeps) >= 3, f"重试间无退避等待：{sleeps}"
    assert all(delay > 0 for delay in sleeps), sleeps
    assert max(sleeps) > min(sleeps), f"退避未递增：{sleeps}"
    assert sum(sleeps) >= base * 3.5, f"退避总量过小：{sleeps}"


# ── NFR-T6 连续权限错误熔断（预期红：无熔断）────────────────────────────────


def test_nfr_t6_breaker_stops_after_consecutive_permission_errors(monkeypatch, tmp_path):
    """同类持久错误连续出现即提前终止，不逐表烧预算。"""
    db_ref, source_key = _setup(monkeypatch, tmp_path)
    tables = [f"t{index:02d}" for index in range(10)]
    for table in tables:
        _seed_table(table, ["status"], db_ref=db_ref, source_key=source_key)
    monkeypatch.setenv("KNOWLEDGE_SCHEMA_BREAKER_THRESHOLD", "5")
    _patch_provider(monkeypatch, _StaticProvider())

    attempted: list[str] = []

    def fake_enrich(_provider, _ref, table, _assets):
        attempted.append(table)
        raise PermissionError("permission denied by source")

    monkeypatch.setattr(schema_enrichment, "_enrich_table", fake_enrich)

    job = _run(db_ref)

    assert len(attempted) < len(tables), f"熔断未生效：尝试了全部 {len(attempted)} 张表"
    assert job["status"] == "failed", job
    assert "熔断" in job["error"], job


# ── NFR-T7 部分成功状态（预期红：现为 complete）─────────────────────────────


def test_nfr_t7_partial_status_when_some_tables_fail(monkeypatch, tmp_path):
    """部分表失败时状态为 partial，不再伪装 complete。"""
    db_ref, source_key = _setup(monkeypatch, tmp_path)
    _seed_table("orders", ["status"], db_ref=db_ref, source_key=source_key)
    _seed_table("payments", ["channel"], db_ref=db_ref, source_key=source_key)
    _patch_provider(monkeypatch, _StaticProvider())

    def fake_enrich(_provider, _ref, table, _assets):
        if table == "orders":
            raise PermissionError("permission denied by source")
        return []

    monkeypatch.setattr(schema_enrichment, "_enrich_table", fake_enrich)

    job = _run(db_ref)

    assert job["status"] == "partial", job
    assert job["failed_tables"], job


# ── NFR-T8 超时后重跑（预期绿：pending 过滤只处理未深化表）──────────────────


class _TableAwareProvider:
    model = "fake-enricher"

    def __init__(self, failing_table: str = ""):
        self.failing_table = failing_table
        self.prompts: list[str] = []

    def generate_typed(self, prompt, schema, *, temperature=0, max_retries=1):
        self.prompts.append(prompt)
        if self.failing_table and f"Table: {self.failing_table}" in prompt:
            raise TimeoutError("transient gateway timeout")
        return EnrichmentResult(columns=[])


def test_nfr_t8_rerun_only_enriches_pending_tables(monkeypatch, tmp_path):
    """首跑一张表超时失败，重跑只处理未 enriched 的表。"""
    db_ref, source_key = _setup(monkeypatch, tmp_path)
    _seed_table("orders", ["status"], db_ref=db_ref, source_key=source_key)
    _seed_table("payments", ["channel"], db_ref=db_ref, source_key=source_key)

    first = _TableAwareProvider(failing_table="payments")
    _patch_provider(monkeypatch, first)
    _run(db_ref)
    assert _enriched_tables() == {"orders"}

    second = _TableAwareProvider()
    _patch_provider(monkeypatch, second)
    job = _run(db_ref)

    assert len(second.prompts) == 1, second.prompts
    assert "Table: payments" in second.prompts[0]
    assert _enriched_tables() == {"orders", "payments"}
    assert job["tables_total"] == 1


# ── NFR-T9 失败分类（预期绿：_public_error）──────────────────────────────────


@pytest.mark.parametrize(
    ("exc", "reason"),
    [
        (TimeoutError("timed out"), "timeout"),
        (PermissionError("denied"), "permission_denied"),
        (ConnectionError("refused"), "connection_failed"),
    ],
)
def test_nfr_t9_failure_taxonomy(exc, reason):
    message = schema_enrichment._public_error(exc)
    assert reason in message, message


# ── NFR-T10 表间取消（预期绿：cooperative cancel）───────────────────────────


class _CancelAfterFirstProvider:
    model = "fake-enricher"

    def __init__(self):
        self.calls = 0

    def generate_typed(self, prompt, schema, *, temperature=0, max_retries=1):
        self.calls += 1
        if self.calls == 1:
            assert schema_enrichment.cancel(WORKSPACE) == {"status": "cancelling"}
        return EnrichmentResult(columns=[])


def test_nfr_t10_cancel_keeps_completed_tables(monkeypatch, tmp_path):
    """取消后状态 cancelled，已完成表保留，可续跑。"""
    db_ref, source_key = _setup(monkeypatch, tmp_path)
    for table in ("aaa", "bbb", "ccc"):
        _seed_table(table, ["status"], db_ref=db_ref, source_key=source_key)
    provider = _CancelAfterFirstProvider()
    _patch_provider(monkeypatch, provider)

    job = _run(db_ref)

    assert job["status"] == "cancelled", job
    assert provider.calls == 1
    assert _enriched_tables() == {"aaa"}
    assert "可重试续跑" in job["error"], job


# ── 表结构发现阶段的取消 / 预算 / 缓存复用 ──────────────────────────────────


def test_schema_discovery_respects_deadline_cancel_and_reflection_cache(monkeypatch, tmp_path):
    """发现阶段逐表检查取消与任务预算，并复用任务内反射缓存避免重复反射。"""
    from types import SimpleNamespace

    prepare_metadata_db(monkeypatch, tmp_path)
    reflected: list[str] = []
    tables = ["notes", "other"]

    def schema(_ref, table):
        reflected.append(table)
        return {"table": table, "columns": [{"name": "region", "type": "TEXT", "pk": False}]}

    fake = SimpleNamespace(tables=lambda _ref: {"tables": list(tables)}, schema=schema)
    from dataswarm.knowledge.engine.common import db as dataagent_db

    monkeypatch.setattr(dataagent_db, "db_connector", fake)
    ref = f"sqlite://{(tmp_path / 'discover.db').as_posix()}"

    # 预算已过：不进入表结构反射
    assert schema_enrichment._pending_tables("", ref, deadline=time.monotonic() - 1) == {}
    assert reflected == []

    # 取消回调在逐表循环生效：前一张发现后停止
    groups = schema_enrichment._pending_tables(
        "",
        ref,
        stop=lambda: len(reflected) >= 1,
    )
    assert reflected == ["notes"]
    assert list(groups) == ["notes"]

    # 任务内反射缓存复用：derive 反射过的表在发现阶段不再反射
    reflected.clear()
    from dataswarm.knowledge.engine.knowledge.schema_candidates import derive_candidates

    cache: dict[str, list[dict]] = {}
    assert derive_candidates(ref, source_id="src-cache", schema_cache=cache)["created_count"] == 0
    assert reflected == ["notes", "other"]
    groups = schema_enrichment._pending_tables(
        lifecycle.source_key(ref),
        ref,
        schema_cache=cache,
    )
    assert reflected == ["notes", "other"]
    assert sorted(groups) == ["notes", "other"]
    assert all(assets == [] for assets in groups.values())
