# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""semantic/repository.py 维值字典持久化单测（阶段 A：dw_semantic_value_dict）。

覆盖：save 幂等（同快照重跑先清后插）、purge 旧快照清理、recall 全等/子串
分档与 NFKC 归一化匹配、LIKE 通配符转义、触顶截断。
"""
from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta

import pytest

from dataswarm.knowledge.engine.semantic import repository
from dataswarm.knowledge.engine.semantic.model import DataSourceMeta, MetadataSnapshot


def _snapshot(source_id="src", snapshot_id="snap-1", status="published"):
    from dataswarm.knowledge.engine.common import workspace_context

    conn = repository._connect()
    try:
        workspace_id = workspace_context.current_workspace().workspace_id or "default"
        repository._exec(conn, "INSERT OR IGNORE INTO dw_datasources "
                         "(source_id,workspace_id,physical_key,source_type,config,db_ref,created_at,updated_at) "
                         "VALUES (?,?,?,?,?,?,?,?)",
                         (source_id, workspace_id, f"test:{source_id}", "csv", "{}", "", "now", "now"))
        conn.commit()
    finally:
        conn.close()
    snapshot = MetadataSnapshot(snapshot_id, f"run-{snapshot_id}", DataSourceMeta(source_id, "csv", ""))
    repository.save_snapshot(snapshot, status)
    return snapshot


@pytest.fixture()
def published_snapshot(semantic_db):
    return _snapshot()


@pytest.fixture()
def dict_rows():
    # value_id 由 save_value_dict 内部按 (snapshot_id, column_id, value_text) 生成
    return [
        {
            "column_id": "col:mysql:src:shop.orders.region",
            "table_id": "tbl:mysql:src:shop.orders",
            "value_text": "华东",
            "value_norm": "华东",
        },
        {
            "column_id": "col:mysql:src:shop.orders.region",
            "table_id": "tbl:mysql:src:shop.orders",
            "value_text": "SP",
            "value_norm": "sp",
        },
        {
            "column_id": "col:mysql:src:shop.orders.status",
            "table_id": "tbl:mysql:src:shop.orders",
            "value_text": "paid",
            "value_norm": "paid",
        },
    ]


def test_save_and_recall_exact_then_substring(published_snapshot, dict_rows):
    written = repository.save_value_dict("src", "snap-1", dict_rows)
    assert written == 3

    # 全等命中置顶（NFKC+lower 归一化：SP → sp）
    hits = repository.recall_value_dict("src", "SP")
    assert [h["value_text"] for h in hits] == ["SP"]

    # 子串命中（"paid" 查 "ai"）
    hits = repository.recall_value_dict("src", "ai")
    assert [h["value_text"] for h in hits] == ["paid"]
    assert hits[0]["match_type"] == "substring"

    # 全等与子串并存时全等在前
    hits = repository.recall_value_dict("src", "pa")
    texts = [h["value_text"] for h in hits]
    assert "paid" in texts and texts[0] == "paid"


def test_save_rerun_same_snapshot_is_idempotent(published_snapshot, dict_rows):
    repository.save_value_dict("src", "snap-1", dict_rows)
    # 同快照重跑：只写子集，旧行应被清理
    subset = [dict_rows[0]]
    repository.save_value_dict("src", "snap-1", subset)
    hits = repository.recall_value_dict("src", "paid")
    assert hits == []
    hits = repository.recall_value_dict("src", "华东")
    assert len(hits) == 1


def test_purge_keeps_only_requested_snapshots(published_snapshot, dict_rows):
    repository.save_value_dict("src", "snap-1", dict_rows)
    repository.save_value_dict("src", "snap-2", [dict_rows[2]])
    _snapshot(snapshot_id="snap-2")
    removed = repository.purge_value_dict("src", keep_snapshot_ids=["snap-2"])
    assert removed == 1
    assert repository.recall_value_dict("src", "华东") == []
    assert repository.recall_value_dict("src", "paid") != []


def test_recall_escapes_like_wildcards(published_snapshot):
    # 值本身含 % 与 _：子串查询不得被通配符放大
    rows = [
        {
            "value_id": "col:mysql:src:shop.t.c|pct",
            "column_id": "col:mysql:src:shop.t.c",
            "table_id": "tbl:mysql:src:shop.t",
            "value_text": "50%",
            "value_norm": "50%",
        },
        {
            "value_id": "col:mysql:src:shop.t.c|underscore",
            "column_id": "col:mysql:src:shop.t.c",
            "table_id": "tbl:mysql:src:shop.t",
            "value_text": "a_b",
            "value_norm": "a_b",
        },
        {
            "value_id": "col:mysql:src:shop.t.c|plain",
            "column_id": "col:mysql:src:shop.t.c",
            "table_id": "tbl:mysql:src:shop.t",
            "value_text": "axb",
            "value_norm": "axb",
        },
    ]
    repository.save_value_dict("src", "snap-1", rows)
    # 查 "a_"：不应命中 a_b 之外的 axb（_ 未转义会把 axb 带出来）
    hits = repository.recall_value_dict("src", "a_")
    assert [h["value_text"] for h in hits] == ["a_b"]
    # 查 "0%"：不应命中任何值（% 作为字面量）
    hits = repository.recall_value_dict("src", "0%")
    assert [h["value_text"] for h in hits] == ["50%"]


def test_recall_empty_query_returns_empty(semantic_db, dict_rows):
    repository.save_value_dict("src", "snap-1", dict_rows)
    assert repository.recall_value_dict("src", "  ") == []


def test_save_hard_cap_truncates(semantic_db):
    rows = [
        {
            "column_id": "col:mysql:src:shop.t.c",
            "table_id": "tbl:mysql:src:shop.t",
            "value_text": f"v{i}",
            "value_norm": f"v{i}",
        }
        for i in range(repository.VALUE_DICT_ROW_HARD_CAP + 5)
    ]
    written = repository.save_value_dict("src", "snap-1", rows)
    assert written == repository.VALUE_DICT_ROW_HARD_CAP


def test_same_value_across_snapshots_coexists(semantic_db, published_snapshot, dict_rows):
    """同列同值在不同快照各自成行（value_id 含 snapshot_id，不撞主键）。"""
    repository.save_value_dict("src", "snap-1", dict_rows)
    repository.save_value_dict("src", "snap-2", [dict_rows[2]])  # 同列同值 paid
    with sqlite3.connect(semantic_db) as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM dw_semantic_value_dict WHERE value_norm='paid'"
        ).fetchone()[0] == 2
    _snapshot(snapshot_id="snap-2")
    hits = repository.recall_value_dict("src", "paid")
    assert len(hits) >= 1
    # 清掉 snap-1 后 snap-2 的行仍在
    repository.purge_value_dict("src", keep_snapshot_ids=["snap-2"])
    assert repository.recall_value_dict("src", "paid") != []


def _value_row(source_id, text):
    return {"column_id": f"col:csv:{source_id}:default.orders.region",
            "table_id": f"tbl:csv:{source_id}:default.orders", "value_text": text, "value_norm": text}


def _stored_value_ids(path):
    with sqlite3.connect(path) as connection:
        return [row[0] for row in connection.execute("SELECT value_id FROM dw_semantic_value_dict")]


@pytest.mark.parametrize("status", [None, "staged", "failed"])
def test_unpublished_dictionary_is_invisible_to_all_readers(semantic_db, status):
    if status:
        _snapshot(status=status)
    repository.save_value_dict("src", "snap-1", [_value_row("src", "unpublished-region")])
    stored_ids = _stored_value_ids(semantic_db)
    assert stored_ids  # Storage exists; visibility must come from publication.

    assert repository.recall_value_dict("src", "unpublished-region") == []
    assert repository.recall_value_dict("src", "region") == []
    assert repository.list_value_dict_texts("src") == []
    assert repository.get_value_dict_rows(["src"], stored_ids) == []


def test_failed_and_staged_dictionaries_do_not_replace_published_values(semantic_db):
    _snapshot(snapshot_id="published")
    repository.save_value_dict("src", "published", [_value_row("src", "east")])
    for snapshot_id, status in (("staged", "staged"), ("failed", "failed")):
        _snapshot(snapshot_id=snapshot_id, status=status)
        repository.save_value_dict("src", snapshot_id, [_value_row("src", "south")])

    assert repository.recall_value_dict("src", "east")[0]["snapshot_id"] == "published"
    assert repository.recall_value_dict("src", "south") == []
    assert repository.recall_value_dict("src", "outh") == []
    assert [text for _, text in repository.list_value_dict_texts("src")] == ["east"]
    rows = repository.get_value_dict_rows(["src"], _stored_value_ids(semantic_db))
    assert [(row["snapshot_id"], row["value_text"]) for row in rows] == [("published", "east")]


def test_same_second_publications_select_latest_without_relying_on_purge(monkeypatch, semantic_db):
    class Clock:
        tick = 0

        @classmethod
        def now(cls):
            cls.tick += 1
            return datetime(2026, 1, 1) + timedelta(microseconds=cls.tick)

    monkeypatch.setattr(repository, "datetime", Clock)
    # Reverse lexical IDs ensure second-level timestamps plus an ID tie-break
    # cannot accidentally make this test pass.
    _snapshot(snapshot_id="snap-z")
    repository.save_value_dict("src", "snap-z", [_value_row("src", "old")])
    _snapshot(snapshot_id="snap-a")
    repository.save_value_dict("src", "snap-a", [_value_row("src", "new")])

    assert repository.latest_published_snapshot("src").snapshot_id == "snap-a"
    assert repository.recall_value_dict("src", "old") == []
    assert repository.recall_value_dict("src", "new")[0]["snapshot_id"] == "snap-a"
    assert [text for _, text in repository.list_value_dict_texts("src")] == ["new"]
    assert {row["snapshot_id"] for row in repository.get_value_dict_rows(
        ["src"], _stored_value_ids(semantic_db))} == {"snap-a"}


def test_bulk_lookup_uses_each_sources_latest_publication(semantic_db):
    for source_id in ("src-a", "src-b"):
        _snapshot(source_id=source_id, snapshot_id=f"{source_id}-published")
        repository.save_value_dict(source_id, f"{source_id}-published", [_value_row(source_id, "east")])
        _snapshot(source_id=source_id, snapshot_id=f"{source_id}-staged", status="staged")
        repository.save_value_dict(source_id, f"{source_id}-staged", [_value_row(source_id, "south")])
    all_ids = _stored_value_ids(semantic_db)

    assert {row["source_id"] for row in repository.get_value_dict_rows(["src-a", "src-b"], all_ids)} == {
        "src-a", "src-b",
    }
    single_source = repository.get_value_dict_rows(["src-a"], all_ids)
    assert len(single_source) == 1
    assert single_source[0]["source_id"] == "src-a"
    assert single_source[0]["snapshot_id"] == "src-a-published"


def test_value_readers_use_only_current_workspace_metadata(monkeypatch, semantic_db, tmp_path):
    from dataswarm.knowledge.engine.common.schema.ensure import ensure_system_schema

    _snapshot()
    repository.save_value_dict("src", "snap-1", [_value_row("src", "workspace-a")])
    first_ids = _stored_value_ids(semantic_db)
    second_path = tmp_path / "other-workspace.sqlite"
    second_ref = f"sqlite://{second_path}"
    monkeypatch.setenv("JIUWENSWARM_ORCH_DB", second_ref)
    ensure_system_schema(second_ref)
    _snapshot()
    repository.save_value_dict("src", "snap-1", [_value_row("src", "workspace-b")])

    assert repository.recall_value_dict("src", "workspace-a") == []
    assert [text for _, text in repository.list_value_dict_texts("src")] == ["workspace-b"]
    assert repository.get_value_dict_rows(["src"], first_ids) == []
    assert repository.recall_value_dict("src", "workspace-b")


# ==========================================================================
# 抽取层（service.extract_value_dict，L1 第四路数据面）
# ==========================================================================

def _snapshot_for_extract(*, include_region: bool = True):
    from dataswarm.knowledge.engine.semantic.model import ColumnMeta, DatabaseMeta, DataSourceMeta, MetadataSnapshot, TableMeta

    columns = [
        ColumnMeta("src", "mysql", "shop", "orders", "order_status",
                   data_type="varchar", ordinal=1, comment="订单状态"),
    ]
    if include_region:
        columns.append(
            ColumnMeta("src", "mysql", "shop", "orders", "region",
                       data_type="varchar", ordinal=2, comment="销售区域"))
    # 高基数（应被 distinct 门槛拦下）与敏感列（应被排除）与数值列（无取值语义）
    columns.append(ColumnMeta("src", "mysql", "shop", "orders", "phone",
                              data_type="varchar", ordinal=3, is_sensitive=True))
    columns.append(ColumnMeta("src", "mysql", "shop", "orders", "amount",
                              data_type="decimal", ordinal=4))
    table = TableMeta("src", "mysql", "shop", "orders", columns=columns)
    return MetadataSnapshot(
        "snapshot:src:run-1", "run-1",
        DataSourceMeta("src", "mysql", "mysql://db:3306/shop"),
        [DatabaseMeta("src", "mysql", "shop")],
        [table],
    )


def _query_stub(responses: dict[str, list[dict]]):
    """按 SQL 片段匹配返回预置结果（未匹配抛错走单列跳过分支）。"""
    def _query(db_ref, sql, limit=None):
        for fragment, rows in responses.items():
            if fragment in sql:
                return rows
        raise RuntimeError(f"unexpected sql: {sql}")

    return _query


def test_extract_value_dict_low_cardinality_only(monkeypatch):
    from dataswarm.knowledge.engine.semantic import service

    snapshot = _snapshot_for_extract()
    monkeypatch.setattr(
        service.db_connector, "query_dict",
        _query_stub({
            # order_status：低基数 → 拉全量值
            "COUNT(DISTINCT `order_status`)": [{"n": 2}],
            "`order_status` AS `v`": [{"v": "paid"}, {"v": "cancelled"}],
            # region：超阈值 → 跳过
            "COUNT(DISTINCT `region`)": [{"n": 9999}],
        }),
    )
    rows = service.extract_value_dict("mysql://db:3306/shop", snapshot)
    # 敏感列/数值列不查询；region 被 distinct 门槛拦下
    cols = {row["column_id"] for row in rows}
    assert all(c.endswith("orders.order_status") for c in cols)
    texts = sorted(row["value_text"] for row in rows)
    assert texts == ["cancelled", "paid"]
    # value_norm 与 repository 读侧同刻度
    assert all(row["value_norm"] == row["value_text"].lower() for row in rows)


def test_extract_value_dict_single_column_failure_skips(monkeypatch):
    from dataswarm.knowledge.engine.semantic import service

    snapshot = _snapshot_for_extract(include_region=False)

    def _query(db_ref, sql, limit=None):
        if "COUNT(DISTINCT" in sql:
            raise RuntimeError("timeout simulated")
        raise AssertionError("values query should not run when count fails")

    monkeypatch.setattr(service.db_connector, "query_dict", _query)
    assert service.extract_value_dict("mysql://db:3306/shop", snapshot) == []


def test_extract_value_dict_env_threshold(monkeypatch):
    from dataswarm.knowledge.engine.semantic import service

    snapshot = _snapshot_for_extract(include_region=False)
    monkeypatch.setenv("DATASWARM_VALUE_DICT_MAX_DISTINCT", "1")
    monkeypatch.setattr(
        service.db_connector, "query_dict",
        _query_stub({
            "COUNT(DISTINCT `order_status`)": [{"n": 2}],  # 2 > 阈值 1 → 跳过
        }),
    )
    assert service.extract_value_dict("mysql://db:3306/shop", snapshot) == []


def test_extract_value_dict_empty_db_ref():
    from dataswarm.knowledge.engine.semantic import service

    assert service.extract_value_dict("", _snapshot_for_extract()) == []


def test_raw_value_identity_preserves_normalization_collisions_and_rewrite_ids(published_snapshot):
    rows = [{**_value_row("src", text), "value_norm": "a"} for text in ("A", "a", "Ａ")]

    assert repository.save_value_dict("src", "snap-1", [*rows, dict(rows[0])]) == 3
    hits = repository.recall_value_dict("src", "ａ")
    first_ids = {hit["value_text"]: hit["value_id"] for hit in hits}
    assert set(first_ids) == {"A", "a", "Ａ"}
    assert len(set(first_ids.values())) == 3
    assert all(hit["match_type"] == "exact" for hit in hits)

    assert repository.save_value_dict("src", "snap-1", list(reversed(rows))) == 3
    rewritten = repository.recall_value_dict("src", "a")
    assert {hit["value_text"]: hit["value_id"] for hit in rewritten} == first_ids
    assert {text for _, text in repository.list_value_dict_texts("src")} == {"A", "a", "Ａ"}
    assert len(repository.get_value_dict_rows(["src"], list(first_ids.values()))) == 3


def test_duplicate_raw_values_do_not_consume_dictionary_row_cap(monkeypatch, published_snapshot):
    monkeypatch.setattr(repository, "VALUE_DICT_ROW_HARD_CAP", 2)
    first = _value_row("src", "a")
    rows = [first, dict(first), _value_row("src", "b"), _value_row("src", "c")]

    assert repository.save_value_dict("src", "snap-1", rows) == 2
    assert {text for _, text in repository.list_value_dict_texts("src")} == {"a", "b"}


def test_value_read_queries_keep_empty_latest_generation_and_avoid_correlated_topn(monkeypatch, semantic_db):
    """Exercise emitted queries, including the Doris-incompatible SQL shape.

    Source A has a newly published empty dictionary; B has published values and
    a newer staged generation; C is outside the requested sources. Joining only
    generations with values would incorrectly resurrect A's old values.
    """
    import sqlglot
    from sqlglot import exp
    from sqlglot.optimizer.scope import traverse_scope

    for source_id in ("src-a", "src-b", "src-c"):
        snapshot_id = f"{source_id}-published"
        _snapshot(source_id=source_id, snapshot_id=snapshot_id)
        repository.save_value_dict(source_id, snapshot_id, [_value_row(source_id, "east")])
    _snapshot(source_id="src-a", snapshot_id="src-a-empty")
    _snapshot(source_id="src-b", snapshot_id="src-b-staged", status="staged")
    repository.save_value_dict("src-b", "src-b-staged", [_value_row("src-b", "south")])
    all_ids = _stored_value_ids(semantic_db)
    fetched_sql = []
    fetch = repository._fetch_dicts

    def record_and_fetch(conn, sql, params=()):
        if "dw_semantic_value_dict" in sql:
            fetched_sql.append(sql)
        return fetch(conn, sql, params)

    monkeypatch.setattr(repository, "_fetch_dicts", record_and_fetch)

    assert repository.recall_value_dict("src-a", "east") == []
    assert repository.list_value_dict_texts("src-a") == []
    rows = repository.get_value_dict_rows(["src-a", "src-b"], all_ids)
    assert [(row["source_id"], row["value_text"]) for row in rows] == [("src-b", "east")]
    assert len(fetched_sql) == 4  # exact, substring, embedding corpus, bulk hit lookup
    for sql in fetched_sql:
        parsed = sqlglot.parse_one(sql, read="doris")
        # Publication visibility is evaluated within each data-read statement.
        assert {table.name for table in parsed.find_all(exp.Table)} == {
            "dw_semantic_value_dict", "dw_semantic_snapshots",
        }
        for scope in traverse_scope(parsed):
            assert not (scope.is_correlated_subquery and scope.expression.args.get("limit")), sql
