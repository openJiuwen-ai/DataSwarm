# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""semantic join 证据单测：dw_semantic_join_status 持久化 + 采集侧
推断级/血缘级/声明级 evidence.level + 快照覆盖合并。

- repository 层：save_join_status 幂等 upsert、非法 status 拒绝、list 过滤
- 采集层：_inferred_joins 命名推断（*_id 同名同类型 + top_k 包含率）、
  声明级优先去重
- 读取层：latest_published_snapshot 覆盖合并（verified 升声明级 / rejected 剔除）
"""
from __future__ import annotations

import pytest

from dataswarm.knowledge.engine.semantic import repository
from dataswarm.knowledge.engine.semantic.adapters.mysql import _inferred_joins
from dataswarm.knowledge.engine.semantic.model import ColumnMeta, TableMeta


# ==========================================================================
# repository 层
# ==========================================================================

def test_save_and_list_join_status(semantic_db):
    row = repository.save_join_status(
        "jp:abc123", "src", repository.JOIN_STATUS_VERIFIED, "alice", note="外键等价"
    )
    assert row["status"] == repository.JOIN_STATUS_VERIFIED

    rows = repository.list_join_status(source_id="src")
    assert len(rows) == 1 and rows[0]["join_node_id"] == "jp:abc123"


def test_save_join_status_upsert_replaces(semantic_db):
    repository.save_join_status("jp:abc", "src", repository.JOIN_STATUS_VERIFIED, "alice")
    repository.save_join_status("jp:abc", "src", repository.JOIN_STATUS_REJECTED, "bob", note="误判")
    rows = repository.list_join_status(source_id="src")
    assert len(rows) == 1
    assert rows[0]["status"] == repository.JOIN_STATUS_REJECTED
    assert rows[0]["confirmed_by"] == "bob"


def test_save_join_status_rejects_unknown_status(semantic_db):
    with pytest.raises(ValueError, match="status"):
        repository.save_join_status("jp:abc", "src", "maybe", "alice")


def test_list_join_status_filters_by_status(semantic_db):
    repository.save_join_status("jp:a", "src", repository.JOIN_STATUS_VERIFIED, "alice")
    repository.save_join_status("jp:b", "src", repository.JOIN_STATUS_REJECTED, "bob")
    verified = repository.list_join_status(source_id="src", status=repository.JOIN_STATUS_VERIFIED)
    assert [r["join_node_id"] for r in verified] == ["jp:a"]


# ==========================================================================
# 采集层：推断级（命名约定）
# ==========================================================================

def _table(name: str, columns: list[tuple[str, str, list[dict]]], *, database: str = "shop") -> TableMeta:
    metas = [
        ColumnMeta("src", "mysql", database, name, col_name,
                   data_type=data_type, ordinal=index + 1,
                   top_k=top_k or [])
        for index, (col_name, data_type, top_k) in enumerate(columns)
    ]
    return TableMeta("src", "mysql", database, name, columns=metas)


def test_inferred_joins_pairs_same_name_id_columns():
    orders = _table("orders", [
        ("order_id", "bigint", [{"value": 1, "count": 2}]),
        ("customer_id", "bigint", [{"value": 7, "count": 3}, {"value": 9, "count": 1}]),
    ])
    customers = _table("customers", [
        ("customer_id", "bigint", [{"value": 7, "count": 5}, {"value": 9, "count": 2}]),
        ("name", "varchar", []),
    ])
    joins = _inferred_joins("src", [orders, customers], known=[])
    assert len(joins) == 1
    join = joins[0]
    assert join.level == "inferred"
    assert join.status == "candidate"
    assert join.source == ["naming_convention"]
    assert join.evidence["naming"] == "customer_id"
    # top_k 交集包含率参与 confidence（0.5 + overlap/2，overlap=1.0 → 0.8 封顶）
    assert join.confidence == 0.8


def test_inferred_joins_skip_type_mismatch_and_same_table():
    orders = _table("orders", [
        ("customer_id", "bigint", []),
        ("other_id", "int", []),
    ])
    customers = _table("customers", [
        ("customer_id", "varchar", []),  # 类型族不同：int vs string
    ])
    joins = _inferred_joins("src", [orders, customers], known=[])
    assert joins == []


def test_inferred_joins_skip_declared_endpoints():
    orders = _table("orders", [("customer_id", "bigint", [])])
    customers = _table("customers", [("customer_id", "bigint", [])])
    from dataswarm.knowledge.engine.semantic.model import JoinPathMeta

    declared = JoinPathMeta(
        source_id="src", source_type="mysql",
        left_column_id="col:mysql:src:shop.orders.customer_id",
        right_column_id="col:mysql:src:shop.customers.customer_id",
        left_table_id="tbl:mysql:src:shop.orders",
        right_table_id="tbl:mysql:src:shop.customers",
        source=["foreign_key"], evidence={"level": "declared"}, status="verified",
    )
    # 声明级已覆盖该端点（含正反序）——推断级不再生成
    joins = _inferred_joins("src", [orders, customers], known=[declared])
    assert joins == []


def test_inferred_joins_zero_overlap_keeps_base_confidence():
    """top_k 都有采样但交集为空：overlap=0.0 是有效信息（非 None），confidence 保持基线。"""
    orders = _table("orders", [("customer_id", "bigint", [{"value": 1, "count": 1}])])
    customers = _table("customers", [("customer_id", "bigint", [{"value": 999, "count": 1}])])
    joins = _inferred_joins("src", [orders, customers], known=[])
    assert len(joins) == 1
    assert joins[0].evidence["overlap_ratio"] == 0.0
    assert joins[0].confidence == 0.5


def test_inferred_joins_unprofiled_columns_omit_overlap():
    """未 profile（top_k 空）：overlap_ratio 不写入 evidence（未知≠为 0）。"""
    orders = _table("orders", [("customer_id", "bigint", [])])
    customers = _table("customers", [("customer_id", "bigint", [])])
    joins = _inferred_joins("src", [orders, customers], known=[])
    assert len(joins) == 1
    assert "overlap_ratio" not in joins[0].evidence
    assert joins[0].confidence == 0.5


# ==========================================================================


# ==========================================================================
# 读取层：覆盖合并
# ==========================================================================

def test_level_property_falls_back_to_source():
    from dataswarm.knowledge.engine.semantic.model import JoinPathMeta

    def _join(sources: list[str], evidence: dict | None = None) -> JoinPathMeta:
        return JoinPathMeta(
            source_id="src", source_type="mysql",
            left_column_id="col:mysql:src:shop.a.x",
            right_column_id="col:mysql:src:shop.b.y",
            left_table_id="tbl:mysql:src:shop.a",
            right_table_id="tbl:mysql:src:shop.b",
            source=sources, evidence=evidence or {},
        )

    assert _join(["foreign_key"]).level == "declared"
    assert _join(["view_definition"]).level == "declared"
    assert _join(["table_lineage"]).level == "lineage"
    assert _join(["naming_convention"]).level == "inferred"
    assert _join(["something_else"]).level == "unknown"
    assert _join(["naming_convention"], {"level": "declared"}).level == "declared"


# ==========================================================================
# 读取层：覆盖合并（latest_published_snapshot）
# ==========================================================================

def _publish_snapshot_with_joins(semantic_db, joins):
    """落一个含给定 joins 的 published 快照（最小化绕过采集链）。"""
    from dataswarm.knowledge.engine.semantic.model import DatabaseMeta, DataSourceMeta, MetadataSnapshot

    orders = _table("orders", [("order_id", "bigint", []), ("customer_id", "bigint", [])])
    customers = _table("customers", [("customer_id", "bigint", [])])
    snapshot = MetadataSnapshot(
        "snapshot:src:run-1", "run-1",
        DataSourceMeta("src", "mysql", "mysql://db:3306/shop"),
        [DatabaseMeta("src", "mysql", "shop")],
        [orders, customers],
        joins=joins,
    )
    repository.save_snapshot(snapshot, "published")
    return snapshot


def test_join_status_overlay_verified_upgrades_level(semantic_db, monkeypatch):
    from dataswarm.knowledge.engine.semantic.model import JoinPathMeta

    monkeypatch.setattr(repository, "current_source",
                        lambda _sid: {"source_id": "src", "binding_generation": 1, "enabled": 1,
                                      "current_snapshot_id": ""})
    inferred = JoinPathMeta(
        source_id="src", source_type="mysql",
        left_column_id="col:mysql:src:shop.orders.customer_id",
        right_column_id="col:mysql:src:shop.customers.customer_id",
        left_table_id="tbl:mysql:src:shop.orders",
        right_table_id="tbl:mysql:src:shop.customers",
        cardinality="unknown", confidence=0.5,
        source=["naming_convention"], evidence={"level": "inferred"},
        status="candidate",
    )
    _publish_snapshot_with_joins(semantic_db, [inferred])
    # 人工确认前：推断级 candidate
    snap = repository.latest_published_snapshot("src")
    assert snap.joins[0].level == "inferred" and snap.joins[0].status == "candidate"

    repository.save_join_status(
        inferred.node_id, "src", repository.JOIN_STATUS_VERIFIED, "alice")
    snap = repository.latest_published_snapshot("src")
    join = snap.joins[0]
    assert join.status == "verified"
    assert join.level == "declared"
    assert "manual_confirm" in join.source
    assert join.confidence == 1.0
    assert join.node_id == inferred.node_id  # 端点不变（覆盖不重建）


def test_join_status_overlay_rejected_removes_edge(semantic_db, monkeypatch):
    from dataswarm.knowledge.engine.semantic.model import JoinPathMeta

    monkeypatch.setattr(repository, "current_source",
                        lambda _sid: {"source_id": "src", "binding_generation": 1, "enabled": 1,
                                      "current_snapshot_id": ""})
    inferred = JoinPathMeta(
        source_id="src", source_type="mysql",
        left_column_id="col:mysql:src:shop.orders.customer_id",
        right_column_id="col:mysql:src:shop.customers.customer_id",
        left_table_id="tbl:mysql:src:shop.orders",
        right_table_id="tbl:mysql:src:shop.customers",
        source=["naming_convention"], evidence={"level": "inferred"},
        status="candidate",
    )
    _publish_snapshot_with_joins(semantic_db, [inferred])
    repository.save_join_status(
        inferred.node_id, "src", repository.JOIN_STATUS_REJECTED, "alice")
    snap = repository.latest_published_snapshot("src")
    assert snap.joins == []
