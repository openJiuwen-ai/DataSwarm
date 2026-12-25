# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
from __future__ import annotations

import textwrap

import pytest

from dataswarm.knowledge.engine.common import workspace_context as wc


def _write_config(monkeypatch, tmp_path, content: str):
    path = tmp_path / "datasource.yaml"
    path.write_text(textwrap.dedent(content), encoding="utf-8")
    monkeypatch.setattr(wc, "_config_path", lambda: path)
    # 隔离 UI 工作空间注册库：否则本机 ~/.jiuwenswarm/config/workspaces.db 的
    # 真实记录会并入 _workspace_records，把"单空间"用例变成多空间。
    from dataswarm.knowledge.engine.common import workspace_store

    registry = tmp_path / "isolated_workspaces.db"
    monkeypatch.setattr(workspace_store, "_registry_path", lambda: registry)


_TWO_WS = """
    default_db: sqlite:///biz.db
    metadata_db: sqlite:///meta.db
    workspaces:
      ecommerce:
        name: 电商数仓
        default_db: sqlite:///ecommerce.db
        metadata_db: sqlite:///meta_ecommerce.db
      bank:
        name: 银行数仓
        default_db: sqlite:///bank.db
        metadata_db: sqlite:///meta_bank.db
"""


def test_single_workspace_legacy_resolves_default(monkeypatch, tmp_path):
    _write_config(monkeypatch, tmp_path, """
        default_db: sqlite:///biz.db
        metadata_db: sqlite:///meta.db
    """)
    context = wc.resolve()
    assert context.workspace_id == "default"
    assert wc.business_db_ref() == "sqlite:///biz.db"


def test_multiple_workspaces_require_context(monkeypatch, tmp_path):
    _write_config(monkeypatch, tmp_path, """
        workspaces:
          ecommerce:
            default_db: sqlite:///ecommerce.db
            metadata_db: sqlite:///meta_ecommerce.db
          bank:
            default_db: sqlite:///bank.db
            metadata_db: sqlite:///meta_bank.db
    """)
    with pytest.raises(wc.WorkspaceContextRequired):
        wc.resolve()
    assert wc.resolve("bank").business_db_ref == "sqlite:///bank.db"


def test_duplicate_metadata_refs_are_rejected(monkeypatch, tmp_path):
    _write_config(monkeypatch, tmp_path, """
        workspaces:
          ecommerce:
            default_db: sqlite:///ecommerce.db
            metadata_db: sqlite:///meta.db
          bank:
            default_db: sqlite:///bank.db
            metadata_db: sqlite:///meta.db
    """)
    with pytest.raises(wc.DuplicateMetadataRef):
        wc.list_workspaces()


def test_ref_validation_role_not_restrictive(monkeypatch, tmp_path):
    """role 参数保留透传但不限制 ref 归属（用户决策：接口层放开 role 内容校验）；
    本工作空间的业务库/元库 ref 互相通用，仅 workspace 边界保留。"""
    _write_config(monkeypatch, tmp_path, """
        workspaces:
          bank:
            default_db: sqlite:///bank.db
            metadata_db: sqlite:///meta_bank.db
    """)
    assert wc.validate_ref_in_workspace("bank", "business", "sqlite:///bank.db")
    # 元库 ref + business role → 放行（role 不再限制）
    assert wc.validate_ref_in_workspace("bank", "business", "sqlite:///meta_bank.db")
    # 业务库 ref + metadata role → 放行
    assert wc.validate_ref_in_workspace("bank", "metadata", "sqlite:///bank.db")


# --------------------------------------------------------------------------
# 决策八-4 / 决策九：审计摘要与上下文隔离（多工作空间缺口补齐，2026-09-07）
# --------------------------------------------------------------------------


def test_audit_summary_masks_credentials(monkeypatch, tmp_path):
    """audit_summary 只含 type+database，不带 host/端口（决策八-4）。"""
    _write_config(monkeypatch, tmp_path, """
        workspaces:
          bank:
            default_db: doris://doris-host:9030/bank_dw
            metadata_db: doris://doris-host:9030/data_swarm_bank
    """)
    summary = wc.audit_summary("bank")
    assert summary["workspace_id"] == "bank"
    assert summary["business_ref"] == "doris:bank_dw"
    assert summary["metadata_ref"] == "doris:data_swarm_bank"
    blob = repr(summary)
    assert "doris-host" not in blob and "9030" not in blob


