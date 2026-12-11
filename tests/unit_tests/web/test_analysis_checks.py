# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""analysis/checks.py 单测（阶段 F：scope 归属 + 口径一致性 + G 等级）。

口径检查六项逐项黄金语料（正反例）；G 等级推导（G1/G2/G3 判定与降档）；
无选定指标时的行为；越界 retry_hint。
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from dataswarm.knowledge.engine.analysis import checks


# ==========================================================================
# 桩环境：published 指标 + 绑定 + 语义上下文 + 快照
# ==========================================================================

@pytest.fixture()
def semantic_env(monkeypatch):
    from dataswarm.knowledge.engine.common import workspace_context as wctx
    from dataswarm.knowledge.engine.metrics import semantic_link, store

    monkeypatch.setattr(wctx, "current_workspace",
                        lambda: SimpleNamespace(workspace_id="ws-test", business_db_ref="mysql://db:3306/shop"))
    from dataswarm.knowledge.engine.datasource import store as sources

    monkeypatch.setattr(sources, "list_sources_readonly", lambda **kwargs: [
        {"source_id": "src", "workspace_id": "ws-test", "source_type": "mysql", "enabled": True,
         "db_ref": "mysql://db:3306/shop", "config": {"database": "shop"}}])

    class _Expr:
        def __init__(self, operator=""):
            self.operator = operator
            self.parsed = SimpleNamespace(operator=operator) if operator else None
            self.unparsed_reason = "" if operator else "not_parsed"

    class _Revision:
        revision_id = "rev-gmv"
        status = "published"
        definition_ref = "commerce.gmv"
        fixed_filters = [{"field": "orders.pay_status", "value": "paid"}]
        time_dimension = "orders.paid_at"
        expression = _Expr("SUM")

    class _Binding:
        source_table = "shop.orders"
        column_map = {"amount": "orders.amount_cny", "region": "orders.region",
                      "paid_at": "orders.paid_at", "pay_status": "orders.pay_status"}

    _ctx = SimpleNamespace(
        label="GMV", unit="CNY", operator="sum", formula_summary="SUM(amount)",
        definition_ref="ref", time_field="orders.paid_at",
        group_by_fields=["orders.region"], dependencies=[],
        numerator=None, denominator=None, warnings=[])

    monkeypatch.setattr(store, "get_def_by_key",
                        lambda ws, key: SimpleNamespace(
                            metric_key=key, status="active",
                            current_revision_id="rev-gmv") if key == "commerce.gmv" else None)
    monkeypatch.setattr(store, "get_revision", lambda rid: _Revision())
    monkeypatch.setattr(store, "list_bindings", lambda rid: [_Binding()])
    monkeypatch.setattr(store, "get_active_release",
                        lambda ws: SimpleNamespace(release_id="rel-1", status="published"))
    monkeypatch.setattr(semantic_link, "build_semantic_context",
                        lambda ws, key, release: _ctx)

    from dataswarm.knowledge.engine.semantic.model import ColumnMeta, DatabaseMeta, DataSourceMeta, MetadataSnapshot, TableMeta
    orders = TableMeta("src", "mysql", "shop", "orders", columns=[
        ColumnMeta("src", "mysql", "shop", "orders", "order_id", data_type="varchar", ordinal=0),
        ColumnMeta("src", "mysql", "shop", "orders", "amount_cny", data_type="decimal", ordinal=1),
        ColumnMeta("src", "mysql", "shop", "orders", "region", data_type="varchar", ordinal=2),
        ColumnMeta("src", "mysql", "shop", "orders", "paid_at", data_type="datetime", ordinal=3),
        ColumnMeta("src", "mysql", "shop", "orders", "pay_status", data_type="varchar", ordinal=4),
        ColumnMeta("src", "mysql", "shop", "orders", "note", data_type="varchar", ordinal=5),
    ])
    snapshot = MetadataSnapshot(
        "snapshot:src:run-1", "run-1",
        DataSourceMeta("src", "mysql", "mysql://db:3306/shop"),
        [DatabaseMeta("src", "mysql", "shop")], [orders])
    monkeypatch.setattr(
        semantic_link, "current_snapshots",
        lambda warnings: ([SimpleNamespace(source_id="src", snapshot_id="snapshot:src:run-1")],
                          {"src": snapshot}))
    return SimpleNamespace(revision=_Revision, binding=_Binding, ctx=_ctx)


