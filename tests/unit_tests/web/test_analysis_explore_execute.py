# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""analysis/execute.py + explore.py + result_check.py 单测（阶段 F）。

- execute：guard 顺序（撤销/只读/授权/结构兼容）、guard 拒绝不执行、
  通过后委托 run_sql、行数上限 clamp
- probe_values：敏感列 403、快照外列拒绝、LIKE 探查、截断标注
- check_join：类型匹配、证据等级（未确认一律推断级）、temp_scope_fragment
- result_check：空结果/截断/分组键唯一/时间覆盖/unknown 降级
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from dataswarm.knowledge.engine.analysis import execute, explore, result_check
from dataswarm.knowledge.engine.semantic.model import ColumnMeta, DatabaseMeta, DataSourceMeta, MetadataSnapshot, TableMeta


@pytest.fixture()
def env(monkeypatch):
    from dataswarm.knowledge.engine.common import workspace_context as wctx
    from dataswarm.knowledge.engine.sql import service as sql_service
    from dataswarm.knowledge.engine.datasource import store as ds_store

    monkeypatch.setattr(wctx, "current_workspace",
                        lambda: SimpleNamespace(workspace_id="ws-test", business_db_ref="mysql://db:3306/shop"))

    monkeypatch.setattr(wctx, "resolve", lambda *args, **kwargs: wctx.current_workspace())

    orders = TableMeta("src", "mysql", "shop", "orders", columns=[
        ColumnMeta("src", "mysql", "shop", "orders", "region",
                   data_type="varchar", ordinal=1, comment="销售区域"),
        ColumnMeta("src", "mysql", "shop", "orders", "phone",
                   data_type="varchar", ordinal=2, is_sensitive=True),
        ColumnMeta("src", "mysql", "shop", "orders", "customer_id",
                   data_type="bigint", ordinal=3),
    ])
    customers = TableMeta("src", "mysql", "shop", "customers", columns=[
        ColumnMeta("src", "mysql", "shop", "customers", "customer_id",
                   data_type="bigint", ordinal=1),
    ])
    snapshot = MetadataSnapshot(
        "snapshot:src:run-1", "run-1",
        DataSourceMeta("src", "mysql", "mysql://db:3306/shop"),
        [DatabaseMeta("src", "mysql", "shop")], [orders, customers])
    from dataswarm.knowledge.engine.semantic import repository

    monkeypatch.setattr(repository, "latest_published_snapshot", lambda _sid: snapshot)

    from dataswarm.knowledge.engine.metrics import semantic_link
    monkeypatch.setattr(
        semantic_link, "current_snapshots",
        lambda warnings: ([SimpleNamespace(source_id="src", snapshot_id="snap-1")],
                          {"src": snapshot}))

    monkeypatch.setattr(ds_store, "find_source",
                        lambda source_id, workspace_id=None: {
                            "source_id": source_id, "source_type": "mysql",
                            "db_ref": "mysql://db:3306/shop", "enabled": True})
    monkeypatch.setattr(
        wctx, "validate_ref_in_workspace",
        lambda ws, role, ref: ref)

    monkeypatch.setattr(ds_store, "list_sources_readonly", lambda workspace_id=None: [
        {"source_id": "src", "workspace_id": "ws-test", "source_type": "mysql", "enabled": True,
         "db_ref": "mysql://db:3306/shop", "config": {"database": "shop"}}])
    executed: list[dict] = []
    monkeypatch.setattr(
        sql_service, "run_sql",
        lambda db_ref, sql, limit=100, workspace_id=None, role="business", source_id=None: (
            executed.append({"sql": sql, "limit": limit, "source_id": source_id}) or {
                "ok": True, "rows": [{"region": "华东", "gmv": 100}],
                "columns": ["region", "gmv"], "truncated": False,
                "row_count": 1, "elapsed_ms": 5, "db_ref": "mysql://db:3306/shop"}))
    return SimpleNamespace(executed=executed)


# ==========================================================================
# execute
# ==========================================================================