def test_sanitize_ref_sqlite_keeps_filename_only():
    ref = wc.sanitize_ref("sqlite:///home/user/data/warehouse.db")
    assert ref == "sqlite:warehouse.db"
    assert "/" not in ref.replace("sqlite:", "", 1)


def test_contextvar_isolation_between_threads(monkeypatch, tmp_path):
    """ContextVar 按线程隔离：子线程 set 不影响主线程 resolve（决策九）。"""
    import threading

    _write_config(monkeypatch, tmp_path, _TWO_WS)
    got: list[str] = []

    def _run():
        wc.set_current("bank")
        got.append(wc.current_workspace().workspace_id)

    t = threading.Thread(target=_run)
    t.start()
    t.join()
    assert got == ["bank"]
    # 主线程未 set → 多工作空间大声失败，不受子线程影响
    with pytest.raises(wc.WorkspaceContextRequired):
        wc.current_workspace()


def test_set_current_reset_restores(monkeypatch, tmp_path):
    _write_config(monkeypatch, tmp_path, _TWO_WS)
    token = wc.set_current("ecommerce")
    assert wc.current_workspace().workspace_id == "ecommerce"
    wc.reset(token)
    with pytest.raises(wc.WorkspaceContextRequired):
        wc.current_workspace()


def _count_resolutions(monkeypatch) -> list[str | None]:
    """记录每次完整解析（读配置、读登记表、校验唯一性）时的当前工作空间标识。"""
    resolved: list[str | None] = []
    real = wc._workspace_records

    def counting():
        resolved.append(wc._current_workspace_id.get())
        return real()

    monkeypatch.setattr(wc, "_workspace_records", counting)
    return resolved


def test_scope_resolves_workspace_once(monkeypatch, tmp_path):
    """作用域内反复读取当前工作空间，只在进入作用域时完整解析一次。"""
    _write_config(monkeypatch, tmp_path, _TWO_WS)
    resolved = _count_resolutions(monkeypatch)
    token = wc.set_current("bank")
    try:
        contexts = [wc.current_workspace() for _ in range(20)]
    finally:
        wc.reset(token)
    assert {context.metadata_db_ref for context in contexts} == {"sqlite:///meta_bank.db"}
    # 进入作用域时解析一次，之后 20 次读取沿用该结果
    assert resolved == [None]


def test_nested_scope_keeps_outer_resolved_workspace(monkeypatch, tmp_path):
    """内层作用域结束后，外层沿用它进入时解析的结果。"""
    _write_config(monkeypatch, tmp_path, _TWO_WS)
    resolved = _count_resolutions(monkeypatch)
    outer = wc.set_current("ecommerce")
    try:
        inner = wc.set_current("bank")
        try:
            assert wc.current_workspace().workspace_id == "bank"
        finally:
            wc.reset(inner)
        assert wc.current_workspace().workspace_id == "ecommerce"
        # 两个作用域各解析一次
        assert resolved == [None, "ecommerce"]
    finally:
        wc.reset(outer)


def test_scoped_metadata_lookup_reuses_only_the_selected_workspace(monkeypatch, tmp_path):
    _write_config(monkeypatch, tmp_path, _TWO_WS)
    resolved = _count_resolutions(monkeypatch)
    token = wc.set_current("bank")
    try:
        for workspace_id in (None, "bank", " bank "):
            assert wc.metadata_db_ref(workspace_id) == "sqlite:///meta_bank.db"
        assert resolved == [None]
        assert wc.metadata_db_ref("ecommerce") == "sqlite:///meta_ecommerce.db"
        with pytest.raises(wc.WorkspaceNotFound, match="unknown workspace_id"):
            wc.metadata_db_ref("missing")
        with pytest.raises(wc.WorkspaceRefNotAllowed):
            wc.validate_ref_in_workspace("bank", "metadata", "sqlite:///meta_ecommerce.db")
        assert wc.current_workspace().workspace_id == "bank"
    finally:
        wc.reset(token)