def _body(sql: str, **extra) -> dict:
    return {"sql": sql, "source_id": "src", "selected": [{"metric_key": "commerce.gmv"}], **extra}


def _check_of(result: dict, name: str) -> dict:
    return next(c for c in result["checks"] if c["name"] == name)


# ==========================================================================
# G1 全绿路径
# ==========================================================================

def test_g1_full_pass(semantic_env):
    sql = ("SELECT orders.region, SUM(orders.amount_cny) AS gmv FROM orders "
           "WHERE orders.pay_status = 'paid' "
           "AND orders.paid_at >= '2026-07-01' AND orders.paid_at < '2026-10-01' "
           "GROUP BY orders.region")
    result = checks.check_request(_body(sql, time={"dimension": "orders.paid_at", "start": "2026-07-01",
                                                  "end_exclusive": "2026-10-01"}))
    assert result["grounding_level"] == "G1"
    assert result["definition_grounded"] is True
    assert result["authoritative"] is False
    assert result["non_authoritative_reasons"] == ["no_semantic_provider"]
    assert _check_of(result, "scope_membership")["status"] == "pass"
    assert _check_of(result, "tables_columns_subset_binding")["status"] == "pass"
    assert _check_of(result, "groupby_subset_whitelist")["status"] == "pass"
    assert _check_of(result, "fixed_filters_present")["status"] == "pass"
    assert _check_of(result, "time_boundary_shape")["status"] == "pass"
    assert _check_of(result, "aggregate_type_consistency")["status"] == "pass"


# ==========================================================================
# 六项逐项反例
# ==========================================================================

def test_scope_violation_gives_retry_hint(semantic_env):
    sql = "SELECT SUM(orders.ghost_col) FROM orders WHERE orders.pay_status = 'paid'"
    result = checks.check_request(_body(sql))
    assert _check_of(result, "scope_membership")["status"] == "fail"
    assert "ghost_col" in result["retry_hint"]


def test_out_of_binding_column_fails(semantic_env):
    sql = ("SELECT SUM(orders.note) FROM orders WHERE orders.pay_status = 'paid' "
           "AND orders.paid_at >= '2026-07-01' AND orders.paid_at < '2026-10-01'")
    result = checks.check_request(_body(sql))
    # note 在快照内（scope pass）但不在绑定内 → binding fail → G2
    assert _check_of(result, "scope_membership")["status"] == "pass"
    assert _check_of(result, "tables_columns_subset_binding")["status"] == "fail"
    assert result["grounding_level"] == "G2"


def test_groupby_out_of_whitelist(semantic_env):
    sql = ("SELECT orders.note, SUM(orders.amount_cny) FROM orders "
           "WHERE orders.pay_status = 'paid' GROUP BY orders.note")
    result = checks.check_request(_body(sql))
    assert _check_of(result, "groupby_subset_whitelist")["status"] == "fail"
    assert result["grounding_level"] != "G1"
    # 口径失败也要给修正指引——编排层纪律是「fail 只看 retry_hint」，
    # 只给 checks 明细会让模型原地重试同一条 SQL
    assert "GROUP BY" in result["retry_hint"]
    assert "note" in result["retry_hint"]


def test_groupby_on_declared_time_field_passes(semantic_env):
    """按月看趋势：时间列进 GROUP BY 是合法的，不是越界维度。

    回归：指标定义把时间字段（time_field）与业务维度（group_by_fields）分开
    存，白名单漏掉时间字段会把**所有趋势类分析**判成越界——实测现象是模型
    连续两轮 fail 后绕开指标口径，产物从 G1 掉到 G2。
    """
    sql = ("SELECT DATE_FORMAT(orders.paid_at, '%Y-%m') AS ym, SUM(orders.amount_cny) "
           "FROM orders WHERE orders.pay_status = 'paid' "
           "AND orders.paid_at >= '2026-07-01' AND orders.paid_at < '2026-10-01' "
           "GROUP BY DATE_FORMAT(orders.paid_at, '%Y-%m')")
    result = checks.check_request(_body(sql))
    assert _check_of(result, "groupby_subset_whitelist")["status"] == "pass"
    assert result["grounding_level"] == "G1"
    assert "retry_hint" not in result


