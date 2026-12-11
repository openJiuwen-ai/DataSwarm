# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""semantic/service.py extract_value_dict 选列过滤单测。

覆盖：日期族类型出白名单、标识/通信类列名与 _id 列整列排除、
正常枚举列保留（full-merge-1021 维值召回污染修复的回归锁）。
"""
from __future__ import annotations

from types import SimpleNamespace

from dataswarm.knowledge.engine.semantic import service


def _column(name, data_type, *, sensitive=False):
    return SimpleNamespace(
        name=name, data_type=data_type, is_sensitive=sensitive,
        node_id=f"col:mysql:src:shop.orders.{name}",
    )


def _snapshot(columns):
    table = SimpleNamespace(
        table_type="BASE TABLE", name="orders",
        database="shop", node_id="tbl:mysql:src:shop.orders",
        columns=columns,
    )
    return SimpleNamespace(tables=[table])


def _install_db(monkeypatch, values_by_column):
    """query_dict 桩：COUNT 查询回 distinct 数，取值查询回该列的值列表。"""

    def query_dict(db_ref, sql, limit=None):
        if "COUNT(DISTINCT" in sql:
            col = sql.split("COUNT(DISTINCT `")[1].split("`")[0]
            return [{"n": len(values_by_column.get(col, []))}]
        col = sql.split("SELECT /*+ MAX_EXECUTION_TIME(30000) */ `")[1].split("`")[0]
        return [{"v": v} for v in values_by_column.get(col, [])]

    monkeypatch.setattr(service.db_connector, "query_dict", query_dict)


def test_extract_excludes_date_columns(monkeypatch):
    """日期族列不入字典——问句时间表述与其值子串互撞是无效召回。"""
    _install_db(monkeypatch, {"estimated_delivery_date": ["2017-07-14 00:00:00"],
                              "status": ["paid", "shipped"]})
    snap = _snapshot([_column("estimated_delivery_date", "datetime"),
                      _column("status", "varchar")])
    rows = service.extract_value_dict("mysql://src/shop", snap)
    assert [r["value_text"] for r in rows] == ["paid", "shipped"]


def test_extract_excludes_identifier_columns(monkeypatch):
    """邮编/电话/证件类与 _id 结尾列整列排除；纯数字小枚举域保留。"""
    _install_db(monkeypatch, {
        "seller_zip_code_prefix": ["1001", "1026", "04482255"],
        "seller_phone": ["1199999999"],
        "customer_id": ["a1", "a2"],
        "rating": ["1", "2", "3", "4", "5"],
    })
    snap = _snapshot([_column("seller_zip_code_prefix", "varchar"),
                      _column("seller_phone", "char"),
                      _column("customer_id", "varchar"),
                      _column("rating", "char")])
    rows = service.extract_value_dict("mysql://src/shop", snap)
    # rating 保留（列名无排除 token 的数字枚举域不受值过滤影响）
    assert [r["value_text"] for r in rows] == ["1", "2", "3", "4", "5"]


def test_extract_keeps_normal_enum_columns(monkeypatch):
    """常规业务维值列（状态/地区/类目）不受过滤影响。"""
    _install_db(monkeypatch, {"customer_state": ["SP", "RJ"],
                              "payment_type": ["credit_card", "boleto"]})
    snap = _snapshot([_column("customer_state", "varchar"),
                      _column("payment_type", "enum")])
    rows = service.extract_value_dict("mysql://src/shop", snap)
    assert {r["value_text"] for r in rows} == {"SP", "RJ", "credit_card", "boleto"}


def test_extract_skips_sensitive_and_high_cardinality(monkeypatch):
    """敏感列与超基数列维持既有排除行为。"""
    _install_db(monkeypatch, {"status": ["paid"], "tags": [f"t{i}" for i in range(1001)]})
    snap = _snapshot([_column("status", "varchar", sensitive=True),
                      _column("tags", "text")])
    rows = service.extract_value_dict("mysql://src/shop", snap)
    assert rows == []