def test_execute_passes_guards_and_delegates(env):
    result = execute.execute_request({
        "component_id": "c1",
        "sql": "SELECT region, SUM(amount_cny) AS gmv FROM orders GROUP BY region",
        "source_id": "src"})
    assert result["ok"] is True
    assert env.executed and env.executed[0]["source_id"] == "src"
    assert all(g["status"] == "pass" for g in result["guard"])
    assert result["non_authoritative_reasons"] == ["no_semantic_provider"]


def test_execute_write_sql_blocked(env):
    result = execute.execute_request({
        "sql": "DELETE FROM orders", "source_id": "src"})
    assert result["ok"] is False
    assert result["error"] == "guard_blocked"
    assert env.executed == []  # guard 拒绝不执行
    assert next(g for g in result["guard"] if g["name"] == "read_only")["status"] == "fail"
    # E3 统一方言：guard 条目核心键 {name, status, detail}，status ∈ pass/fail——
    # execute 响应是编排层 LLM 与前端追踪页可见契约，防漂移断言
    assert all({"name", "status", "detail"} <= set(g) for g in result["guard"])
    assert all(g["status"] in ("pass", "fail") for g in result["guard"])


def test_execute_revoked_selected_blocked(env, monkeypatch):
    from dataswarm.knowledge.engine.metrics import store

    monkeypatch.setattr(store, "get_def_by_key", lambda ws, key: None)
    result = execute.execute_request({
        "sql": "SELECT 1", "source_id": "src",
        "selected": [{"metric_key": "commerce.gmv"}]})
    assert result["ok"] is False
    assert next(g for g in result["guard"] if g["name"] == "revocation")["status"] == "fail"


def test_execute_unauthorized_source_blocked(env, monkeypatch):
    from dataswarm.knowledge.engine.datasource import store as sources

    monkeypatch.setattr(sources, "list_sources_readonly", lambda workspace_id=None: [])
    monkeypatch.setattr(sources, "find_source", lambda *args, **kwargs: None)
    result = execute.execute_request({
        "sql": "SELECT 1", "source_id": "src"})
    assert result["ok"] is False
    assert next(g for g in result["guard"] if g["name"] == "authorization")["status"] == "fail"


def test_execute_structure_incompatible_blocked(env):
    result = execute.execute_request({
        "sql": "SELECT * FROM ghost_table", "source_id": "src"})
    assert result["ok"] is False
    guard = next(g for g in result["guard"] if g["name"] == "structure_compatibility")
    assert guard["status"] == "fail" and "ghost_table" in guard["detail"]


def test_execute_temp_scope_allows_new_table(env):
    result = execute.execute_request({
        "sql": "SELECT t.x FROM temp_t t",
        "source_id": "src",
        "temp_scope": {"tables": {"temp_t": ["x"]}}})
    assert result["ok"] is True
    assert result["grounding_level"] == "G3"


def test_execute_temp_scope_triggers_incremental_collection(env, monkeypatch):
    """临时 scope 执行成功 → 返回可追踪的后台采集 run。"""
    from dataswarm.knowledge.engine.semantic import service as semantic_service

    triggered: list[tuple[str, str]] = []

    def _fake_start(source_id, workspace_id):
        triggered.append((source_id, workspace_id))
        return {"run_id": "feedback-run", "status": "queued"}

    monkeypatch.setattr(semantic_service, "start_run_for_query", _fake_start)
    result = execute.execute_request({
        "sql": "SELECT t.x FROM temp_t t",
        "source_id": "src",
        "temp_scope": {"tables": {"temp_t": ["x"]}}})
    assert result["ok"] is True
    assert triggered == [("src", "ws-test")]
    assert result["semantic_collection"] == {
        "status": "queued", "run_id": "feedback-run", "run_status": "queued",
    }


def test_execute_without_temp_scope_no_collection(env, monkeypatch):
    from dataswarm.knowledge.engine.semantic import service as semantic_service

    def _fail_start(source_id, workspace_id):
        raise AssertionError("不应触发采集")

    monkeypatch.setattr(semantic_service, "start_run_for_query", _fail_start)
    result = execute.execute_request({
        "sql": "SELECT region, COUNT(*) FROM orders GROUP BY region",
        "source_id": "src"})
    assert result["ok"] is True


