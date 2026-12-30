# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""schema/ensure.py 的方言完整性测试（阶段 0：mysql 方言启用）。

关键约定：
- **sqlite 是基线方言**（首装必有）；切 mysql 元库时缺基线表必须大声失败，
  绝不静默建半套 schema。
- 仓库真相源 ``deploy/schema/ddl/`` 里 mysql 表集合必须覆盖 sqlite 基线——
  这条测试会拦住「新加表只写了部分方言」的回归。
- **doris 元库已弃用**：2026-10-24 doris 方言 DDL 全部删除，加载 doris 方言
  大声失败是**目标行为**。
"""
from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from dataswarm.knowledge.engine.common.schema import ensure

# ensure._load_statements 期望的是 schema 根目录（内部自己拼 ddl 子目录）
REPO_SCHEMA = Path(__file__).resolve().parents[3] / "deploy" / "schema"
REPO_DDL = REPO_SCHEMA / "ddl"

# 2026-10-09 收口口径：21 存量 + 6 指标 + verified_sql + schema_snapshots；
# 之后加表须同步更新此数
# 2026-10-10：退役 dw_bi_metrics / dw_bi_metric_bindings / dw_metric_queries 三张旧表后 29 → 26
# 2026-10-12：语义层深集成补齐——同事 6 张表（dw_semantic_runs/snapshots/
# profile/change_events/alerts + dw_ontology_terms）补 mysql 方言后 26 → 32；
# 同日退役 dw_metric_schema_snapshots（schema 锚点改 release manifest 的
# semantic_refs，真相源在 dw_semantic_snapshots）→ 31
# 2026-12-03：数据开发删除（任务、工作流、实例、分层登记、血缘、计划共 10 张表）→ 32
# 2026-12-08：新增 dw_knowledge_derivation_jobs（知识派生任务状态）→ 33
# 2026-12-10：新增 dw_ontology_workbench（本体工作台的实体结构、手动关系与领域视图）→ 34
# 2026-12-25：G4/G5 新增 dw_ontology_releases、dw_workspace_release_state、dw_product_sessions → 37
# 2026-12-30：移除旧 Release 表，新增安装、绑定、引用与重试表。
BASELINE_TABLE_COUNT = 42  # Analysis runtime + multi-source + knowledge extraction + G8 task/artifact tables.


def _copy_dialect(dst: Path, *patterns: str) -> None:
    """把真相源里匹配 pattern 的 DDL 拷进 dst/ddl/（ensure 的目录约定）。"""
    ddl_dir = dst / "ddl"
    ddl_dir.mkdir(parents=True, exist_ok=True)
    for pattern in patterns:
        for f in REPO_DDL.glob(pattern):
            shutil.copy(f, ddl_dir / f.name)


def test_repo_mysql_ddl_covers_sqlite_baseline():
    """真相源里 mysql 表集合不得比 sqlite 基线缺表。"""
    sqlite_tables = ensure._table_names(ensure._load_statements(REPO_SCHEMA, "sqlite"))
    mysql_tables = ensure._table_names(ensure._load_statements(REPO_SCHEMA, "mysql"))
    assert len(sqlite_tables) == BASELINE_TABLE_COUNT
    assert not (sqlite_tables - mysql_tables), \
        f"mysql DDL 缺基线表: {sorted(sqlite_tables - mysql_tables)}"


def test_table_names_excludes_indexes():
    """索引语句不算表——sqlite 索引单独成文件，混入会让 mysql 侧永远误报缺表。"""
    sqlite_tables = ensure._table_names(ensure._load_statements(REPO_SCHEMA, "sqlite"))
    assert "idx_bi_metric_owner" not in sqlite_tables
    assert "idx_metric_qlog_ws" not in sqlite_tables
    assert "dw_datasources" in sqlite_tables


def test_doris_metadata_is_deprecated_by_design():
    """doris 元库被拒绝是目标行为：2026-10-24 doris 方言 DDL 已全部删除，
    加载即大声失败（不会静默建出空 schema）。"""
    assert not list(REPO_DDL.glob("*.ddl.doris.sql")), "若 doris 已回填方言，请同步更新本测试与弃用策略"
    with pytest.raises(RuntimeError) as excinfo:
        ensure._load_statements(REPO_SCHEMA, "doris")
    assert "doris" in str(excinfo.value)


def test_mysql_suffix_registered():
    """mysql 必须已注册进方言后缀表。"""
    assert ensure._DIALECT_SUFFIX.get("mysql") == ".mysql."


def test_completeness_guard_raises_with_missing_table(tmp_path):
    """mysql 元库缺基线表 → 大声失败并列出缺失表名，不建半套 schema。"""
    _copy_dialect(tmp_path, "*.ddl.sqlite.sql", "*.ddl.mysql.sql")
    (tmp_path / "ddl" / "dw_datasources.ddl.mysql.sql").unlink()  # 抽掉一张

    statements = ensure._load_statements(tmp_path, "mysql")
    with pytest.raises(RuntimeError) as excinfo:
        ensure._check_dialect_completeness(tmp_path, "mysql", statements)
    assert "dw_datasources" in str(excinfo.value)
    assert "不完整" in str(excinfo.value)


def test_completeness_guard_passes_when_aligned(tmp_path):
    """方言对齐时守卫静默通过；sqlite 自身永远跳过。"""
    _copy_dialect(tmp_path, "*.ddl.sqlite.sql", "*.ddl.mysql.sql")
    ensure._check_dialect_completeness(
        tmp_path, "mysql", ensure._load_statements(tmp_path, "mysql"))  # 不抛即通过
    ensure._check_dialect_completeness(
        tmp_path, "sqlite", ensure._load_statements(tmp_path, "sqlite"))


def test_sentinel_accepts_sqlite_only_dir(tmp_path, monkeypatch):
    """目录哨兵只认 sqlite 基线——只有 sqlite 文件的目录也能解析。"""
    _copy_dialect(tmp_path, "*.ddl.sqlite.sql")
    monkeypatch.setenv("JIUWENSWARM_DEPLOY_SCHEMA_DIR", str(tmp_path))
    assert ensure.resolve_schema_dir() == tmp_path.resolve()


def test_unknown_dialect_rejected(tmp_path, monkeypatch):
    """未知元库类型显式报错（duckdb/pg 等不在支持列表）。"""
    _copy_dialect(tmp_path, "*.ddl.sqlite.sql", "*.ddl.mysql.sql")
    monkeypatch_ref = "duckdb://localhost/x"
    original = ensure.db_connector.parse_db_ref
    monkeypatch.setattr(
        ensure.db_connector, "parse_db_ref",
        lambda ref: {"type": "duckdb"} if ref == monkeypatch_ref else original(ref))
    with pytest.raises(RuntimeError) as excinfo:
        ensure.ensure_system_schema(monkeypatch_ref, schema_dir=tmp_path)
    assert "duckdb" in str(excinfo.value)


def test_ensure_sqlite_end_to_end_unchanged(tmp_path):
    """sqlite 路径零回归：真实 ensure 全流程在临时 sqlite 建出全部基线表。"""
    import sqlite3

    db_file = tmp_path / "meta.db"
    result = ensure.ensure_system_schema(
        f"sqlite://{db_file}".replace("\\", "/"), schema_dir=REPO_SCHEMA)
    assert result["dialect"] == "sqlite"
    # ensured 含索引语句（27 表 + 11 索引）；按表名集合断言更稳
    baseline = ensure._table_names(ensure._load_statements(REPO_SCHEMA, "sqlite"))
    assert baseline <= set(result["ensured_tables"]), \
        f"缺表: {sorted(baseline - set(result['ensured_tables']))}"
    with sqlite3.connect(db_file) as conn:
        tables = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    assert {"dw_datasources", "dw_metric_defs"} <= tables


def test_package_fallback_serves_wheel_installations(tmp_path, monkeypatch):
    """whl 安装形态：无 env / 无 runtime / 无仓根时落到包内 resources 兜底。

    whl 目标机没有仓库检出（_REPO 落空），runtime 目录 deploy-schema 只由
    scripts/dw-ops/sync_schema.py 写入且脚本不随包分发（_RUNTIME 落空）——
    包内 dataswarm/resources/deploy-schema（构建时注入）是唯一可用候选。
    """
    pkg_schema = tmp_path / "pkg-schema"
    (pkg_schema / "ddl").mkdir(parents=True)
    (pkg_schema / "ddl" / "dw_datasources.ddl.sqlite.sql").write_text(
        "-- stub\n", encoding="utf-8")
    monkeypatch.delenv("JIUWENSWARM_DEPLOY_SCHEMA_DIR", raising=False)
    monkeypatch.setattr(
        ensure, "get_user_workspace_dir", lambda: tmp_path / "no-runtime")
    monkeypatch.setattr(ensure, "_REPO_DEPLOY_SCHEMA", tmp_path / "no-repo")
    monkeypatch.setattr(ensure, "_PACKAGE_DEPLOY_SCHEMA", pkg_schema)
    assert ensure.resolve_schema_dir() == pkg_schema.resolve()


def test_package_fallback_skipped_when_absent(tmp_path, monkeypatch):
    """包内候选不存在时行为不变：dev/源码检出仍按原链解析（仓根命中）。"""
    _copy_dialect(tmp_path / "repo-schema", "*.ddl.sqlite.sql")
    monkeypatch.delenv("JIUWENSWARM_DEPLOY_SCHEMA_DIR", raising=False)
    monkeypatch.setattr(
        ensure, "get_user_workspace_dir", lambda: tmp_path / "no-runtime")
    monkeypatch.setattr(ensure, "_REPO_DEPLOY_SCHEMA", tmp_path / "repo-schema")
    monkeypatch.setattr(ensure, "_PACKAGE_DEPLOY_SCHEMA", tmp_path / "no-package")
    assert ensure.resolve_schema_dir() == (tmp_path / "repo-schema").resolve()