def test_scope_reloads_registry_changes_on_next_entry(monkeypatch, tmp_path):
    _write_config(monkeypatch, tmp_path, "")
    registry = _patch_store(monkeypatch, tmp_path, [
        ("bank", "银行", "", "sqlite:///meta_bank.db", "2026-12-14"),
    ])
    token = wc.set_current("bank")
    try:
        registry.update_workspace("bank", name="银行新名称")
        assert wc.current_workspace().name == "银行"
        # 显式 resolve 仍供写入后读取最新记录，不复用作用域快照。
        assert wc.resolve("bank").name == "银行新名称"
    finally:
        wc.reset(token)
    token = wc.set_current("bank")
    try:
        assert wc.current_workspace().name == "银行新名称"
    finally:
        wc.reset(token)


def test_failed_and_cleared_nested_scopes_preserve_outer_context(monkeypatch, tmp_path):
    _write_config(monkeypatch, tmp_path, _TWO_WS)
    token = wc.set_current("bank")
    try:
        original = wc.current_workspace()
        with pytest.raises(wc.WorkspaceNotFound, match="unknown workspace_id"):
            wc.set_current("missing")
        assert wc.current_workspace() is original
        monkeypatch.setenv("JIUWENSWARM_ORCH_DB", "sqlite:///override.db")
        inner = wc.set_current(None)
        try:
            assert wc.current_workspace().metadata_db_ref == "sqlite:///override.db"
        finally:
            wc.reset(inner)
        assert wc.current_workspace() is original
    finally:
        wc.reset(token)


@pytest.mark.asyncio
async def test_scoped_workspace_isolated_between_async_tasks(monkeypatch, tmp_path):
    import asyncio

    _write_config(monkeypatch, tmp_path, _TWO_WS)

    async def selected(workspace_id):
        token = wc.set_current(workspace_id)
        try:
            await asyncio.sleep(0)
            return wc.current_workspace().workspace_id, wc.metadata_db_ref(workspace_id)
        finally:
            wc.reset(token)

    assert await asyncio.gather(selected("bank"), selected("ecommerce")) == [
        ("bank", "sqlite:///meta_bank.db"),
        ("ecommerce", "sqlite:///meta_ecommerce.db"),
    ]
    assert wc.selected_workspace_id() is None


def test_explicit_context_precedes_legacy_database_override(monkeypatch, tmp_path):
    _write_config(monkeypatch, tmp_path, _TWO_WS)
    monkeypatch.setenv("JIUWENSWARM_ORCH_DB", "sqlite:///legacy.db")
    token = wc.set_current("bank")
    try:
        assert wc.current_workspace().workspace_id == "bank"
    finally:
        wc.reset(token)


def test_illegal_workspace_id_rejected(monkeypatch, tmp_path):
    _write_config(monkeypatch, tmp_path, _TWO_WS)
    with pytest.raises(wc.WorkspaceContextError):
        wc.resolve("no_such_workspace")
    # 'default' 是保留 id（legacy 顶层两键），不允许出现在 workspaces 段
    _write_config(monkeypatch, tmp_path, """
        default_db: sqlite:///biz.db
        metadata_db: sqlite:///meta.db
        workspaces:
          default:
            default_db: sqlite:///x.db
            metadata_db: sqlite:///mx.db
    """)
    with pytest.raises(wc.WorkspaceContextError):
        wc.list_workspaces()


def test_normalized_ref_comparison_ignores_port_case(monkeypatch, tmp_path):
    """同库不同写法（端口缺省）经 normalize 后视为相同（二轮 R6）。

    库名保持原样（Doris schema 名大小写敏感，不做 fold）。
    """
    _write_config(monkeypatch, tmp_path, """
        workspaces:
          bank:
            default_db: doris://bank:9030/bank_dw
            metadata_db: doris://bank:9030/meta_bank
    """)
    # 9030 是 doris 缺省端口，省略后 normalize 结果一致
    assert wc.validate_ref_in_workspace("bank", "business", "doris://bank/bank_dw")
    # 不同库名仍然拒绝
    with pytest.raises(wc.WorkspaceRefNotAllowed):
        wc.validate_ref_in_workspace("bank", "business", "doris://bank/other_dw")