def test_execute_grounding_consistent_with_check(env, monkeypatch):
    """带 selected 执行 → G 等级与 check 一致（修复 check=G1/execute=G2 漂移）。

    selected 指标（桩：gmv，绑定 orders 全列）+ 引用 ⊆ 绑定 → execute 也应 G1。
    """
    from dataswarm.knowledge.engine.metrics import semantic_link, store

    class _Revision:
        revision_id = "rev-gmv"
        status = "published"
        definition_ref = "commerce.gmv"
        fixed_filters = []
        time_dimension = "orders.paid_at"
        expression = None

    class _Binding:
        source_table = "shop.orders"
        column_map = {"amount": "orders.amount_cny", "region": "orders.region",
                      "paid_at": "orders.paid_at", "pay_status": "orders.pay_status",
                      "order_id": "orders.order_id"}

    monkeypatch.setattr(store, "get_def_by_key",
                        lambda ws, key: SimpleNamespace(
                            metric_key=key, status="active",
                            current_revision_id="rev-gmv"))
    monkeypatch.setattr(store, "get_revision", lambda rid: _Revision())
    monkeypatch.setattr(store, "list_bindings", lambda rid: [_Binding()])
    monkeypatch.setattr(store, "list_concept_maps", lambda rid, status=None: [])
    monkeypatch.setattr(store, "get_active_release",
                        lambda ws: SimpleNamespace(release_id="rel-1", status="published"))
    monkeypatch.setattr(
        semantic_link, "build_semantic_context",
        lambda ws, key, release: SimpleNamespace(
            label="GMV", unit="CNY", operator="sum", formula_summary="",
            definition_ref="r", time_field="orders.paid_at",
            group_by_fields=["orders.region"], dependencies=[],
            numerator=None, denominator=None, warnings=[]))

    sql = ("SELECT region, SUM(amount_cny) AS gmv FROM orders "
           "WHERE pay_status = 'PAID' "
           "AND paid_at >= '2026-07-01' AND paid_at < '2026-10-01' GROUP BY region")
    check_outcome = None
    from dataswarm.knowledge.engine.analysis import checks
    check_outcome = checks.check_request({
        "sql": sql, "source_id": "src", "selected": [{"metric_key": "commerce.gmv"}]})
    result = execute.execute_request({
        "sql": sql, "source_id": "src",
        "selected": [{"metric_key": "commerce.gmv"}]})
    assert result["ok"] is True
    assert result["grounding_level"] == check_outcome["grounding_level"] == "G1"


def test_execute_limit_clamped(env):
    execute.execute_request({"sql": "SELECT 1", "source_id": "src", "limit": 999999})
    assert env.executed[0]["limit"] == execute.MAX_EXECUTE_LIMIT


# ==========================================================================
# probe_values
# ==========================================================================

def test_probe_values_like(env):
    result = explore.probe_request({
        "source_id": "src", "table": "orders", "column": "region",
        "like": "华", "limit": 5})
    assert result["column"] == "region"
    assert "LIKE" in env.executed[0]["sql"]
    assert env.executed[0]["limit"] == 5


def test_probe_sensitive_column_forbidden(env):
    with pytest.raises(PermissionError):
        explore.probe_request({"source_id": "src", "table": "orders", "column": "phone"})


def test_probe_unknown_column_rejected(env):
    with pytest.raises(ValueError, match="不在当前 published 快照"):
        explore.probe_request({"source_id": "src", "table": "orders", "column": "no_such"})


# ==========================================================================
# check_join
# ==========================================================================

def test_check_join_type_match_and_fragment(env):
    result = explore.check_join_request({
        "source_id": "src",
        "left": {"table": "orders", "column": "customer_id"},
        "right": {"table": "customers", "column": "customer_id"}})
    assert result["type_match"] is True
    assert result["evidence_level"] == "inferred"  # 未确认一律推断级
    fragment = result["temp_scope_fragment"]
    assert set(fragment["tables"]) == {"orders", "customers"}
    assert fragment["joins"][0]["level"] == "inferred"


