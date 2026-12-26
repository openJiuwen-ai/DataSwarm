# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""schema_enrichment —— 知识派生任务（L1 正则 + L2 LLM 深化）的测试。"""

from __future__ import annotations

import time
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

from dataswarm.knowledge.engine.knowledge import schema_enrichment, store
from dataswarm.knowledge.engine.knowledge.schema_enrichment import EnrichedColumn, EnrichmentResult

_TABLES = {
    "orders": [
        {"name": "order_id", "type": "BIGINT", "null": False, "pk": True},
        {"name": "order_status", "type": "VARCHAR(32)", "null": True, "pk": False},
        {"name": "customer_name", "type": "VARCHAR(64)", "null": True, "pk": False},
        {"name": "refund_reason", "type": "VARCHAR(128)", "null": True, "pk": False},
        {"name": "order_dt", "type": "VARCHAR(16)", "null": True, "pk": False},
    ],
}


class FakeProvider:
    model = "fake-derive-model"

    def __init__(self, results, delay=0.0):
        self.results = list(results)
        self.prompts: list[str] = []
        self.delay = delay

    def generate_typed(self, prompt, schema, *, temperature=0, max_retries=1):
        self.prompts.append(prompt)
        if self.delay:
            time.sleep(self.delay)
        return self.results.pop(0)


def _prepare(monkeypatch, tmp_path: Path):
    from dataswarm.knowledge.engine.knowledge import lifecycle
    from dataswarm.knowledge.engine.datasource import access
    from dataswarm.knowledge.engine.datasource import store as source_store

    monkeypatch.setattr(lifecycle, "_TARGETS", {})
    refs = {}

    def resolve_source(source_id, db_ref="", workspace_id=None):
        if not source_id:
            pytest.fail("knowledge derivation requires source_id")
        refs[source_id] = db_ref
        from dataswarm.knowledge.engine.common.meta_db import _connect, _exec, _fetch_one_dict

        conn = _connect()
        try:
            if not _fetch_one_dict(conn, "SELECT source_id FROM dw_datasources WHERE source_id=?", (source_id,)):
                _exec(conn, "INSERT INTO dw_datasources "
                      "(source_id,workspace_id,physical_key,source_type,config,db_ref,created_at,updated_at) "
                      "VALUES (?,?,?,?,?,?,?,?)",
                (source_id, "ws-test", lifecycle.source_key(db_ref), "mysql", "{}", db_ref, "now", "now"))
                conn.commit()
        finally:
            conn.close()
        return SimpleNamespace(row={"db_ref": db_ref})

    monkeypatch.setattr(access, "resolve_source", resolve_source)
    monkeypatch.setattr(source_store, "find_local_source", lambda source_id, workspace_id=None: {
        "source_id": source_id, "binding_generation": 1,
        "physical_key": lifecycle.source_key(refs[source_id])})
    monkeypatch.setenv("MYSQL_HOST", "test-host")
    db_path = tmp_path / "enrichment.db"
    monkeypatch.setenv("JIUWENSWARM_ORCH_DB", f"sqlite://{db_path}")
    monkeypatch.setenv(
        "JIUWENSWARM_DEPLOY_SCHEMA_DIR",
        str(Path(__file__).resolve().parents[3] / "deploy" / "schema"),
    )
    from dataswarm.knowledge.engine.common.schema.ensure import ensure_system_schema

    ensure_system_schema(f"sqlite://{db_path}")
    monkeypatch.setattr(store, "_workspace", lambda: "ws-test")
    # 默认关闭表级实体派生：本文件的用例验证列级候选的深化与发布机制，
    # 表级实体候选由 test_table_entity_* 用例单独开启覆盖
    real_flags = schema_enrichment._source_flags
    monkeypatch.setattr(
        schema_enrichment,
        "_source_flags",
        lambda *args, **kwargs: {**real_flags(*args, **kwargs), "derive_entities": False},
    )
    # 后台线程无请求上下文：绕过真实 workspace 注册表
    monkeypatch.setattr("dataswarm.knowledge.engine.common.workspace_context.set_current", lambda _wid: None)
    monkeypatch.setattr("dataswarm.knowledge.engine.common.workspace_context.reset", lambda _token: None)
    monkeypatch.setattr("dataswarm.knowledge.engine.common.workspace_context.resolve",
                        lambda ws: SimpleNamespace(workspace_id=ws, business_db_ref="sqlite:///A.db"))
    fake = SimpleNamespace(
        tables=lambda _ref: {"tables": list(_TABLES)},
        schema=lambda _ref, table: {"table": table, "columns": _TABLES.get(table, [])},
        # 统一取样入口（能力分流在 db_connector.sample_rows 内，fake 直接给结果）
        sample_rows=lambda _ref, table, limit=100: {
            "columns": ["order_status", "customer_name", "refund_reason", "order_dt"],
            "rows": [
                ["delivered", "张三", "七天无理由", "2026-01-01"],
                ["canceled", "李四", "质量问题", "2026-01-02"],
            ],
        },
        query=lambda _ref, sql, params=None, limit=None: {
            "columns": ["order_status", "customer_name", "refund_reason", "order_dt"],
            "rows": [
                ["delivered", "张三", "七天无理由", "2026-01-01"],
                ["canceled", "李四", "质量问题", "2026-01-02"],
            ],
        },
    )
    from dataswarm.knowledge.engine.common import db as dataagent_db

    monkeypatch.setattr(dataagent_db, "db_connector", fake)
    schema_enrichment._JOBS.clear()
    return fake


def _patch_provider(monkeypatch, provider):
    from dataswarm.knowledge.engine.knowledge import extraction_llm

    monkeypatch.setattr(extraction_llm, "build_default_provider", lambda: provider)