def test_ref_validation_without_workspace_matches_any_ws(monkeypatch, tmp_path):
    """workspace_id 未指定（如 BI 卡片渲染只有 datasource_ref）时：
    ref 命中任一工作空间同 role 库即放行，否则大声失败（决策八-2 增强）。"""
    _write_config(monkeypatch, tmp_path, _TWO_WS)
    # 命中 ecommerce 的业务库 → 放行并返回该工作空间的规范 ref
    assert wc.validate_ref_in_workspace(
        None, "business", "sqlite:///ecommerce.db") == "sqlite:///ecommerce.db"
    # 命中 bank 的元数据库 → 放行
    assert wc.validate_ref_in_workspace(
        None, "metadata", "sqlite:///meta_bank.db") == "sqlite:///meta_bank.db"
    # 不属于任何工作空间 → 拒绝
    with pytest.raises(wc.WorkspaceRefNotAllowed):
        wc.validate_ref_in_workspace(None, "business", "sqlite:///rogue.db")


def test_ref_validation_with_workspace_unchanged(monkeypatch, tmp_path):
    """显式 workspace_id 的原语义不变：只认该工作空间的库。"""
    _write_config(monkeypatch, tmp_path, _TWO_WS)
    assert wc.validate_ref_in_workspace(
        "ecommerce", "business", "sqlite:///ecommerce.db") == "sqlite:///ecommerce.db"
    # ref 属于其他工作空间 → 拒绝
    with pytest.raises(wc.WorkspaceRefNotAllowed):
        wc.validate_ref_in_workspace("ecommerce", "business", "sqlite:///bank.db")


# --------------------------------------------------------------------------
# 工作空间与数据源解耦：未绑定业务库的工作空间（business_db_ref 可空）
# --------------------------------------------------------------------------

def _patch_store(monkeypatch, tmp_path, rows):
    """把 workspace_store 的注册库指到 tmp_path，写入 rows。

    手工建旧 5 列表（无 description）：list_workspaces 触发 _connect 幂等
    ALTER 迁移，顺带覆盖存量库加列路径。
    """
    import sqlite3

    from dataswarm.knowledge.engine.common import workspace_store

    registry = tmp_path / "workspaces.db"
    connection = sqlite3.connect(registry)
    connection.execute(
        "CREATE TABLE dw_workspaces ("
        "workspace_id TEXT PRIMARY KEY, name TEXT NOT NULL, "
        "business_db_ref TEXT NOT NULL, metadata_db_ref TEXT NOT NULL, "
        "created_at TEXT NOT NULL)"
    )
    for row in rows:
        connection.execute(
            "INSERT INTO dw_workspaces "
            "(workspace_id, name, business_db_ref, metadata_db_ref, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            row,
        )
    connection.commit()
    connection.close()
    monkeypatch.setattr(workspace_store, "_registry_path", lambda: registry)
    return workspace_store


def test_unbound_workspace_resolves_but_business_ref_fails(monkeypatch, tmp_path):
    """未绑定业务库：resolve 正常、business_db_ref() 大声失败（WORKSPACE_BUSINESS_NOT_BOUND）。"""
    _write_config(monkeypatch, tmp_path, """
        default_db: sqlite:///legacy_biz.db
        metadata_db: sqlite:///legacy_meta.db
    """)
    _patch_store(monkeypatch, tmp_path, [
        ("ws_empty", "空绑定空间", "", "sqlite:///meta_empty.db", "2026-09-15T00:00:00"),
    ])
    context = wc.resolve("ws_empty")
    assert context.workspace_id == "ws_empty"
    assert context.business_db_ref == ""
    with pytest.raises(wc.WorkspaceBusinessNotBound) as exc_info:
        wc.business_db_ref("ws_empty")
    assert exc_info.value.code == "WORKSPACE_BUSINESS_NOT_BOUND"
    # 元库不受影响
    assert wc.metadata_db_ref("ws_empty") == "sqlite:///meta_empty.db"


