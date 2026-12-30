# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""datasource/service 拦截单测：同物理 ref 注册/编辑拦截（SOURCE_ALREADY_BOUND）。

复现线上问题：两个 source_id 指向同一物理库时列表 bound 全 true、按钮全禁用。
治本 = 注册/编辑入口拒绝与当前空间绑定 ref 物理等价的源。

另覆盖：保存前连通性探测（库型源失败阻断，文件型跳过）、
多源注册 + 单绑定（一空间可注册多个源；business_db_ref 单值，换绑需
WORKSPACE_ALREADY_BOUND 确认 / rebind，bind 后写生效）。
"""
from __future__ import annotations

from pathlib import Path

import pytest

from dataswarm.knowledge.engine.datasource import service as ds_service
from dataswarm.knowledge.engine.common import workspace_store


@pytest.mark.parametrize("source_type,endpoint,permitted", [
    ("s3", "http://127.0.0.1:9000", True),
    ("s3", "localhost:9000", True),
    ("s3", "http://[::1]:9000", True),
    ("oss", "http://127.0.0.1:9000", False),
    ("oss", "http://[::1]:9000", False),
    ("s3", "http://169.254.169.254", False),
    ("s3", "http://[::ffff:169.254.169.254]", False),
    ("s3", "http://192.168.1.1:9000", False),
])
def test_minio_endpoint_policy_runs_before_connection(monkeypatch, source_type, endpoint, permitted):
    adapter = ds_service._registry.get_source_type(source_type)
    probes = []

    def probe(self, config):
        probes.append(config["endpoint"])
        return {"ok": True}

    monkeypatch.setattr(type(adapter), "test_connection", probe)
    result = ds_service.test_connection({"type": source_type, "location": "s3://bucket/orders.csv",
                                         "format": "csv", "endpoint": endpoint})
    assert result["ok"] is permitted
    assert probes == ([endpoint] if permitted else [])


def test_validate_connector_error_surfaces_as_ok_false():
    """复现线上问题：redis datasets 声明不支持的 kind（set:）时，校验错误须
    以 ok:false 携带真实原因返回，而不是 ConnectorError 穿透 controller
    变成 500 internal_error（真实原因 kind ∈ hash/stream/zset 对用户不可见）。
    validate 可能委托连接器层解析（Redis datasets / DDL 声明），其抛
    ConnectorError 而非 ValueError，service 层必须一并接住。
    """
    result = ds_service.test_connection({
        "type": "redis", "host": "127.0.0.1", "port": 6379,
        "datasets": "hash:order:*,set:order_ids",
    })
    assert result["ok"] is False
    assert "hash/stream/zset" in result["error"]


@pytest.fixture()
def workspace_env(monkeypatch, tmp_path):
    """真实 workspace_store（tmp 注册表）+ 单工作空间。

    业务库绑定为 duckdb 文件源 ref（与线上 D:/bank 场景一致），ref 由 csv
    adapter 的 build_ref 生成（table_name 取路径尾段），保证与被拦截的
    新建源构建出的 ref 归一化后等价。
    """
    registry = tmp_path / "workspaces.db"
    monkeypatch.setattr(workspace_store, "_registry_path", lambda: registry)
    monkeypatch.setattr(workspace_store, "_config_dir", lambda: tmp_path)
    monkeypatch.setenv("JIUWENSWARM_DATA_ROOTS", str(tmp_path))
    monkeypatch.setattr(ds_service, "_trigger_schema_derivation", lambda *args: {"status": "queued"})
    biz_dir = tmp_path / "biz"
    record = workspace_store.create_workspace("多源测试空间")
    from dataswarm.knowledge.engine.common import workspace_context

    token = workspace_context.set_current(record["workspace_id"])
    try:
        yield record["workspace_id"], str(biz_dir)
    finally:
        workspace_context.reset(token)


def _make_store(monkeypatch, sources: list[dict]):
    """替身 dw_datasources store：记录 insert/update 调用。"""
    calls: list[dict] = []

    class FakeStore:
        def list_sources(self, workspace_id=None):
            return list(sources)

        def find_source(self, source_id, workspace_id=None):
            for source in sources:
                if source["source_id"] == source_id:
                    return source
            return None

        def insert_source(self, source_id, source_type, name, config, db_ref, workspace_id=None,
                          description=""):
            calls.append({"op": "insert", "source_id": source_id, "description": description,
                          "config": dict(config)})
            return {"source_id": source_id, "db_ref": db_ref}

        def update_source_row(self, source_id, source_type, name, config, db_ref, workspace_id=None,
                              description=""):
            calls.append({"op": "update", "source_id": source_id, "description": description,
                          "config": dict(config)})
            return {"source_id": source_id, "db_ref": db_ref}

    monkeypatch.setattr(ds_service, "_store", FakeStore())
    return calls


CSV_PARAMS = {
    "source_id": "dup_csv",
    "type": "csv",
    "table_name": "t",
}

DORIS_PARAMS = {
    "source_id": "doris_src",
    "type": "doris",
    "host": "127.0.0.1",
    "port": 9030,
    "user": "root",
    "password": "pw",
    "database": "demo_db",
}

MYSQL_PARAMS = {
    "source_id": "mysql_src",
    "type": "mysql",
    "host": "127.0.0.1",
    "port": 3306,
    "user": "readonly",
    "password": "pw",
    "database": "orders",
}


def _patch_probe(monkeypatch, result: dict) -> None:
    """把库型源的探测替换为固定结果（绕开真实网络）。"""
    monkeypatch.setattr(
        ds_service, "_probe_blocked",
        lambda adapter, config: None if result.get("ok") else dict(result),
    )


# ==========================================================================
# 保存前探测：库型源失败阻断，文件型跳过
# ==========================================================================
def test_create_source_blocked_when_db_not_found(monkeypatch, workspace_env):
    """库型源探测报 Unknown database(1049) → DB_NOT_FOUND，不落库。"""
    _make_store(monkeypatch, [])
    doris = ds_service._registry.get_source_type("doris")
    monkeypatch.setattr(
        type(doris), "test_connection",
        lambda self, config: {"ok": False, "error": "(1049, \"Unknown database 'demo_db'\")"},
    )
    result = ds_service.create_source({**DORIS_PARAMS, "path": "D:/biz"})
    assert result["ok"] is False
    assert result["error_code"] == "DB_NOT_FOUND"


def test_create_source_blocked_when_probe_fails(monkeypatch, workspace_env):
    """库型源探测失败（非库不存在）→ TEST_FAILED，不落库。"""
    calls = _make_store(monkeypatch, [])
    doris = ds_service._registry.get_source_type("doris")
    monkeypatch.setattr(
        type(doris), "test_connection",
        lambda self, config: {"ok": False, "error": "connection refused"},
    )
    result = ds_service.create_source({**DORIS_PARAMS, "path": "D:/biz"})
    assert result["ok"] is False
    assert result["error_code"] == "TEST_FAILED"
    assert calls == []


def test_create_source_file_type_skips_probe(monkeypatch, workspace_env):
    """csv 文件型源不探测：test_connection 失败也放行保存（行为不变）。"""
    calls = _make_store(monkeypatch, [])
    csv_adapter = ds_service._registry.get_source_type("csv")
    monkeypatch.setattr(
        type(csv_adapter), "test_connection",
        lambda self, config: {"ok": False, "error": "file not found"},
    )
    _, biz_dir = workspace_env
    result = ds_service.create_source({**CSV_PARAMS, "path": str(Path(biz_dir).parent / "not_exists")})
    assert result["ok"] is True
    assert [c["op"] for c in calls] == ["insert"]


def test_update_source_blocked_when_probe_fails(monkeypatch, workspace_env):
    """编辑库型源探测失败 → 阻断，无 update 调用。"""
    # 真实的数据源行总带 workspace_id：参数里没传时，凭据解析与改址按它所属的空间定位
    existing = {
        "source_id": "edit_doris",
        "workspace_id": workspace_env[0],
        "source_type": "doris",
        "config": {k: v for k, v in DORIS_PARAMS.items() if k not in ("source_id", "type")},
        "db_ref": "doris://127.0.0.1:9030/demo_db",
    }
    calls = _make_store(monkeypatch, [existing])
    doris = ds_service._registry.get_source_type("doris")
    monkeypatch.setattr(
        type(doris), "test_connection",
        lambda self, config: {"ok": False, "error": "(1049, \"Unknown database 'demo_db'\")"},
    )
    result = ds_service.update_source({**DORIS_PARAMS, "source_id": "edit_doris"})
    assert result["ok"] is False
    assert result["error_code"] == "DB_NOT_FOUND"
    assert calls == []


def test_update_source_probe_uses_merged_config(monkeypatch, workspace_env):
    """编辑时密码留空：探测拿到的 config 须含沿用旧密码（服务端合并后再探测）。"""
    existing = {
        "source_id": "edit_doris",
        "workspace_id": workspace_env[0],
        "source_type": "doris",
        "config": {"host": "127.0.0.1", "port": 9030, "user": "root",
                   "password": "old_pw", "database": "demo_db"},
        "db_ref": "doris://127.0.0.1:9030/demo_db",
    }
    _make_store(monkeypatch, [existing])
    seen: list[dict] = []
    doris = ds_service._registry.get_source_type("doris")
    monkeypatch.setattr(
        type(doris), "test_connection",
        lambda self, config: seen.append(dict(config)) or {"ok": True},
    )
    params = {k: v for k, v in DORIS_PARAMS.items() if k != "password"}
    params["source_id"] = "edit_doris"
    result = ds_service.update_source(params)
    assert result["ok"] is True
    assert seen[0]["password"] == "old_pw"


# ==========================================================================
def test_create_source_has_no_default_business_ref(monkeypatch, workspace_env):
    """A source is owned immediately, without installing a default business ref."""
    workspace_id, biz_dir = workspace_env
    calls = _make_store(monkeypatch, [])
    result = ds_service.create_source(
        {**CSV_PARAMS, "path": str(biz_dir), "workspace_id": workspace_id}
    )
    assert result["ok"] is True
    assert result["workspace_id"] == workspace_id
    assert workspace_store.list_workspaces()[0]["business_db_ref"] == ""
    assert [c["op"] for c in calls] == ["insert"]


def test_create_source_different_ref_allowed(monkeypatch, workspace_env):
    """指向其他物理库的注册放行（空间已绑其他源时走 rebind 换绑）。"""
    workspace_id, _ = workspace_env
    calls = _make_store(monkeypatch, [])
    result = ds_service.create_source(
        {
            **CSV_PARAMS,
            "source_id": "other_csv",
            "path": str(Path(workspace_env[1]).parent / "other"),
            "workspace_id": workspace_id,
            "rebind": True,
        }
    )
    assert result["ok"] is True
    assert [c["op"] for c in calls] == ["insert"]


def test_create_source_without_workspace_not_blocked(monkeypatch, workspace_env):
    """未传 workspace_id（无绑定上下文）不拦截。"""
    _make_store(monkeypatch, [])
    result = ds_service.create_source({**CSV_PARAMS, "path": str(Path(workspace_env[1]).parent / "free")})
    assert result["ok"] is True


def _existing_source() -> dict:
    return {
        "source_id": "kept_csv",
        "source_type": "csv",
        "config": {"path": "D:/kept", "table_name": "t"},
        "db_ref": "duckdb://D:/kept?source_type=csv&table_name=t",
    }


def test_create_source_adds_second_without_rebinding(monkeypatch, workspace_env):
    """多源注册：空间已有源时再建第二个（「不换绑仅添加」形态，body 不带
    workspace_id）→ 落库成功，不触发绑定语义，不动现有绑定。"""
    calls = _make_store(monkeypatch, [_existing_source()])
    bound_ref = workspace_store.list_workspaces()[0]["business_db_ref"]
    result = ds_service.create_source(
        {**CSV_PARAMS, "path": str(Path(workspace_env[1]).parent / "second")}
    )
    assert result["ok"] is True
    assert result.get("bound") is None
    assert [c["op"] for c in calls] == ["insert"]
    assert workspace_store.list_workspaces()[0]["business_db_ref"] == bound_ref


def test_create_source_second_in_workspace_needs_no_rebind(monkeypatch, workspace_env):
    """Multiple owned sources need no single-source binding operation."""
    workspace_id, _ = workspace_env
    calls = _make_store(monkeypatch, [_existing_source()])
    params = {**CSV_PARAMS, "path": str(Path(workspace_env[1]).parent / "second"),
              "workspace_id": workspace_id}
    result = ds_service.create_source(params)
    assert result["ok"] is True
    assert result["workspace_id"] == workspace_id
    assert [c["op"] for c in calls] == ["insert"]


def test_bind_rejects_retired_single_source_binding(monkeypatch, workspace_env):
    """A source cannot be rebound across workspaces."""
    workspace_id, _ = workspace_env
    local = _existing_source()
    other = {
        "source_id": "other_mysql",
        "source_type": "mysql",
        "db_ref": "mysql://127.0.0.1:3306/orders",
        "enabled": True,
    }

    class CrossSpaceStore:
        """find_source 全量可查（模拟跨空间源），list_sources 返回本空间注册行。"""

        def list_sources(self, workspace_id=None):
            return [local]

        def find_source(self, source_id, workspace_id=None):
            for source in (local, other):
                if source["source_id"] == source_id:
                    return source
            return None

    monkeypatch.setattr(ds_service, "_store", CrossSpaceStore())
    monkeypatch.setattr(ds_service, "_trigger_binding_collection",
                        lambda *args: {"status": "skipped"})
    result = ds_service.bind_source_to_workspace(
        {"source_id": "other_mysql", "workspace_id": workspace_id}
    )
    assert result["ok"] is False
    assert result["error_code"] == "SOURCE_BINDING_REMOVED"
    assert workspace_store.list_workspaces()[0]["business_db_ref"] == ""


def test_update_source_to_bound_ref_rejected(monkeypatch, workspace_env):
    """编辑源改到已绑定物理库 → 拒绝（防 bound=true 多条目复活）。"""
    workspace_id, biz_dir = workspace_env
    existing = {
        "source_id": "edit_csv",
        "source_type": "csv",
        "config": {"path": "D:/elsewhere", "table_name": "t"},
        "db_ref": "duckdb://D:/elsewhere?source_type=csv&table_name=t",
    }
    calls = _make_store(monkeypatch, [existing])
    result = ds_service.update_source(
        {
            "source_id": "edit_csv",
            "type": "csv",
            "path": str(biz_dir),
            "table_name": "t",
            "workspace_id": workspace_id,
        }
    )
    assert result["ok"] is False
    assert "unavailable" in result["error"]
    assert calls == []


def test_update_bound_source_itself_allowed(monkeypatch, workspace_env):
    """编辑绑定源自身配置（ref 不变）放行，不能误拦。"""
    workspace_id, biz_dir = workspace_env
    existing = {
        "source_id": "bound_csv",
        "source_type": "csv",
        "config": {"path": biz_dir},
        "db_ref": ds_service._registry.get_source_type("csv").build_ref({"path": biz_dir}),
    }
    calls = _make_store(monkeypatch, [existing])
    result = ds_service.update_source(
        {
            "source_id": "bound_csv",
            "type": "csv",
            "path": biz_dir,
            "workspace_id": workspace_id,
        }
    )
    assert result["ok"] is True
    assert [c["op"] for c in calls] == ["update"]


def test_create_source_with_description(monkeypatch, workspace_env):
    """创建带备注：description 落独立列，不混进 config JSON。"""
    calls = _make_store(monkeypatch, [])
    result = ds_service.create_source(
        {**CSV_PARAMS, "path": str(Path(workspace_env[1]).parent / "desc"), "description": "生产订单库"}
    )
    assert result["ok"] is True
    assert calls[0]["description"] == "生产订单库"
    assert "description" not in calls[0]["config"]


def test_update_source_description_kept_when_absent(monkeypatch, workspace_env):
    """编辑未传 description：沿用旧值；显式传则覆盖。"""
    existing = {
        "source_id": "desc_csv",
        "workspace_id": workspace_env[0],
        "source_type": "csv",
        "description": "旧备注",
        "config": {"path": str(Path(workspace_env[1]).parent / "old"), "table_name": "t"},
        "db_ref": ds_service._registry.get_source_type("csv").build_ref(
            {"path": str(Path(workspace_env[1]).parent / "old"), "table_name": "t"}),
    }
    calls = _make_store(monkeypatch, [existing])
    old_path = str(Path(workspace_env[1]).parent / "old")
    ok = ds_service.update_source({"source_id": "desc_csv", "type": "csv", "path": old_path})
    assert ok["ok"] is True
    assert calls[0]["description"] == "旧备注"

    ok = ds_service.update_source(
        {"source_id": "desc_csv", "type": "csv", "path": old_path, "description": "新备注"}
    )
    assert ok["ok"] is True
    assert calls[1]["description"] == "新备注"


def test_update_source_path_uses_impact_propagation(monkeypatch, workspace_env):
    """Physical readdressing uses the atomic impact operation."""
    workspace_id, biz_dir = workspace_env
    adapter = ds_service._registry.get_source_type("csv")
    old_ref = adapter.build_ref({"path": biz_dir})
    new_dir = Path(biz_dir).parent / "biz_moved"
    existing = {
        "source_id": "moved_csv",
        "source_type": "csv",
        "config": {"path": biz_dir},
        "db_ref": old_ref,
    }
    _make_store(monkeypatch, [existing])
    from dataswarm.knowledge.engine.semantic import source_changes

    calls = []
    monkeypatch.setattr(source_changes, "readdress_source",
                        lambda *args: calls.append(args) or {"ok": True, "binding_generation": 2})
    result = ds_service.update_source(
        {"source_id": "moved_csv", "type": "csv", "path": str(new_dir), "workspace_id": workspace_id}
    )
    assert result["ok"] is True
    assert result["binding_generation"] == 2
    assert calls[0][0:2] == ("moved_csv", workspace_id)
    assert workspace_store.list_workspaces()[0]["business_db_ref"] == ""


def test_update_source_path_commits_readdress_without_rewriting_binding_history(monkeypatch, workspace_env):
    """Readdress advances the source while metric binding history keeps its old ref."""
    from dataswarm.knowledge.engine.metrics import store as metric_store
    from dataswarm.knowledge.engine.metrics.model import Binding
    from dataswarm.knowledge.engine.datasource import store as source_store
    from dataswarm.knowledge.engine.common.schema.ensure import ensure_system_schema
    from dataswarm.knowledge.engine.common import workspace_context

    workspace_id, biz_dir = workspace_env
    adapter = ds_service._registry.get_source_type("csv")
    old_ref = adapter.build_ref({"path": biz_dir})
    new_dir = Path(biz_dir).parent / "biz_moved2"
    other_ref = adapter.build_ref({"path": str(Path(biz_dir).parent / "other_src")})

    # 工作空间元数据库建表 + 预置两条绑定（一条待级联、一条属其他源）
    meta_ref = workspace_context.resolve(workspace_id).metadata_db_ref
    ensure_system_schema(meta_ref)
    source_store.insert_source("moved_csv", "csv", "moved_csv", {"path": biz_dir}, old_ref,
                               workspace_id=workspace_id)
    token = workspace_context.set_current(workspace_id)
    try:
        metric_store.create_binding(Binding(
            binding_id="bnd_cascade_hit", revision_id="rev_hit", workspace_id=workspace_id,
            datasource_alias="moved_csv", datasource_ref=old_ref,
            source_table="t", verify_status="verified"))
        metric_store.create_binding(Binding(
            binding_id="bnd_cascade_other", revision_id="rev_other", workspace_id=workspace_id,
            datasource_alias="other_csv", datasource_ref=other_ref,
            source_table="t", verify_status="verified"))
    finally:
        workspace_context.reset(token)

    existing = {
        "source_id": "moved_csv",
        "source_type": "csv",
        "config": {"path": biz_dir},
        "db_ref": old_ref,
    }
    _make_store(monkeypatch, [existing])
    result = ds_service.update_source(
        {"source_id": "moved_csv", "type": "csv", "path": str(new_dir), "workspace_id": workspace_id}
    )
    assert result["ok"] is True
    assert result["binding_generation"] == 2

    token = workspace_context.set_current(workspace_id)
    try:
        refs = {b.binding_id: b.datasource_ref for b in (
            metric_store.list_bindings("rev_hit") + metric_store.list_bindings("rev_other"))}
    finally:
        workspace_context.reset(token)
    assert refs["bnd_cascade_hit"] == old_ref
    assert refs["bnd_cascade_other"] == other_ref


def test_update_unbound_source_does_not_touch_workspaces(monkeypatch, workspace_env):
    """编辑未被绑定的源（或 ref 未变）→ 不级联改任何工作空间。"""
    from dataswarm.knowledge.engine.datasource import store as source_store

    workspace_id, biz_dir = workspace_env
    adapter = ds_service._registry.get_source_type("csv")
    bound_ref = workspace_store.list_workspaces()[0]["business_db_ref"]
    assert bound_ref == ""
    existing = {
        "source_id": "free_csv",
        "source_type": "csv",
        "config": {"path": str(Path(biz_dir).parent / "free")},
        "db_ref": adapter.build_ref({"path": str(Path(biz_dir).parent / "free")}),
    }
    source_store.insert_source("free_csv", "csv", "free_csv", existing["config"], existing["db_ref"],
                               workspace_id=workspace_id)
    _make_store(monkeypatch, [existing])
    result = ds_service.update_source(
        {"source_id": "free_csv", "type": "csv", "path": str(Path(biz_dir).parent / "free2"),
         "workspace_id": workspace_id}
    )
    assert result["ok"] is True
    assert result["binding_generation"] == 2
    assert "rebound_workspaces" not in result
    assert workspace_store.list_workspaces()[0]["business_db_ref"] == bound_ref


def test_retired_bind_does_not_trigger_collection(monkeypatch, workspace_env):
    """Retired binding cannot start semantic collection."""
    workspace_id, _ = workspace_env
    source = {
        "source_id": "mysql_src",
        "source_type": "mysql",
        "db_ref": "mysql://127.0.0.1:3306/orders",
        "enabled": True,
    }
    _make_store(monkeypatch, [source])
    from dataswarm.knowledge.engine.semantic import service as semantic_service

    seen = []
    monkeypatch.setattr(
        semantic_service,
        "start_run_for_binding",
        lambda source_id, target_workspace: seen.append((source_id, target_workspace))
        or {"run_id": "semantic-run-bind", "status": "queued"},
    )
    result = ds_service.bind_source_to_workspace(
        {"source_id": "mysql_src", "workspace_id": workspace_id}
    )
    assert result["ok"] is False
    assert result["error_code"] == "SOURCE_BINDING_REMOVED"
    assert seen == []


def test_retired_bind_does_not_change_workspace(monkeypatch, workspace_env):
    """Retired binding never changes workspace registration."""
    workspace_id, _ = workspace_env
    source = {
        "source_id": "mysql_src",
        "source_type": "mysql",
        "db_ref": "mysql://127.0.0.1:3306/orders",
        "enabled": True,
    }
    _make_store(monkeypatch, [source])
    from dataswarm.knowledge.engine.semantic import service as semantic_service

    monkeypatch.setattr(
        semantic_service,
        "start_run_for_binding",
        lambda *_args: (_ for _ in ()).throw(RuntimeError("queue unavailable")),
    )
    result = ds_service.bind_source_to_workspace(
        {"source_id": "mysql_src", "workspace_id": workspace_id}
    )
    assert result["ok"] is False
    assert workspace_store.list_workspaces()[0]["business_db_ref"] == ""


def test_create_and_bind_mysql_triggers_collection(monkeypatch, workspace_env):
    """创建数据源并自动绑定时走同一个异步采集触发器。"""
    workspace_id, _ = workspace_env
    _make_store(monkeypatch, [])
    _patch_probe(monkeypatch, {"ok": True})
    seen = []
    monkeypatch.setattr(
        ds_service,
        "_trigger_binding_collection",
        lambda source_id, target_workspace: seen.append((source_id, target_workspace))
        or {"status": "queued", "run_id": "semantic-run-create"},
    )
    result = ds_service.create_source(
        {**MYSQL_PARAMS, "workspace_id": workspace_id, "rebind": True}
    )
    assert result["ok"] is True
    assert seen == [("mysql_src", workspace_id)]
    assert result["semantic_collection"]["run_id"] == "semantic-run-create"


def test_cross_workspace_binding_is_rejected(monkeypatch, workspace_env):
    """A source registered elsewhere cannot be bound into this workspace."""
    workspace_id, _ = workspace_env
    source = {
        "source_id": "mysql_src",
        "source_type": "mysql",
        "db_ref": "mysql://127.0.0.1:3306/orders",
        "enabled": True,
    }
    _make_store(monkeypatch, [source])
    from dataswarm.knowledge.engine.semantic import service as semantic_service

    seen = []
    monkeypatch.setattr(
        semantic_service,
        "start_run_for_binding",
        lambda source_id, target_workspace: seen.append((source_id, target_workspace))
        or {"run_id": "semantic-run-cross-workspace", "status": "queued"},
    )
    result = ds_service.bind_source_to_workspace(
        {"source_id": "mysql_src", "workspace_id": workspace_id}
    )
    assert result["ok"] is False
    assert result["error_code"] == "SOURCE_BINDING_REMOVED"
    assert seen == []


# ==========================================================================
# auto_publish 开关（config JSON 行为字段，缺省开）
# ==========================================================================


def test_create_source_auto_publish_flag(monkeypatch, workspace_env):
    """行为开关（auto_enrich/auto_publish）落 config JSON：缺省 true；布尔与字符串形态都归一。"""
    calls = _make_store(monkeypatch, [])
    base = str(Path(workspace_env[1]).parent)
    result = ds_service.create_source({**CSV_PARAMS, "path": f"{base}/ap1"})
    assert result["ok"] is True
    assert calls[0]["config"]["auto_publish"] is True
    assert calls[0]["config"]["auto_enrich"] is True

    ds_service.create_source(
        {**CSV_PARAMS, "source_id": "ap2", "path": f"{base}/ap2", "auto_publish": False, "auto_enrich": False}
    )
    assert calls[1]["config"]["auto_publish"] is False
    assert calls[1]["config"]["auto_enrich"] is False

    # API 会被 LLM 驱动：字符串 "false" 不能被 bool() 归一成 True
    ds_service.create_source({**CSV_PARAMS, "source_id": "ap3", "path": f"{base}/ap3", "auto_publish": "false"})
    assert calls[2]["config"]["auto_publish"] is False


def test_update_source_auto_publish_kept_when_absent(monkeypatch, workspace_env):
    """编辑未传 auto_publish 沿用旧值；显式传则覆盖。"""
    old_path = str(Path(workspace_env[1]).parent / "old_ap")
    existing = {
        "source_id": "ap_csv",
        "workspace_id": workspace_env[0],
        "source_type": "csv",
        "description": "",
        "config": {"path": old_path, "table_name": "t", "auto_publish": False},
        "db_ref": ds_service._registry.get_source_type("csv").build_ref({"path": old_path, "table_name": "t"}),
    }
    calls = _make_store(monkeypatch, [existing])
    ok = ds_service.update_source({"source_id": "ap_csv", "type": "csv", "path": old_path})
    assert ok["ok"] is True
    assert calls[0]["config"]["auto_publish"] is False
    assert calls[0]["config"]["auto_enrich"] is True  # 存量 config 缺键默认开

    ok = ds_service.update_source(
        {"source_id": "ap_csv", "type": "csv", "path": old_path, "auto_publish": True, "auto_enrich": "false"}
    )
    assert ok["ok"] is True
    assert calls[1]["config"]["auto_publish"] is True
    assert calls[1]["config"]["auto_enrich"] is False


def test_update_source_auto_publish_defaults_true_for_legacy_config(monkeypatch, workspace_env):
    """存量源 config 无 auto_publish 键、编辑未传 → 默认开（需求缺省语义）。"""
    old_path = str(Path(workspace_env[1]).parent / "legacy_ap")
    existing = {
        "source_id": "legacy_csv",
        "workspace_id": workspace_env[0],
        "source_type": "csv",
        "description": "",
        "config": {"path": old_path, "table_name": "t"},
        "db_ref": ds_service._registry.get_source_type("csv").build_ref({"path": old_path, "table_name": "t"}),
    }
    calls = _make_store(monkeypatch, [existing])
    ok = ds_service.update_source({"source_id": "legacy_csv", "type": "csv", "path": old_path})
    assert ok["ok"] is True
    assert calls[0]["config"]["auto_publish"] is True