def test_groupby_on_other_time_column_still_fails(semantic_env):
    """换一个**没声明**的时间列分组仍然拦下（白名单只放指标自己的时间字段）。"""
    sql = ("SELECT orders.shipped_at, SUM(orders.amount_cny) FROM orders "
           "WHERE orders.pay_status = 'paid' GROUP BY orders.shipped_at")
    result = checks.check_request(_body(sql))
    assert _check_of(result, "groupby_subset_whitelist")["status"] == "fail"
    assert result["grounding_level"] != "G1"


def test_missing_fixed_filter(semantic_env):
    sql = ("SELECT SUM(orders.amount_cny) FROM orders "
           "WHERE orders.paid_at >= '2026-07-01' AND orders.paid_at < '2026-10-01'")
    result = checks.check_request(_body(sql))
    assert _check_of(result, "fixed_filters_present")["status"] == "fail"
    assert "pay_status" in _check_of(result, "fixed_filters_present")["detail"]


def test_between_time_boundary_is_not_rejected_by_syntax(semantic_env):
    """An inclusive predicate needs semantic verification, not a syntax ban."""
    sql = ("SELECT SUM(orders.amount_cny) FROM orders WHERE orders.pay_status = 'paid' "
           "AND orders.paid_at BETWEEN '2026-07-01' AND '2026-09-30'")
    result = checks.check_request(_body(sql, time={"dimension": "orders.paid_at", "start": "2026-07-01",
                                                  "end_exclusive": "2026-10-01"}))
    assert _check_of(result, "time_boundary_shape")["status"] == "unknown"
    assert "BETWEEN" in _check_of(result, "time_boundary_shape")["detail"]


def test_aggregate_type_mismatch(semantic_env):
    sql = ("SELECT COUNT(orders.amount_cny) FROM orders WHERE orders.pay_status = 'paid' "
           "AND orders.paid_at >= '2026-07-01' AND orders.paid_at < '2026-10-01'")
    result = checks.check_request(_body(sql))
    assert _check_of(result, "aggregate_type_consistency")["status"] == "fail"


def test_no_selected_metric_unknown_caliber(semantic_env):
    """无选定指标：口径检查记 unknown，G 等级按快照归属。"""
    sql = "SELECT region, COUNT(*) FROM orders GROUP BY region"
    result = checks.check_request({"sql": sql, "source_id": "src"})
    assert _check_of(result, "metric_caliber")["status"] == "unknown"
    assert result["grounding_level"] == "G2"


def test_temp_scope_g3(semantic_env):
    """引用临时 scope 对象 → G3 + temporary_scope 原因。"""
    sql = ("SELECT t.secret_col FROM temp_table t WHERE t.secret_col IS NOT NULL")
    result = checks.check_request({
        "sql": sql,
        "source_id": "src",
        "temp_scope": {"tables": {"temp_table": ["secret_col"]}},
    })
    assert result["grounding_level"] == "G3"
    assert "temporary_scope" in result["non_authoritative_reasons"]


def test_case_when_inline_counts_as_filter_reference(semantic_env):
    """固定过滤内联在 CASE WHEN 里也算引用（guard 同口径）。"""
    sql = ("SELECT SUM(CASE WHEN orders.pay_status = 'paid' THEN orders.amount_cny END) "
           "AS gmv FROM orders "
           "WHERE orders.paid_at >= '2026-07-01' AND orders.paid_at < '2026-10-01'")
    result = checks.check_request(_body(sql))
    assert _check_of(result, "fixed_filters_present")["status"] == "pass"
    assert result["grounding_level"] == "G1"


