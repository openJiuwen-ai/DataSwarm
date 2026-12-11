# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""多工作空间的元库隔离单测（docs/archive/delivered/multi-workspace-datasource-plan.md P1-6）。

双工作空间（各自独立 sqlite 元数据库）下：
- init_db 按 set_current 的工作空间路由，表建在各自的元库里
- 多工作空间缺上下文时大声失败
- 重复的元库引用在启动校验时被拒绝
"""

from __future__ import annotations

import sqlite3
import textwrap

import pytest

from dataswarm.knowledge.engine.common import workspace_context as wc
from dataswarm.knowledge.engine.common import workspace_store as _ws
from dataswarm.knowledge.engine.common import meta_db as orch_db


@pytest.fixture()
def two_workspace_env(monkeypatch, tmp_path):
    """顶层默认工作空间 + 两个具名工作空间，各自独立 sqlite 元库。

    顶层 metadata_db 指向 decoy 库（不预创建）：复现「新加工作空间元库 ≠
    顶层默认元库」的真实配置形态；JIUWENSWARM_ORCH_DB 清空防串。
    """
    ecom_meta = tmp_path / "meta_ecommerce.db"
    bank_meta = tmp_path / "meta_bank.db"
    default_meta = tmp_path / "meta_default.db"
    ecom_biz = tmp_path / "ecommerce.db"
    bank_biz = tmp_path / "bank.db"
    for p in (ecom_meta, bank_meta, ecom_biz, bank_biz):
        p.write_text("", encoding="utf-8")
    cfg = tmp_path / "datasource.yaml"
    cfg.write_text(
        textwrap.dedent(f"""
        default_db: sqlite://{ecom_biz}
        metadata_db: sqlite://{default_meta}
        workspaces:
          ecommerce:
            name: 电商数仓
            default_db: sqlite://{ecom_biz}
            metadata_db: sqlite://{ecom_meta}
          bank:
            name: 银行数仓
            default_db: sqlite://{bank_biz}
            metadata_db: sqlite://{bank_meta}
    """),
        encoding="utf-8",
    )
    monkeypatch.setattr(wc, "_config_path", lambda: cfg)
    # custom 工作空间注册表也指向 tmp：不读开发者机器的真实 ~/.dataswarm/
    monkeypatch.setattr(_ws, "_config_dir", lambda: tmp_path)
    monkeypatch.delenv("JIUWENSWARM_ORCH_DB", raising=False)
    # 同进程前序用例可能遗留会话工作空间 env（会让「缺上下文」用例拿到上下文）
    monkeypatch.delenv("JIUWENSWARM_WORKSPACE_ID", raising=False)
    # 模块级默认元库在 import 时已按真实机器 config 定型；指向独立 decoy，
    # 保证「顶层默认元库 ≠ 工作空间元库」在本测试内确定成立（回归前提）。
    monkeypatch.setattr(orch_db, "META_DB_REF", f"sqlite://{default_meta}")
    return {"ecommerce": ecom_meta, "bank": bank_meta, "default": default_meta}


def _tables(path) -> set[str]:
    con = sqlite3.connect(path)
    try:
        return {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    finally:
        con.close()


def test_multi_workspace_without_context_fails_loudly(two_workspace_env):
    """多工作空间缺上下文 → WORKSPACE_CONTEXT_REQUIRED（决策八-1）。"""
    with pytest.raises(wc.WorkspaceContextRequired):
        orch_db._connect(None)


def test_init_db_ensures_workspace_meta_not_default(two_workspace_env):
    """回归：工作空间 sqlite 元库 ≠ 顶层默认元库时，ensure 必须落在工作空间自己的元库。

    事故形态：init_db 在工作空间上下文下错误回退模块级的默认元库，
    导致新工作空间启动后元表永远建不出来——表全建到默认库去了。
    """
    token = wc.set_current("bank")
    try:
        orch_db.init_db()
    finally:
        wc.reset(token)

    # 表必须建在 bank 工作空间自己的元库
    assert "dw_datasources" in _tables(two_workspace_env["bank"])
    # 顶层默认元库（decoy）不允许被 bank 工作空间的 init 误建/误写
    assert not two_workspace_env["default"].exists()


def test_meta_tables_are_built_in_each_workspace_meta(two_workspace_env):
    """两个工作空间各自建表：表分别出现在各自的元库，互不混用。"""
    for workspace in ("ecommerce", "bank"):
        token = wc.set_current(workspace)
        try:
            orch_db.init_db()
        finally:
            wc.reset(token)

    ecom_tables = _tables(two_workspace_env["ecommerce"])
    bank_tables = _tables(two_workspace_env["bank"])
    assert "dw_datasources" in ecom_tables
    assert "dw_datasources" in bank_tables
    assert not two_workspace_env["default"].exists()


def test_duplicate_metadata_ref_blocks_bootstrap(two_workspace_env):
    """重复 metadata_db_ref 启动校验：list_workspaces 抛 DuplicateMetadataRef（9.5）。"""
    from dataswarm.knowledge.service import bootstrap

    assert callable(bootstrap.start)
    # 直接测配置解析层：同元库两个 workspace 必须拒绝
    wc._config_path().write_text(
        textwrap.dedent("""
        workspaces:
          a:
            default_db: sqlite:///a.db
            metadata_db: sqlite:///same_meta.db
          b:
            default_db: sqlite:///b.db
            metadata_db: sqlite:///same_meta.db
    """),
        encoding="utf-8",
    )
    with pytest.raises(wc.DuplicateMetadataRef):
        wc.list_workspaces()