def test_check_join_type_mismatch(env):
    result = explore.check_join_request({
        "source_id": "src",
        "left": {"table": "orders", "column": "region"},      # varchar
        "right": {"table": "orders", "column": "customer_id"}})  # bigint
    assert result["type_match"] is False
    assert result["status"] == "type_mismatch"


def test_check_join_sensitive_columns_forbidden(env):
    with pytest.raises(PermissionError):
        explore.check_join_request({
            "source_id": "src",
            "left": {"table": "orders", "column": "phone"},
            "right": {"table": "orders", "column": "region"}})


# ==========================================================================
# result_check
# ==========================================================================

def test_result_check_empty_and_truncated():
    result = result_check.run_result_checks({
        "sql": "SELECT 1", "row_count": 0, "truncated": False})
    by_name = {c["name"]: c for c in result["checks"]}
    assert by_name["empty_result"]["status"] == "fail"
    assert by_name["truncated"]["status"] == "pass"
    # Phase 5 升级：无 join 记 pass（不适用）而非 unknown；基线判定见
    # test_join_amplification_branches
    assert by_name["join_amplification"]["status"] == "pass"


def test_result_check_group_key_uniqueness():
    sql = "SELECT region, SUM(x) FROM orders GROUP BY region"
    result = result_check.run_result_checks({
        "sql": sql, "row_count": 3, "truncated": False,
        "preview_rows": [
            {"region": "华东", "gmv": 1},
            {"region": "华北", "gmv": 2},
            {"region": "华东", "gmv": 3},  # 重复分组键 → fail
        ]})
    by_name = {c["name"]: c for c in result["checks"]}
    assert by_name["group_key_uniqueness"]["status"] == "fail"


def test_result_check_time_coverage():
    result = result_check.run_result_checks({
        "sql": "SELECT paid_at FROM orders", "row_count": 2, "truncated": False,
        "preview_rows": [{"paid_at": "2026-08-01"}, {"paid_at": "2026-12-31"}],
        "time": {"dimension": "paid_at", "start": "2026-07-01",
                 "end_exclusive": "2026-10-01"}})
    by_name = {c["name"]: c for c in result["checks"]}
    assert by_name["time_coverage"]["status"] == "fail"  # 12-31 越出计划窗


def test_result_check_no_time_unknown():
    result = result_check.run_result_checks({
        "sql": "SELECT 1", "row_count": 1, "truncated": False})
    by_name = {c["name"]: c for c in result["checks"]}
    assert by_name["time_coverage"]["status"] == "unknown"


# ==========================================================================
# Phase 5 · join_amplification 升级：快照表行数基线判定
# ==========================================================================

def test_join_amplification_branches():
    """四分支：无 join pass / 基线内 pass / 超 3×fail / 基线缺失 unknown。"""
    from dataswarm.knowledge.engine.analysis.result_check import run_result_checks

    join_sql = ("SELECT a.x, b.y FROM orders a JOIN payments b "
                "ON a.order_id = b.order_id")

    def by_name(r: dict) -> dict:
        return {c["name"]: c for c in r["checks"]}["join_amplification"]

    no_join = run_result_checks({"sql": "SELECT x FROM t", "row_count": 10},
                                table_baselines={"t": 5})
    assert by_name(no_join)["status"] == "pass"

    within = run_result_checks({"sql": join_sql, "row_count": 500},
                               table_baselines={"orders": 1000, "payments": 2000})
    assert by_name(within)["status"] == "pass"

    amplified = run_result_checks({"sql": join_sql, "row_count": 9000},
                                  table_baselines={"orders": 1000, "payments": 2000})
    check = by_name(amplified)
    assert check["status"] == "unknown" and "join 放大嫌疑" in check["detail"]

    missing = run_result_checks({"sql": join_sql, "row_count": 9000})
    assert by_name(missing)["status"] == "unknown"
    partial = run_result_checks({"sql": join_sql, "row_count": 9000},
                                table_baselines={"other": 10})
    assert by_name(partial)["status"] == "unknown"  # 参与表缺基线不猜