def test_order_by_select_alias_not_ghost_column(semantic_env, monkeypatch):
    """ORDER BY 引用 SELECT 别名是合法 SQL——不得误判为幽灵列（回归：gmv_cny 事件）。

    selected 含 gmv + paid_order_count（后者绑定 order_id——绑定并集覆盖
    COUNT(DISTINCT order_id) 的引用，贴近真实场景）。
    """
    from dataswarm.knowledge.engine.metrics import store

    class _PaidBinding:
        source_table = "shop.orders"
        column_map = {"order_id": "orders.order_id", "paid_at": "orders.paid_at"}

    original_bindings = store.list_bindings
    real_get_def = store.get_def_by_key

    def _bindings_for(rid):
        if rid == "rev-paid":
            return [_PaidBinding()]
        return original_bindings(rid)

    def _def_for(ws, key):
        if key == "commerce.paid_order_count":
            return SimpleNamespace(metric_key=key, status="active",
                                   current_revision_id="rev-paid")
        return real_get_def(ws, key)

    class _PaidRevision:
        revision_id = "rev-paid"
        status = "published"
        definition_ref = "commerce.paid_order_count"
        fixed_filters = []
        time_dimension = "orders.paid_at"
        expression = SimpleNamespace(operator="COUNT", parsed=SimpleNamespace(operator="COUNT"),
                                     unparsed_reason="")

    original_revision = store.get_revision

    def _revision_for(rid):
        if rid == "rev-paid":
            return _PaidRevision()
        return original_revision(rid)

    monkeypatch.setattr(store, "list_bindings", _bindings_for)
    monkeypatch.setattr(store, "get_def_by_key", _def_for)
    monkeypatch.setattr(store, "get_revision", _revision_for)

    sql = ("SELECT orders.region, SUM(orders.amount_cny) AS gmv_cny, "
           "COUNT(DISTINCT orders.order_id) AS paid_cnt, "
           "ROUND(SUM(orders.amount_cny) / NULLIF(COUNT(DISTINCT orders.order_id), 0), 2) AS aov, "
           "ROUND(SUM(orders.amount_cny) / NULLIF(SUM(SUM(orders.amount_cny)) OVER (), 0), 4) AS gmv_share "
           "FROM orders WHERE orders.pay_status = 'paid' "
           "AND orders.paid_at >= '2026-07-01' AND orders.paid_at < '2026-10-01' "
           "GROUP BY orders.region ORDER BY gmv_cny DESC")
    result = checks.check_request({
        "sql": sql,
        "source_id": "src",
        "selected": [{"metric_key": "commerce.gmv"},
                     {"metric_key": "commerce.paid_order_count"}]})
    assert _check_of(result, "scope_membership")["status"] == "pass"
    assert _check_of(result, "tables_columns_subset_binding")["status"] == "pass"
    # G 等级不因别名引用误降
    assert result["grounding_level"] == "G1"


def test_no_time_window_legal_unknown(semantic_env):
    """计划无时间窗时 SQL 无时间条件为合法——unknown 文案不误导。"""
    sql = ("SELECT orders.region, SUM(orders.amount_cny) FROM orders "
           "WHERE orders.pay_status = 'paid' GROUP BY orders.region")
    result = checks.check_request(_body(sql))
    detail = _check_of(result, "time_boundary_shape")["detail"]
    assert "计划未声明时间窗" in detail


def test_ratio_fail_hint_preserves_definition_without_obsolete_task_fields(semantic_env):
    """Ratio feedback describes the missing data rather than an unavailable protocol."""
    # 语义上下文带分子分母（ratio）
    from dataswarm.knowledge.engine.metrics import semantic_link

    original = semantic_link.build_semantic_context

    def _ratio_ctx(ws, key, release):
        ctx = original(ws, key, release)
        ctx.numerator = "SUM(orders.amount_cny)"
        ctx.denominator = "COUNT(orders.order_id)"
        return ctx
    semantic_link.build_semantic_context = _ratio_ctx
    try:
        sql = ("SELECT orders.region, COUNT(orders.order_id) FROM orders "
               "WHERE orders.pay_status = 'paid' GROUP BY orders.region")
        result = checks.check_request(_body(sql))
        detail = _check_of(result, "ratio_components")["detail"]
        assert "denominator" not in detail  # The numerator is the missing component.
        assert "numerator" in detail
        assert "derived_metrics" not in detail
    finally:
        semantic_link.build_semantic_context = original


def test_empty_sql_rejected(semantic_env):
    with pytest.raises(ValueError, match="sql"):
        checks.check_request({"sql": "  "})