def test_unbound_workspace_validate_paths_fail_loudly(monkeypatch, tmp_path):
    """未绑定空间的 ref/库名校验：显式抛 WorkspaceBusinessNotBound（不再被 except 吞掉）。"""
    _write_config(monkeypatch, tmp_path, """
        default_db: sqlite:///legacy_biz.db
        metadata_db: sqlite:///legacy_meta.db
    """)
    _patch_store(monkeypatch, tmp_path, [
        ("ws_empty", "空绑定空间", "", "sqlite:///meta_empty.db", "2026-09-15T00:00:00"),
    ])
    with pytest.raises(wc.WorkspaceBusinessNotBound):
        wc.validate_ref_in_workspace("ws_empty", "business", "sqlite:///any.db")
    with pytest.raises(wc.WorkspaceBusinessNotBound):
        wc.validate_business_database_name("ws_empty", "any_db")


def test_unbound_workspace_audit_summary_safe(monkeypatch, tmp_path):
    """未绑定空间的审计摘要：business_ref 为空串不崩。"""
    _write_config(monkeypatch, tmp_path, """
        default_db: sqlite:///legacy_biz.db
        metadata_db: sqlite:///legacy_meta.db
    """)
    _patch_store(monkeypatch, tmp_path, [
        ("ws_empty", "空绑定空间", "", "sqlite:///meta_empty.db", "2026-09-15T00:00:00"),
    ])
    summary = wc.audit_summary("ws_empty")
    assert summary["business_ref"] == ""
    assert summary["metadata_ref"].startswith("sqlite:meta_empty")


def test_bound_ui_workspace_business_ref_returns_ref(monkeypatch, tmp_path):
    """已绑定的 UI 工作空间：business_db_ref() 正常返回。"""
    _write_config(monkeypatch, tmp_path, """
        default_db: sqlite:///legacy_biz.db
        metadata_db: sqlite:///legacy_meta.db
    """)
    _patch_store(monkeypatch, tmp_path, [
        ("ws_bound", "已绑定", "sqlite:///bound_biz.db", "sqlite:///meta_bound.db", "2026-09-15T00:00:00"),
    ])
    assert wc.business_db_ref("ws_bound") == "sqlite:///bound_biz.db"


@pytest.mark.parametrize("ref,expected", [
    ("mysql://DBHOST/metadata", "mysql://dbhost:3306/metadata"),
    ("postgresql://DBHOST/metadata", "postgresql://dbhost:5432/metadata"),
    ("redis://DBHOST/0", "redis://dbhost:6379/0"),
])
def test_identity_normalization_never_resolves_workspace_credentials(monkeypatch, ref, expected):
    from dataswarm.knowledge.engine.access import db_connector

    def reject_recursive_scope():
        pytest.fail("identity normalization must not re-enter workspace credential resolution")

    monkeypatch.setattr(db_connector, "_credential_scope", reject_recursive_scope)
    assert wc.normalize_db_ref(ref) == expected


def test_identity_parse_scope_does_not_disable_subsequent_connection_credentials(monkeypatch):
    from dataswarm.knowledge.engine.access import db_connector
    from dataswarm.knowledge.engine.datasource import store

    db_connector.invalidate_source_credentials_cache()
    calls = []
    monkeypatch.setattr(db_connector, "_credential_scope", lambda: "identity-test")
    monkeypatch.setattr(store, "find_credentials", lambda *args, **kwargs:
                        calls.append(kwargs["workspace_id"]) or {"user": "source-owner"})
    try:
        assert wc.normalize_db_ref("mysql://scope-host/metadata") == "mysql://scope-host:3306/metadata"
        assert calls == []
        assert db_connector.parse_db_ref("mysql://scope-host/metadata")["user"] == "source-owner"
        assert calls == ["identity-test"]
    finally:
        db_connector.invalidate_source_credentials_cache()