def _wait_job(timeout=5.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        job = schema_enrichment.job_status("ws-test")
        if job and job["status"] in {"complete", "failed", "timeout"}:
            return job
        time.sleep(0.02)
    return schema_enrichment.job_status("ws-test")


def test_multisource_jobs_keep_independent_status_and_generation(monkeypatch, tmp_path):
    from dataswarm.knowledge.engine.knowledge import lifecycle

    _prepare(monkeypatch, tmp_path)
    queued = []

    class DeferredThread:
        def __init__(self, *, target, args, **_kwargs):
            queued.append((target, args))

        def start(self):
            pass

    monkeypatch.setattr(schema_enrichment.threading, "Thread", DeferredThread)
    assert schema_enrichment.submit("ws-test", db_ref="mysql://source_a", source_id="src-a") == {"status": "queued"}
    assert schema_enrichment.submit("ws-test", db_ref="mysql://source_b", source_id="src-b") == {"status": "queued"}
    assert len(queued) == 2
    assert lifecycle.is_current(schema_enrichment._job_key("ws-test", "src-a"), queued[0][1][3])
    assert lifecycle.is_current(schema_enrichment._job_key("ws-test", "src-b"), queued[1][1][3])
    assert schema_enrichment.cancel("ws-test", "src-a") == {"status": "cancelling"}
    assert schema_enrichment.job_status("ws-test", "src-a")["cancel_requested"]
    assert not schema_enrichment.job_status("ws-test", "src-b")["cancel_requested"]


def test_registered_source_derives_without_default_binding(monkeypatch, tmp_path):
    """真实空间/源登记与 SQLite 反射贯通；缺源和跨空间请求仍拒绝。"""
    from dataswarm.knowledge.engine.access import db_connector
    from dataswarm.knowledge.engine.access.connectors.errors import QueryValidationError, SourceNotFoundError
    from dataswarm.knowledge.engine.common import workspace_context, workspace_store
    from dataswarm.knowledge.engine.datasource import store as source_store
    from dataswarm.knowledge.engine.knowledge import lifecycle

    monkeypatch.setenv("JIUWENSWARM_DATA_DIR", str(tmp_path))
    for key in ("JIUWENSWARM_ORCH_DB", "JIUWENSWARM_DATASOURCE_DB", "JIUWENSWARM_WORKSPACE_ID"):
        monkeypatch.delenv(key, raising=False)
    config = tmp_path / "datasource.yaml"
    config.write_text("{}\n", encoding="utf-8")
    monkeypatch.setattr(workspace_context, "_config_path", lambda: config)
    monkeypatch.setattr(db_connector, "_DATASOURCE_CONFIG", config)
    monkeypatch.setattr(lifecycle, "_TARGETS", {})
    monkeypatch.setattr(schema_enrichment, "_JOBS", {})
    workspace_store.create_workspace("Owner", workspace_id="ws-test")
    workspace_store.create_workspace("Other", workspace_id="ws-other")
    assert workspace_context.resolve("ws-test").business_db_ref == ""
    business = tmp_path / "business.db"
    with sqlite3.connect(business) as connection:
        connection.execute("CREATE TABLE orders (order_status TEXT)")
    source_store.insert_source("orders", "sqlite", "Orders",
                               {"path": str(business), "auto_enrich": True, "auto_publish": False},
                               f"sqlite://{business}", workspace_id="ws-test")
    _patch_provider(
        monkeypatch,
        FakeProvider(
            [
                EnrichmentResult(
                    columns=[
                        EnrichedColumn(
                            column="order_status",
                            definition="订单履约生命周期状态",
                            zh_name="订单状态",
                        )
                    ]
                )
            ]
        ),
    )
    token = workspace_context.set_current(None)
    try:
        with pytest.raises(QueryValidationError, match="source_id is required"):
            schema_enrichment.submit("ws-test")
        with pytest.raises(SourceNotFoundError):
            schema_enrichment.submit("ws-other", source_id="orders")
        assert schema_enrichment.submit("ws-test", source_id="orders") == {"status": "queued"}
        job = _wait_job()
        assert job["status"] == "complete", job
        status = schema_enrichment.derivation_status("ws-test", "orders")
        assert status["candidates"] == status["enriched"] == 1
        assert workspace_context.resolve("ws-test").business_db_ref == ""
    finally:
        workspace_context.reset(token)


def _entity_flags(*_args, **_kwargs):
    return {"auto_enrich": True, "auto_publish": False, "derive_entities": True}


@pytest.mark.parametrize("echoed", ["src-1.orders", "src-1.orders [TABLE]", "orders [table]", "[TABLE]"])
def test_table_entity_is_named_by_the_model_in_the_same_call(monkeypatch, tmp_path, echoed):
    """表级实体候选与列级候选在同一次模型调用里深化：提示词标明它代表整张表，名称和定义取自模型。

    模型回写这一行的名称并不稳定：可能带 [TABLE] 标记、只写标记或只写表名。表级结果
    按位置对应（不属于任何已知列的结果），不依赖回写的名称。
    """
    _prepare(monkeypatch, tmp_path)
    monkeypatch.setattr(schema_enrichment, "_source_flags", _entity_flags)
    provider = FakeProvider(
        [
            EnrichmentResult(
                columns=[
                    EnrichedColumn(column=echoed, definition="一笔客户交易请求，每行一张订单", zh_name="订单"),
                    EnrichedColumn(column="order_status", definition="订单履约生命周期状态", zh_name="订单状态"),
                    EnrichedColumn(column="customer_name", definition="下单客户姓名"),
                    EnrichedColumn(column="refund_reason", definition="退款原因"),
                ]
            )
        ]
    )
    _patch_provider(monkeypatch, provider)

    assert schema_enrichment.submit("ws-test", db_ref="mysql://biz", source_id="src-1") == {"status": "queued"}
    job = _wait_job()
    assert job["status"] == "complete", job

    prompt = provider.prompts[0]
    # 表级候选排在列清单最前并带专门说明，不会被当成一个同名的列
    assert "- src-1.orders [TABLE]" in prompt
    assert "A line marked [TABLE] stands for the table itself" in prompt
    assert prompt.index("[TABLE]") < prompt.index("- order_status")

    assets = {a["source"]["schema"]["column"]: a for a in store.list_assets()}
    assert len(assets) == 5
    entity = assets[""]
    assert entity["title"] == "订单"
    assert entity["content"] == "一笔客户交易请求，每行一张订单"
    assert entity["source"]["schema"]["rule"] == "entity"
    assert entity["scope"] == {"table_ids": ["orders"], "source_ids": ["src-1"]}
    assert assets["order_status"]["title"] == "订单状态"


def test_table_entity_without_a_model_definition_keeps_its_template(monkeypatch, tmp_path):
    """模型没有为这张表给出定义：表级候选保留模板原文，没有任何被深化或被发布的痕迹。"""
    _prepare(monkeypatch, tmp_path)
    monkeypatch.setattr(schema_enrichment, "_source_flags", _entity_flags)
    provider = FakeProvider(
        [
            EnrichmentResult(
                columns=[
                    EnrichedColumn(column="order_status", definition="订单履约生命周期状态", zh_name="订单状态"),
                    EnrichedColumn(column="customer_name", definition="下单客户姓名"),
                    EnrichedColumn(column="refund_reason", definition="退款原因"),
                ]
            )
        ]
    )
    _patch_provider(monkeypatch, provider)

    schema_enrichment.submit("ws-test", db_ref="mysql://biz", source_id="src-1")
    job = _wait_job()
    assert job["status"] == "complete", job

    assets = {a["source"]["schema"]["column"]: a for a in store.list_assets()}
    entity = assets[""]
    assert entity["status"] == "candidate"
    assert entity["title"] == "src-1.orders"
    assert entity["content"].startswith("疑似业务实体（schema 推断）：")
    # 标记为已处理，重试时不会反复送审
    assert entity["source"]["enriched"]


@pytest.mark.parametrize("business_db_ref", ["", "sqlite:///A.db"])
def test_submit_runs_derive_then_enrich(monkeypatch, tmp_path, business_db_ref):
    """完整任务：L1 派生 4 条候选 → L2 每表一次 LLM → 定义/同义词/深化标记落库。

    LLM 判定无业务概念而跳过的列（order_dt 缺席输出）保留 L1 原始描述，
    仍标记已深化——不硬编定义、不反复重试。
    """
    _prepare(monkeypatch, tmp_path)
    # 多源空间不设置默认业务库；已有 source_id 必须照常完成派生和深化。
    monkeypatch.setattr("dataswarm.knowledge.engine.common.workspace_context.resolve",
                        lambda ws: SimpleNamespace(workspace_id=ws, business_db_ref=business_db_ref))
    provider = FakeProvider(
        [
            EnrichmentResult(
                columns=[
                    EnrichedColumn(
                        column="order_status",
                        definition="订单履约生命周期状态",
                        zh_name="订单状态",
                        synonyms=["履约状态"],
                    ),
                    # metric_hint 并入是行为锁：L1 已不派生数值候选（2026-11-02），
                    # 输出值直接给口径，验证 L2 不丢口径建议
                    EnrichedColumn(
                        column="customer_name",
                        definition="下单客户姓名",
                        metric_hint="COUNT(DISTINCT customer_name)，按天聚合",
                    ),
                    EnrichedColumn(column="refund_reason", definition="退款原因"),
                ]
            )
        ]
    )
    _patch_provider(monkeypatch, provider)

    result = schema_enrichment.submit("ws-test", db_ref="mysql://biz", source_id="src-1")
    assert result == {"status": "queued"}
    job = _wait_job()
    assert job["status"] == "complete", job
    assert job["tables_total"] == 1 and job["tables_done"] == 1

    assets = {a["source"]["schema"]["column"]: a for a in store.list_assets()}
    assert len(assets) == 4
    status_col = assets["order_status"]
    assert status_col["title"] == "订单状态"
    assert status_col["content"] == "订单履约生命周期状态"
    assert "synonyms" not in status_col["source"]
    assert status_col["source"]["enriched"]["model"] == "fake-derive-model"
    assert status_col["source"]["enriched"]["version"] == "schema-enricher-v2"
    # 口径建议并入候选内容
    assert "COUNT(DISTINCT customer_name)" in assets["customer_name"]["content"]
    assert assets["customer_name"]["title"] == "src-1.orders.customer_name"
    # 提示词带样例值锚（防幻觉证据）
    # No published profile exists: do not perform fresh sampling or send customer names.
    assert "张三" not in provider.prompts[0]
    # LLM 跳过的列：保留 L1 原始描述，仍标记已深化（一次判定不重试）
    skipped = assets["order_dt"]
    assert skipped["title"] == "src-1.orders.order_dt"
    assert skipped["content"].startswith("疑似时间维度")
    assert skipped["source"]["enriched"]["model"] == "fake-derive-model"

    status = schema_enrichment.derivation_status("ws-test")
    assert status["candidates"] == 4 and status["enriched"] == 4
    assert status["status"] == "complete"


def test_build_prompt_carries_skip_and_disambiguation_rules():
    """提示词携带跳过规则（纯技术列不硬编）与实体消歧规则（同名列跨表不冲突）。"""
    prompt = schema_enrichment._build_prompt(
        "orders",
        [
            {"column": "order_status", "column_type": "VARCHAR(32)"},
            {"column": "phone", "column_type": "VARCHAR(20)"},
        ],
        {"order_status": ["delivered"], "phone": ["13800001234"]},
    )
    assert "SKIP columns" in prompt and "omit them from the output entirely" in prompt
    assert "never a bare 手机号" in prompt
    assert "Leave synonyms empty" in prompt
    assert "Table: orders" in prompt
    assert "- phone VARCHAR(20) — samples: 13800001234" in prompt


def test_pending_tables_excludes_touched_candidates(monkeypatch, tmp_path):
    """治理不变量：已深化 / 已编辑（revision>1）/ 已评审的候选不会被深化任务选中。"""
    from dataswarm.knowledge.engine.knowledge.schema_candidates import column_candidate_data

    _prepare(monkeypatch, tmp_path)
    identity = schema_enrichment.lifecycle.source_key("mysql://biz")
    assets = {}
    for column, kind in (
        ("order_status", "dimension"),
        ("customer_name", "dimension"),
        ("refund_reason", "dimension"),
        ("order_dt", "time"),
    ):
        assets[column] = store.create_candidate(
            column_candidate_data(
                "orders",
                column,
                "VARCHAR(32)",
                kind,
                source_id="src-1",
                identity=identity,
                db_ref="mysql://biz",
                content="疑似业务维度（schema 推断）：待确认",
            )
        )
    # 人工编辑（revision 递增）
    store.update_candidate(assets["order_status"]["asset_id"], {"content": "人工定义"})
    # 人工评审（approve）
    store.transition(assets["customer_name"]["asset_id"], "approve")
    # 已深化标记（模拟上一轮任务写回）
    store.update_candidate(
        assets["refund_reason"]["asset_id"],
        {
            "source": {
                **assets["refund_reason"]["source"],
                "enriched": {"model": "m", "at": "t", "version": "v1"},
            }
        },
    )
    pending = schema_enrichment._pending_tables()
    assert [asset["source"]["schema"]["column"] for assets_list in pending.values() for asset in assets_list] == [
        "order_dt"
    ]
    # 已编辑候选内容保持人工版本
    assert store.get_asset(assets["order_status"]["asset_id"])["content"] == "人工定义"


@pytest.mark.parametrize("zh_name", ["", "   ", "名" * 513])
def test_enrichment_keeps_physical_title_when_zh_name_is_unusable(monkeypatch, tmp_path, zh_name):
    from dataswarm.knowledge.engine.knowledge.schema_candidates import column_candidate_data

    _prepare(monkeypatch, tmp_path)
    identity = schema_enrichment.lifecycle.source_key("mysql://biz")
    asset = store.create_candidate(
        column_candidate_data(
            "orders",
            "order_status",
            "VARCHAR(32)",
            "time",
            source_id="src-1",
            identity=identity,
            db_ref="mysql://biz",
            content="疑似时间维度（schema 推断）：order_status",
        )
    )
    provider = FakeProvider(
        [
            EnrichmentResult(
                columns=[
                    EnrichedColumn(
                        column="order_status",
                        definition="订单状态定义",
                        zh_name=zh_name,
                        synonyms=["状态"],
                    ),
                ]
            )
        ]
    )

    schema_enrichment._enrich_table(provider, "mysql://biz", "orders", [asset])

    updated = store.get_asset(asset["asset_id"])
    assert updated["title"] == "src-1.orders.order_status"
    assert updated["content"] == "订单状态定义"
    assert "synonyms" not in updated["source"]


def test_same_named_columns_use_distinct_business_titles_after_enrichment(monkeypatch, tmp_path):
    from dataswarm.knowledge.engine.knowledge.schema_candidates import column_candidate_data

    _prepare(monkeypatch, tmp_path)
    tables = {
        "customers": [{"name": "name", "type": "VARCHAR(64)", "pk": False}],
        "sellers": [{"name": "name", "type": "VARCHAR(64)", "pk": False}],
    }
    from dataswarm.knowledge.engine.common import db as dataagent_db

    dataagent_db.db_connector.tables = lambda _ref: {"tables": list(tables)}
    dataagent_db.db_connector.schema = lambda _ref, table: {
        "table": table,
        "columns": tables[table],
    }
    # 取样统一走 sample_rows（能力分流在 db_connector 内），按表名分支给样例值
    dataagent_db.db_connector.sample_rows = lambda _ref, table, limit=100: {
        "columns": ["name"],
        "rows": [["张三"]] if table == "customers" else [["甲公司"]],
    }
    identity = schema_enrichment.lifecycle.source_key("mysql://biz")
    for table in ("customers", "sellers"):
        store.create_candidate(
            column_candidate_data(
                table,
                "name",
                "VARCHAR(64)",
                "dimension",
                source_id="src-1",
                identity=identity,
                db_ref="mysql://biz",
                content="疑似业务维度（schema 推断）：name",
            )
        )
    provider = FakeProvider(
        [
            EnrichmentResult(
                columns=[
                    EnrichedColumn(
                        column="name",
                        definition="购买商品的消费者姓名",
                        zh_name="消费者姓名",
                        synonyms=["姓名"],
                    )
                ]
            ),
            EnrichmentResult(
                columns=[
                    EnrichedColumn(
                        column="name",
                        definition="提供商品的销售商名称",
                        zh_name="销售商名称",
                        synonyms=["姓名"],
                    )
                ]
            ),
        ]
    )

    for table, assets in schema_enrichment._pending_tables().items():
        schema_enrichment._enrich_table(provider, "mysql://biz", table, assets)

    assets = store.list_assets()
    assert {asset["title"] for asset in assets} == {"消费者姓名", "销售商名称"}
    assert all("synonyms" not in asset["source"] for asset in assets)
    assert all(store.conflicts(asset) == [] for asset in assets)


def test_same_business_title_with_different_definitions_still_conflicts(monkeypatch, tmp_path):
    from dataswarm.knowledge.engine.knowledge.schema_candidates import column_candidate_data

    _prepare(monkeypatch, tmp_path)
    tables = {
        "customers": [{"name": "name", "type": "VARCHAR(64)", "pk": False}],
        "sellers": [{"name": "name", "type": "VARCHAR(64)", "pk": False}],
    }
    from dataswarm.knowledge.engine.common import db as dataagent_db

    dataagent_db.db_connector.tables = lambda _ref: {"tables": list(tables)}
    dataagent_db.db_connector.schema = lambda _ref, table: {
        "table": table,
        "columns": tables[table],
    }
    dataagent_db.db_connector.sample_rows = lambda _ref, table, limit=100: {
        "columns": ["name"],
        "rows": [["sample"]],
    }
    identity = schema_enrichment.lifecycle.source_key("mysql://biz")
    for table in ("customers", "sellers"):
        store.create_candidate(
            column_candidate_data(
                table,
                "name",
                "VARCHAR(64)",
                "dimension",
                source_id="src-1",
                identity=identity,
                db_ref="mysql://biz",
                content="疑似业务维度（schema 推断）：name",
            )
        )
    provider = FakeProvider(
        [
            EnrichmentResult(
                columns=[
                    EnrichedColumn(
                        column="name",
                        definition="消费者联系人姓名",
                        zh_name="联系人姓名",
                    )
                ]
            ),
            EnrichmentResult(
                columns=[
                    EnrichedColumn(
                        column="name",
                        definition="销售商联系人姓名",
                        zh_name="联系人姓名",
                    )
                ]
            ),
        ]
    )

    for table, assets in schema_enrichment._pending_tables().items():
        schema_enrichment._enrich_table(provider, "mysql://biz", table, assets)

    assets = store.list_assets()
    assert {asset["title"] for asset in assets} == {"联系人姓名"}
    assert all(store.conflicts(asset)[0]["kind"] == "document_definition_conflict" for asset in assets)


def test_sample_rows_routes_by_source_capability(monkeypatch):
    """取样能力分流（redis 派生失败回归）：sampled 引擎走 codec.scan_rows，
    SQL 引擎维持 SELECT *——redis 逻辑表名 hash:pattern 裸拼进 SQL 会
    sqlglot 解析失败，必须走 scan 通道。"""
    from dataswarm.knowledge.engine.access import db_connector as dbc

    calls: dict = {}
    monkeypatch.setattr(dbc, "_saved_source_spec", lambda db_ref, spec=None: {**(spec or {})})

    def fake_scan(self, spec, table, limit):
        calls["scan"] = {"table": table, "limit": limit}
        return {"columns": ["a"], "rows": [[1]]}

    def fake_query(ref, sql, params=None, limit=None):
        calls["sql"] = {"sql": sql, "limit": limit}
        return {"columns": ["a"], "rows": [[1]]}

    monkeypatch.setattr(dbc.RedisRefCodec, "scan_rows", fake_scan)
    monkeypatch.setattr(dbc, "query", fake_query)

    assert dbc.sample_rows("redis://127.0.0.1:6379/0", "hash:order:*", limit=5)["columns"] == ["a"]
    assert calls["scan"] == {"table": "hash:order:*", "limit": 5}
    assert dbc.sample_rows("sqlite:///tmp/x.db", "orders", limit=5)["columns"] == ["a"]
    assert calls["sql"] == {"sql": "SELECT * FROM orders", "limit": 5}


def test_enrich_failure_records_reason(monkeypatch, tmp_path):
    """单表失败隔离但必须留因：failed_tables 带 异常类型+消息，不再只见表名。"""
    _prepare(monkeypatch, tmp_path)
    _patch_provider(monkeypatch, FakeProvider([EnrichmentResult(columns=[])]))

    def boom(*args, **kwargs):
        raise RuntimeError("scan 通道不可用")

    monkeypatch.setattr(schema_enrichment, "_enrich_table", boom)
    schema_enrichment.submit("ws-test", db_ref="mysql://biz", source_id="src-1")
    job = _wait_job()
    assert job["status"] == "failed", job
    assert job["failed_tables"] == ["orders: " + schema_enrichment._public_error(RuntimeError("scan 通道不可用"))]
    assert "orders" in job["error"]


def test_timeout_stops_enrichment_and_keeps_partial(monkeypatch, tmp_path):
    """任务级超时：逐表检查 deadline，超时保留已完成部分，状态可重试续跑。"""
    _prepare(monkeypatch, tmp_path)
    tables = dict(_TABLES)
    tables["payments"] = [
        {"name": "pay_id", "type": "BIGINT", "null": False, "pk": True},
        {"name": "pay_channel", "type": "VARCHAR(16)", "null": True, "pk": False},
    ]
    tables["shipments"] = [
        {"name": "ship_id", "type": "BIGINT", "null": False, "pk": True},
        {"name": "ship_status", "type": "VARCHAR(16)", "null": True, "pk": False},
    ]
    from dataswarm.knowledge.engine.common import db as dataagent_db

    dataagent_db.db_connector.tables = lambda _ref: {"tables": list(tables)}
    dataagent_db.db_connector.schema = lambda _ref, table: {
        "table": table,
        "columns": tables.get(table, []),
    }
    monkeypatch.setenv("KNOWLEDGE_SCHEMA_ENRICH_TIMEOUT_S", "1")
    provider = FakeProvider(
        [
            EnrichmentResult(
                columns=[
                    EnrichedColumn(column="order_status", definition="订单履约生命周期状态"),
                    EnrichedColumn(column="customer_name", definition="下单客户姓名"),
                    EnrichedColumn(column="refund_reason", definition="退款原因"),
                    EnrichedColumn(column="order_dt", definition="订单日期"),
                    EnrichedColumn(column="pay_channel", definition="支付渠道"),
                    EnrichedColumn(column="ship_status", definition="配送状态"),
                ]
            )
        ]
        * 10,
        delay=0.6,
    )
    _patch_provider(monkeypatch, provider)

    schema_enrichment.submit("ws-test", db_ref="mysql://biz", source_id="src-1")
    job = _wait_job(timeout=20)
    assert job["status"] == "timeout", job
    assert "可重试续跑" in job["error"]
    # 部分成果保留：第 3 张表触发 deadline 前已完成 2 张
    assert job["tables_done"] == 2 and job["tables_total"] == 3
    enriched = sum(1 for a in store.list_assets() if (a.get("source") or {}).get("enriched"))
    assert enriched >= 5  # orders(4) + payments(1) 已深化，shipments 未动


def test_submit_rejects_duplicate_while_running(monkeypatch, tmp_path):
    _prepare(monkeypatch, tmp_path)
    from dataswarm.knowledge.engine.knowledge import lifecycle

    job_key = schema_enrichment._job_key("ws-test", "src-1")
    generation = lifecycle.select(job_key, lifecycle.source_key("mysql://biz"))
    schema_enrichment._JOBS[job_key] = {
        "status": "running",
        "phase": "enrich",
        "generation": generation,
    }
    assert schema_enrichment.submit("ws-test", db_ref="mysql://biz", source_id="src-1") == {"status": "already_running"}


def test_cancel_stops_enrichment_and_keeps_partial(monkeypatch, tmp_path):
    """取消：cooperative 标志逐表检查，当前表完成后停止；已完成部分保留可续跑。

    取消与超时同语义——任务落 cancelled 终态，重试不被 already_running 拒绝。
    """
    _prepare(monkeypatch, tmp_path)
    tables = dict(_TABLES)
    tables["payments"] = [
        {"name": "pay_id", "type": "BIGINT", "null": False, "pk": True},
        {"name": "pay_channel", "type": "VARCHAR(16)", "null": True, "pk": False},
    ]
    tables["shipments"] = [
        {"name": "ship_id", "type": "BIGINT", "null": False, "pk": True},
        {"name": "ship_status", "type": "VARCHAR(16)", "null": True, "pk": False},
    ]
    from dataswarm.knowledge.engine.common import db as dataagent_db

    dataagent_db.db_connector.tables = lambda _ref: {"tables": list(tables)}
    dataagent_db.db_connector.schema = lambda _ref, table: {
        "table": table,
        "columns": tables.get(table, []),
    }
    provider = FakeProvider(
        [
            EnrichmentResult(
                columns=[
                    EnrichedColumn(column="order_status", definition="订单履约生命周期状态"),
                    EnrichedColumn(column="customer_name", definition="下单客户姓名"),
                    EnrichedColumn(column="refund_reason", definition="退款原因"),
                    EnrichedColumn(column="order_dt", definition="订单日期"),
                    EnrichedColumn(column="pay_channel", definition="支付渠道"),
                    EnrichedColumn(column="ship_status", definition="配送状态"),
                ]
            )
        ]
        * 10,
        delay=0.6,
    )
    _patch_provider(monkeypatch, provider)

    schema_enrichment.submit("ws-test", db_ref="mysql://biz", source_id="src-1")
    # 等第一张表完成后再取消：验证「表间生效」而非立即中断
    wait_deadline = time.time() + 10
    while time.time() < wait_deadline:
        job = schema_enrichment.job_status("ws-test")
        if job and job.get("tables_done", 0) >= 1:
            break
        time.sleep(0.02)
    assert schema_enrichment.cancel("ws-test") == {"status": "cancelling"}

    job = _wait_job(timeout=20)
    assert job["status"] == "cancelled", job
    assert "可重试续跑" in job["error"]
    # 部分成果保留：至少 1 张表深化完成、但未跑完全部
    enriched = sum(1 for a in store.list_assets() if (a.get("source") or {}).get("enriched"))
    assert 0 < enriched < 8
    # 取消是终态：重试（重新 submit）不被 already_running 拒绝（线程 no-op 防串线程）
    monkeypatch.setattr(schema_enrichment, "_run", lambda *args, **kwargs: None)
    assert schema_enrichment.submit("ws-test", db_ref="mysql://biz", source_id="src-1") == {"status": "queued"}


def test_cancel_without_running_job():
    """无任务 / 已终态时取消返回 not_running。"""
    schema_enrichment._JOBS.clear()
    assert schema_enrichment.cancel("ws-test") == {"status": "not_running"}
    schema_enrichment._JOBS["ws-test"] = {"status": "complete"}
    assert schema_enrichment.cancel("ws-test") == {"status": "not_running"}


# ── 换绑场景（多数据源来回切换）───────────────────────────────────────────────
# 复现用户症状：接入多个数据源、单绑定来回切换后，知识派生表数量不对、派生失败。
# 机制：知识库按 workspace 维度存候选（dw_business_knowledge），换绑不清理
# 旧库 schema_auto 候选；L2 _pending_tables() 不按当前 ref 过滤，旧库未深化
# 候选残留深化清单；_sample_rows 用当前 ref 查旧表名 → 表不存在 → 派生失败。
# 旧候选未深化的常见形态：上一轮任务 L2 失败/超时/取消/未配 LLM（L1 候选
# 已落库、无 enriched 标记）——来回切换时滚动污染下一轮。

_REF_A = "mysql://user@127.0.0.1:3306/db_a"
_REF_B = "mysql://user@127.0.0.1:3307/db_b"

_REBIND_SOURCES = {
    _REF_A: {
        "tables": ["orders"],
        "columns": {
            "orders": [
                {"name": "order_id", "type": "BIGINT", "null": False, "pk": True},
                {
                    "name": "order_status",
                    "type": "VARCHAR(32)",
                    "null": True,
                    "pk": False,
                },
                {
                    "name": "customer_name",
                    "type": "VARCHAR(64)",
                    "null": True,
                    "pk": False,
                },
                {
                    "name": "refund_reason",
                    "type": "VARCHAR(128)",
                    "null": True,
                    "pk": False,
                },
                {"name": "order_dt", "type": "VARCHAR(16)", "null": True, "pk": False},
            ]
        },
        "rows": {"orders": [["delivered", "张三", "七天无理由", "2026-01-01"]]},
    },
    _REF_B: {
        "tables": ["products"],
        "columns": {
            "products": [
                {"name": "product_id", "type": "BIGINT", "null": False, "pk": True},
                {
                    "name": "product_name",
                    "type": "VARCHAR(64)",
                    "null": True,
                    "pk": False,
                },
                {
                    "name": "product_category",
                    "type": "VARCHAR(64)",
                    "null": True,
                    "pk": False,
                },
            ]
        },
        "rows": {"products": [["手机", "数码"]]},
    },
}


def test_job_reflects_each_table_once_across_derive_discovery_and_enrichment(monkeypatch, tmp_path):
    """同一任务内 L1 派生、L2 发现与深化复用表结构反射缓存，每张表只反射一次。"""
    fake = _prepare(monkeypatch, tmp_path)
    tables = {
        "orders": list(_TABLES["orders"]),
        "notes": [{"name": "region", "type": "VARCHAR(32)", "null": True, "pk": False}],
    }
    calls: list[str] = []

    def counting_schema(_ref, table):
        calls.append(table)
        return {"table": table, "columns": tables.get(table, [])}

    fake.tables = lambda _ref: {"tables": list(tables)}
    fake.schema = counting_schema
    _patch_provider(monkeypatch, FakeProvider([EnrichmentResult(columns=[]), EnrichmentResult(columns=[])]))
    schema_enrichment.submit("ws-test", db_ref="mysql://biz", source_id="src-1")
    job = _wait_job()

    assert job["status"] == "complete", job
    assert job["tables_total"] == 2
    # L1 派生反射一次；L2 发现与深化命中任务内缓存，不再重复反射
    assert sorted(calls) == ["notes", "orders"]


def _fake_sample_rows_ref_scoped(ref, table, limit=100):
    """按 ref 分发的样例查询（sample_rows 通道）：表不在当前源 → 模拟连接器「表不存在」。"""
    source = _REBIND_SOURCES[ref]
    if table not in source["rows"]:
        raise RuntimeError(f"Table '{table}' doesn't exist in source {ref}")
    names = [c["name"] for c in source["columns"][table] if not c.get("pk")]
    return {"columns": names, "rows": [list(r) for r in source["rows"][table]]}


def _prepare_rebind(monkeypatch, tmp_path):
    """多源形态的 _prepare：connector 行为按 ref 分发（换绑前后两个库）。"""
    _prepare(monkeypatch, tmp_path)
    from dataswarm.knowledge.engine.common import db as dataagent_db

    fake = dataagent_db.db_connector
    fake.tables = lambda ref: {"tables": list(_REBIND_SOURCES[ref]["tables"])}
    fake.schema = lambda ref, table: {
        "table": table,
        "columns": _REBIND_SOURCES[ref]["columns"][table],
    }
    # 深化取样统一走 sample_rows 通道（上游 49dfbfa12 能力分流）：覆盖 _prepare
    # 的全局假取样，保留「旧表打新库必失败」的保真度
    fake.sample_rows = _fake_sample_rows_ref_scoped
    return fake


def test_two_sources_keep_schema_candidates_visible(monkeypatch, tmp_path):
    from dataswarm.knowledge.engine.knowledge.schema_candidates import derive_candidates

    _prepare_rebind(monkeypatch, tmp_path)
    # L1 只为时间列生成占位：A 库 orders.order_dt 一条；B 库 products 没有时间列
    assert derive_candidates(_REF_A, source_id="src-a")["created_count"] == 1
    assert derive_candidates(_REF_B, source_id="src-b")["created_count"] == 0
    assert len(store.list_assets()) == 1
    assert schema_enrichment.derivation_status("ws-test", "src-a")["candidates"] == 1
    assert schema_enrichment.derivation_status("ws-test", "src-b")["candidates"] == 0


def _patch_provider_missing(monkeypatch):
    """模拟未配置 LLM：build_default_provider 抛 ValueError（L1 已落库、L2 未跑）。"""
    from dataswarm.knowledge.engine.knowledge import extraction_llm

    def _raise():
        raise ValueError("default LLM configuration is required for extraction")

    monkeypatch.setattr(extraction_llm, "build_default_provider", _raise)


def test_rebind_deactivates_previous_source_knowledge(monkeypatch, tmp_path):
    """换绑后派生：旧源候选伪删除，深化清单只含新源表（表数量正确、不失败）。

    绑 A(orders) 派生（L2 因未配 LLM 未跑，候选 4 条未深化）→ 换绑 B 时
    sync_activation 伪删除 A 候选（active=0，读路径不可见）→ L2 深化清单
    只剩 B 的 products，旧表不再打到新库上。原缺陷：pending 含旧库表，
    tables_total 虚高且 _sample_rows 打新库必失败。
    """
    _prepare_rebind(monkeypatch, tmp_path)
    # 阶段 1：绑定 A 派生，L2 未跑（模拟未配 LLM）——候选 1 条（order_dt 时间占位）未深化
    _patch_provider_missing(monkeypatch)
    schema_enrichment.submit("ws-test", db_ref=_REF_A, source_id="src-a")
    job = _wait_job()
    assert job["status"] == "failed", job
    assert len([a for a in store.list_assets() if (a["source"] or {}).get("origin") == "schema_auto"]) == 1

    # 换绑 B：sync_activation（bind 挂点，参数 = 新源完整 ref）伪删除 A 候选
    result = store.sync_activation(_REF_B)
    assert result == {"deactivated": 1, "reactivated": 0}
    # A 候选从读路径消失（召回 / 评审列表 / 计数）
    assert store.list_assets() == []

    # 阶段 2：派生 B（LLM 正常）——深化清单只含 products
    provider_b = FakeProvider(
        [
            EnrichmentResult(
                columns=[
                    EnrichedColumn(column="product_name", definition="商品名称"),
                    EnrichedColumn(column="product_category", definition="商品类目"),
                ]
            )
        ]
    )
    _patch_provider(monkeypatch, provider_b)
    schema_enrichment.submit("ws-test", db_ref=_REF_B, source_id="src-b")
    job = _wait_job()
    assert job["status"] == "complete", job
    assert job["tables_total"] == 1 and job["tables_done"] == 1, job
    assert job["failed_tables"] == [], job
    # 可见候选 = B 的 2 条；计数恢复正确（原缺陷：A+B 全量 6 条）
    assert len(store.list_assets()) == 2
    status = schema_enrichment.derivation_status("ws-test")
    assert status["candidates"] == 2 and status["enriched"] == 2, status
    # 按 source.schema.column 索引（v2 title = 物理全限定名，深化后切中文业务名）
    assets = {a["source"]["schema"]["column"]: a for a in store.list_assets()}
    assert assets["product_name"]["source"]["enriched"]["model"] == "fake-derive-model"


def test_rebind_numeric_source_yields_zero_tables_not_failure(monkeypatch, tmp_path):
    """新库无可派生列时：pending 空转 0/0，不再被残留旧候选拖成 failed。

    原缺陷：换绑「只有数值列」的库，L1 零候选 + 旧库未深化候选残留 →
    全部打新库失败 → status=failed「所有表深化失败」。
    """
    _prepare_rebind(monkeypatch, tmp_path)
    _patch_provider_missing(monkeypatch)
    schema_enrichment.submit("ws-test", db_ref=_REF_A, source_id="src-a")
    assert _wait_job()["status"] == "failed"

    # 换绑到「只有数值列」的 C：L1 零候选，旧候选已伪删除 → pending 空
    ref_c = "mysql://user@127.0.0.1:3308/db_c"
    _REBIND_SOURCES[ref_c] = {
        "tables": ["products"],
        "columns": {
            "products": [
                {"name": "product_id", "type": "BIGINT", "null": False, "pk": True},
                {
                    "name": "price_amount",
                    "type": "DECIMAL(10,2)",
                    "null": True,
                    "pk": False,
                },
                {"name": "stock_qty", "type": "INT", "null": True, "pk": False},
            ]
        },
        "rows": {"products": [[199.0, 5]]},
    }
    assert store.sync_activation(ref_c) == {"deactivated": 1, "reactivated": 0}
    provider_c = FakeProvider([EnrichmentResult(columns=[])])
    _patch_provider(monkeypatch, provider_c)
    schema_enrichment.submit("ws-test", db_ref=ref_c, source_id="src-c")
    job = _wait_job()
    assert job["status"] == "complete", job
    assert job["tables_total"] == 0 and job["failed_tables"] == [], job


def test_rebind_same_named_columns_of_new_source_derive_fresh(monkeypatch, tmp_path):
    """指纹去重只看激活候选：换绑后新库同名表列正常派生。

    原缺陷：_fingerprint 不含源维度，A 库 orders(order_status) 派生过后，
    B 库同名表列被 existing 挡掉（created=0）——新库候选静默丢失。
    修复后伪删除候选不占指纹，B 库同名表列重新派生，db_ref 指向新库。
    """
    _prepare_rebind(monkeypatch, tmp_path)
    from dataswarm.knowledge.engine.knowledge.schema_candidates import derive_candidates

    assert derive_candidates(_REF_A, source_id="src-a")["created_count"] == 1
    # B 库换成与 A 同名同列的 orders 表（业务上是另一张表）
    _REBIND_SOURCES[_REF_B] = _REBIND_SOURCES[_REF_A]
    assert store.sync_activation(_REF_B) == {"deactivated": 1, "reactivated": 0}
    result = derive_candidates(_REF_B, source_id="src-b")
    assert result["created_count"] == 1, result
    assert result["skipped_existing"] == 0, result
    # 可见的是 B 库自己的候选，db_ref 指向 B
    assets = {a["source"]["schema"]["column"]: a for a in store.list_assets()}
    assert len(assets) == 1
    assert assets["order_dt"]["source"]["schema"]["db_ref"] == "mysql:db_b"


def test_rebind_back_reactivates_without_rederiving(monkeypatch, tmp_path):
    """A→B→A 切回：旧源候选激活、派生幂等不重建、已深化状态保留。"""
    _prepare_rebind(monkeypatch, tmp_path)
    from dataswarm.knowledge.engine.knowledge.schema_candidates import derive_candidates

    # 阶段 1：绑 A 派生 + 深化完整
    provider_a = FakeProvider(
        [
            EnrichmentResult(
                columns=[
                    EnrichedColumn(column="order_status", definition="订单履约生命周期状态"),
                    EnrichedColumn(column="customer_name", definition="下单客户姓名"),
                    EnrichedColumn(column="refund_reason", definition="退款原因"),
                    EnrichedColumn(column="order_dt", definition="订单日期"),
                ]
            )
        ]
    )
    _patch_provider(monkeypatch, provider_a)
    schema_enrichment.submit("ws-test", db_ref=_REF_A, source_id="src-a")
    assert _wait_job()["status"] == "complete"

    # 换绑 B：A 候选伪删除
    assert store.sync_activation(_REF_B) == {"deactivated": 4, "reactivated": 0}
    assert store.list_assets() == []

    # 切回 A：候选激活，不丢深化成果
    assert store.sync_activation(_REF_A) == {"deactivated": 0, "reactivated": 4}
    assert len(store.list_assets()) == 4
    # 重新派生幂等：激活的候选占指纹，0 新建
    assert derive_candidates(_REF_A)["created_count"] == 0
    # 已深化的候选不进 pending——L2 空转（断点续跑语义保留）
    assert schema_enrichment._pending_tables() == {}


def test_manual_knowledge_stays_active_across_rebind(monkeypatch, tmp_path):
    """manual / 文档抽取知识与数据源无关：换源伪删除不影响它们。"""
    _prepare_rebind(monkeypatch, tmp_path)
    from dataswarm.knowledge.engine.knowledge.schema_candidates import derive_candidates

    store.create_candidate(
        {
            "asset_type": "term",
            "title": "手工术语",
            "content": "人工录入的业务术语",
            "source": {"origin": "manual"},
            "owner": "tester",
        }
    )
    assert derive_candidates(_REF_A)["created_count"] == 1
    result = store.sync_activation(_REF_B)
    # 只伪删除 schema 派生资产（source_ref 非空）
    assert result == {"deactivated": 1, "reactivated": 0}
    assets = {a["title"] for a in store.list_assets()}
    assert assets == {"手工术语"}


def test_deactivate_source_pseudodeletes_and_rebind_reactivates(monkeypatch, tmp_path):
    """删源 → 知识伪删除（不物理删）；重绑同库源 → 激活。"""
    _prepare_rebind(monkeypatch, tmp_path)
    from dataswarm.knowledge.engine.knowledge.schema_candidates import derive_candidates

    assert derive_candidates(_REF_A)["created_count"] == 1
    assert store.deactivate_source(_REF_A) == {"deactivated": 1}
    assert store.list_assets() == []
    # 重绑同一物理库源：激活
    assert store.sync_activation(_REF_A) == {"deactivated": 0, "reactivated": 1}
    assert len(store.list_assets()) == 1


# ==========================================================================
# 自动发布（数据源 config.auto_publish，缺省开）
# ==========================================================================


def _skip_projections(monkeypatch):
    """glossary 图/向量投影跳掉（真实环境依赖 Neo4j/embedding，与本组测试无关）。"""
    from dataswarm.knowledge.engine.glossary import sync

    monkeypatch.setattr(
        sync,
        "publish_term",
        lambda term, deleted=False: {"graph": {"status": "skipped"}, "vector": {"status": "skipped"}},
    )


def test_auto_publish_unambiguous_candidates_by_default(monkeypatch, tmp_path):
    """缺省开：深化出定义且无歧义的候选 → published + glossary 词条 + 审计 actor；
    深化跳过的列（保留 L1「疑似…需人工确认」模板文案）不自动发布。"""
    _prepare(monkeypatch, tmp_path)
    _skip_projections(monkeypatch)
    provider = FakeProvider(
        [
            EnrichmentResult(
                columns=[
                    EnrichedColumn(column="order_status", definition="订单履约生命周期状态", zh_name="订单状态"),
                    EnrichedColumn(column="customer_name", definition="下单客户姓名"),
                    EnrichedColumn(column="refund_reason", definition="退款原因"),
                    # order_dt 缺席输出 = LLM 判定跳过（纯技术列）
                ]
            )
        ]
    )
    _patch_provider(monkeypatch, provider)

    schema_enrichment.submit("ws-test", db_ref="mysql://biz", source_id="src-1")
    job = _wait_job()
    assert job["status"] == "complete", job

    assets = {a["source"]["schema"]["column"]: a for a in store.list_assets()}
    assert assets["order_status"]["status"] == "published"
    assert assets["customer_name"]["status"] == "published"
    assert assets["refund_reason"]["status"] == "published"
    # 深化跳过列不发：内容仍是模板文案，发布等于制造「需人工确认」的垃圾词条
    assert assets["order_dt"]["status"] == "candidate"

    # 完整发布：glossary 词条随知识资产创建（幂等 id = term_knowledge_<asset_id>）
    from dataswarm.knowledge.engine.glossary import db as glossary_db

    term = glossary_db.get_term(f"term_knowledge_{assets['order_status']['asset_id']}")
    assert term is not None and term["name"] == "订单状态"

    # 审计可区分：publish 事件 actor 固定 knowledge-auto-publish
    publish_events = [e for e in store.events(assets["order_status"]["asset_id"]) if e["action"] == "publish"]
    assert publish_events and publish_events[-1]["actor"] == "knowledge-auto-publish"


def test_auto_publish_disabled_by_source_config(monkeypatch, tmp_path):
    """开关关（数据源 config.auto_publish=false）：深化后全部留候选区。"""
    _prepare(monkeypatch, tmp_path)
    _skip_projections(monkeypatch)
    db_path = tmp_path / "enrichment.db"
    monkeypatch.setenv("JIUWENSWARM_DATASOURCE_DB", f"sqlite://{db_path}")
    from dataswarm.knowledge.engine.datasource import store as ds_store

    ds_store.insert_source(
        "src-1", "mysql", "src-1", {"auto_publish": False}, "mysql://biz", workspace_id="ws-test"
    )
    provider = FakeProvider(
        [
            EnrichmentResult(
                columns=[
                    EnrichedColumn(column="order_status", definition="订单履约生命周期状态", zh_name="订单状态"),
                    EnrichedColumn(column="customer_name", definition="下单客户姓名"),
                    EnrichedColumn(column="refund_reason", definition="退款原因"),
                ]
            )
        ]
    )
    _patch_provider(monkeypatch, provider)

    schema_enrichment.submit("ws-test", db_ref="mysql://biz", source_id="src-1")
    job = _wait_job()
    assert job["status"] == "complete", job
    assert all(a["status"] == "candidate" for a in store.list_assets())


def test_auto_publish_skips_conflicting_candidate(monkeypatch, tmp_path):
    """歧义跳过：已有同名不同定义的 glossary 词条 → conflicts 非空 → 留人工评审；
    无冲突的候选照常发布。"""
    _prepare(monkeypatch, tmp_path)
    _skip_projections(monkeypatch)
    from dataswarm.knowledge.engine.glossary import db as glossary_db

    glossary_db.create_term({"name": "订单状态", "definition": "另一种口径定义", "source": "manual"})
    provider = FakeProvider(
        [
            EnrichmentResult(
                columns=[
                    EnrichedColumn(column="order_status", definition="订单履约生命周期状态", zh_name="订单状态"),
                    EnrichedColumn(column="customer_name", definition="下单客户姓名", zh_name="订单客户姓名"),
                ]
            )
        ]
    )
    _patch_provider(monkeypatch, provider)

    schema_enrichment.submit("ws-test", db_ref="mysql://biz", source_id="src-1")
    job = _wait_job()
    assert job["status"] == "complete", job

    assets = {a["source"]["schema"]["column"]: a for a in store.list_assets()}
    assert assets["order_status"]["status"] == "candidate"
    assert assets["customer_name"]["status"] == "published"


def test_auto_publish_skips_human_decided_candidate(monkeypatch, tmp_path):
    """人工决策完成（source.clarify_done）的深化候选退出自动消费面：不再被
    自动发布、不重复判定，发布保持显式人工动作；无标记的候选行为不变。"""
    _prepare(monkeypatch, tmp_path)
    decided = store.create_candidate({
        "asset_type": "term",
        "title": "已定裁候选",
        "content": "人工已定裁的订单状态口径",
        "scope": {"source_ids": ["src-1"], "column_ids": ["orders.order_status"]},
        "source": {"origin": "schema_auto", "enriched": True, "clarify_done": True,
                   "schema": {"table": "orders", "column": "order_status", "column_type": "VARCHAR(32)"}},
    })
    untouched = store.create_candidate({
        "asset_type": "term",
        "title": "未定裁候选",
        "content": "等待自动发布的客户姓名口径",
        "scope": {"source_ids": ["src-1"], "column_ids": ["orders.customer_name"]},
        "source": {"origin": "schema_auto", "enriched": True,
                   "schema": {"table": "orders", "column": "customer_name", "column_type": "VARCHAR(64)"}},
    })
    from dataswarm.knowledge.engine.knowledge import conflict_judge

    judged: list[str] = []
    real_evaluate = conflict_judge.evaluate

    def counting_evaluate(asset):
        judged.append(asset["asset_id"])
        return real_evaluate(asset)

    monkeypatch.setattr(conflict_judge, "evaluate", counting_evaluate)

    skips = schema_enrichment._auto_publish([decided["asset_id"], untouched["asset_id"]])

    assert decided["asset_id"] not in judged, "人工决策候选不得再进自动判定"
    assert store.get_asset(decided["asset_id"])["status"] == "candidate"
    assert not [e for e in store.events(decided["asset_id"]) if e["action"] == "publish"]
    assert store.get_asset(untouched["asset_id"])["status"] == "published"
    assert skips == []


def test_auto_enrich_disabled_skips_llm(monkeypatch, tmp_path):
    """深化开关关（config.auto_enrich=false）：零 LLM 调用，候选保留 L1 原文案；
    无深化产出 → 自动发布也自然不发生（applied 面为空）。"""
    _prepare(monkeypatch, tmp_path)
    _skip_projections(monkeypatch)
    db_path = tmp_path / "enrichment.db"
    monkeypatch.setenv("JIUWENSWARM_DATASOURCE_DB", f"sqlite://{db_path}")
    from dataswarm.knowledge.engine.datasource import store as ds_store

    ds_store.insert_source(
        "src-1", "mysql", "src-1", {"auto_enrich": False}, "mysql://biz", workspace_id="ws-test"
    )
    provider = FakeProvider([])  # 深化关闭：results 为空，被调用即 IndexError → 任务 failed
    _patch_provider(monkeypatch, provider)

    schema_enrichment.submit("ws-test", db_ref="mysql://biz", source_id="src-1")
    job = _wait_job()
    assert job["status"] == "complete", job
    assert provider.prompts == []  # 零 LLM 调用

    assets = store.list_assets()
    assert assets and all(a["status"] == "candidate" for a in assets)
    assert all("enriched" not in (a["source"] or {}) for a in assets)
    assert all(a["content"].startswith("疑似") for a in assets)  # L1 原文案保留待人工


def test_reverify_recovers_interrupted_auto_publish(monkeypatch, tmp_path):
    """自动发布循环被打断（进程重启等）后，已深化候选停在无判定的孤儿状态；
    下次任务收尾补判定：有定义的孤儿补齐并发布，人工编辑过的（revision≥3）与
    LLM 跳过（模板文案）的不得触碰；判定跳过清单随任务状态上报。"""
    _prepare(monkeypatch, tmp_path)
    _skip_projections(monkeypatch)
    from dataswarm.knowledge.engine.knowledge import conflict_judge

    provider = FakeProvider(
        [
            EnrichmentResult(
                columns=[
                    EnrichedColumn(column="order_status", definition="订单履约生命周期状态", zh_name="订单状态"),
                    EnrichedColumn(column="customer_name", definition="下单客户姓名"),
                    # refund_reason 缺席 = LLM 判定跳过，保留模板文案
                ]
            )
        ]
    )
    _patch_provider(monkeypatch, provider)

    def broken_evaluate(asset):
        raise RuntimeError("judge interrupted")

    real_evaluate = conflict_judge.evaluate
    monkeypatch.setattr(conflict_judge, "evaluate", broken_evaluate)
    schema_enrichment.submit("ws-test", db_ref="mysql://biz", source_id="src-1")
    job = _wait_job()
    assert job["status"] == "complete", job
    # 判定中断的跳过清单随状态上报；LLM 跳过列不进自动发布，不在清单里
    assert job["verdict_failed"], job
    assert all("order_dt" not in item for item in job["verdict_failed"])

    assets = {a["source"]["schema"]["column"]: a for a in store.list_assets()}
    # 普通文本列没有 L1 占位：模型跳过的 refund_reason 不产生候选
    assert "refund_reason" not in assets
    assert all(assets[name]["status"] == "candidate" for name in ("order_status", "customer_name"))
    assert all("conflict_verdicts" not in assets[name]["source"] for name in ("order_status", "customer_name"))
    # 人工编辑一个孤儿候选（revision 2→3）：补判定不得触碰
    store.update_candidate(assets["customer_name"]["asset_id"], {"content": "人工修正的下单客户姓名"})

    # 第二次任务：判定恢复（无新表可深化，直接收尾补判定）
    monkeypatch.setattr(conflict_judge, "evaluate", real_evaluate)
    provider2 = FakeProvider([])
    _patch_provider(monkeypatch, provider2)
    schema_enrichment.submit("ws-test", db_ref="mysql://biz", source_id="src-1")
    job = _wait_job()
    assert job["status"] == "complete", job
    assert provider2.prompts == []  # 无待深化表，零 LLM 深化调用

    assets = {a["source"]["schema"]["column"]: a for a in store.list_assets()}
    assert assets["order_status"]["status"] == "published"
    assert "conflict_verdicts" in assets["order_status"]["source"]
    # 人工编辑过的候选与 LLM 跳过的模板候选保持待审核、判定结果不落库
    # （L2 新建的候选初始 revision=1，人工编辑后为 2）
    assert assets["customer_name"]["status"] == "candidate" and assets["customer_name"]["revision"] == 2
    assert "conflict_verdicts" not in assets["customer_name"]["source"]
    assert assets["order_dt"]["status"] == "candidate" and "conflict_verdicts" not in assets["order_dt"]["source"]


def test_reverify_disabled_with_auto_publish_off(monkeypatch, tmp_path):
    """auto_publish 关（数据源 config）：收尾补判定同样不跑，孤儿候选保持原状。"""
    _prepare(monkeypatch, tmp_path)
    _skip_projections(monkeypatch)
    from dataswarm.knowledge.engine.knowledge import conflict_judge
    from dataswarm.knowledge.engine.datasource import store as ds_store

    db_path = tmp_path / "enrichment.db"
    monkeypatch.setenv("JIUWENSWARM_DATASOURCE_DB", f"sqlite://{db_path}")
    ds_store.insert_source("src-1", "mysql", "src-1", {"auto_publish": True}, "mysql://biz", workspace_id="ws-test")

    def broken_evaluate(asset):
        raise RuntimeError("judge interrupted")

    provider = FakeProvider([EnrichmentResult(columns=[EnrichedColumn(column="order_status", definition="订单履约生命周期状态", zh_name="订单状态")])])
    _patch_provider(monkeypatch, provider)
    real_evaluate = conflict_judge.evaluate
    monkeypatch.setattr(conflict_judge, "evaluate", broken_evaluate)
    schema_enrichment.submit("ws-test", db_ref="mysql://biz", source_id="src-1")
    job = _wait_job()
    assert job["status"] == "complete", job

    # 关掉自动发布后重试：收尾补判定不执行，孤儿候选停留原状
    monkeypatch.setattr(conflict_judge, "evaluate", real_evaluate)
    ds_store.update_source_row("src-1", "mysql", "src-1", {"auto_publish": False}, "mysql://biz", workspace_id="ws-test")
    schema_enrichment.submit("ws-test", db_ref="mysql://biz", source_id="src-1")
    job = _wait_job()
    assert job["status"] == "complete", job
    [asset] = [a for a in store.list_assets() if a["source"]["schema"]["column"] == "order_status"]
    assert asset["status"] == "candidate"
    assert "conflict_verdicts" not in asset["source"]
