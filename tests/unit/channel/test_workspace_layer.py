# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""workspace 模块分层单测：删除 API 的守卫、级联解绑与文件容错。"""
from __future__ import annotations

from pathlib import Path

import pytest

from dataswarm.knowledge.engine.common import workspace_context
from dataswarm.knowledge.engine.workspace import service as svc
from tests.unit_tests.knowledge_engine.v1.edke_helpers import call, data_of


class _FakeContext:
    """workspace_context 替身：YAML 空间集合与全量列表可控。"""

    def __init__(self, yaml_ids: set[str], records: list):
        self.yaml_ids = set(yaml_ids)
        self.records = records

    def is_yaml_workspace(self, workspace_id):
        return workspace_id in self.yaml_ids

    def list_workspaces(self):
        return list(self.records)

    @staticmethod
    def normalize_db_ref(ref):
        return str(ref or "").strip().rstrip("/").lower()


class _Record:
    def __init__(self, workspace_id, business_db_ref="", metadata_db_ref="sqlite:///meta.db"):
        self.workspace_id = workspace_id
        self.business_db_ref = business_db_ref
        self.metadata_db_ref = metadata_db_ref


class _FakeWorkspaceStore:
    def __init__(self, rows: list[dict]):
        self.rows = {row["workspace_id"]: dict(row) for row in rows}
        self.unbound: list[tuple[str, str]] = []

    def list_workspaces(self):
        return [dict(row) for row in self.rows.values()]

    def update_business_ref(self, workspace_id, db_ref):
        self.rows[workspace_id]["business_db_ref"] = db_ref
        self.unbound.append((workspace_id, db_ref))

    def delete_workspace(self, workspace_id):
        row = self.rows.pop(workspace_id)
        return {"workspace_id": workspace_id,
                "business_db_ref": row["business_db_ref"],
                "metadata_db_ref": row["metadata_db_ref"]}


class _FakeDsStore:
    """按工作空间区分注册表：list_sources(ws) 只返回该空间注册的源。"""

    def __init__(self, by_workspace: dict[str, list[dict]] | None = None,
                 exc: Exception | None = None):
        self.by_workspace = {k: list(v) for k, v in (by_workspace or {}).items()}
        self.exc = exc

    def list_sources(self, workspace_id=None):
        if self.exc:
            raise self.exc
        return [dict(s) for s in self.by_workspace.get(workspace_id, [])]


class _FakeConnector:
    def __init__(self):
        self.invalidated: list[tuple[str, bool]] = []

    def _invalidate(self, db_ref, read_only=True):
        self.invalidated.append((db_ref, read_only))

    def invalidate_source_credentials_cache(self):
        pass

    @staticmethod
    def parse_db_ref(ref):
        return {"path": str(ref).replace("sqlite://", "")}


@pytest.fixture()
def patch_env(monkeypatch):
    """注入替身；测试内按需改 rows / yaml_ids / sources 再调 service。"""
    store = _FakeWorkspaceStore([])
    ds_store = _FakeDsStore()
    connector = _FakeConnector()
    context = _FakeContext(set(), [])
    monkeypatch.setattr(svc, "workspace_store", store)
    monkeypatch.setattr(svc, "workspace_context", context)
    monkeypatch.setattr(svc, "db_connector", connector)
    monkeypatch.setattr("dataswarm.knowledge.engine.datasource.store.list_sources",
                        ds_store.list_sources)
    return store, ds_store, connector, context


def _setup(store, context, rows, records, yaml_ids=frozenset()):
    for row in rows:
        store.rows[row["workspace_id"]] = dict(row)
    context.records = list(records)
    context.yaml_ids = set(yaml_ids)


def test_delete_workspace_not_found(patch_env):
    store, _, _, context = patch_env
    _setup(store, context,
           rows=[{"workspace_id": "other", "business_db_ref": "", "metadata_db_ref": "sqlite:///o.db"}],
           records=[_Record("other")])
    result = svc.delete_workspace("ghost")
    assert result["ok"] is False
    assert result["error_code"] == "WORKSPACE_NOT_FOUND"


def test_delete_workspace_default_rejected(patch_env):
    store, _, _, context = patch_env
    _setup(store, context,
           rows=[{"workspace_id": "default", "business_db_ref": "", "metadata_db_ref": "sqlite:///d.db"}],
           records=[_Record("default")])
    result = svc.delete_workspace("default")
    assert result["ok"] is False
    assert result["error_code"] == "DEFAULT_WORKSPACE_PROTECTED"


def test_delete_workspace_yaml_rejected(patch_env):
    store, _, _, context = patch_env
    _setup(store, context,
           rows=[{"workspace_id": "ws_ui", "business_db_ref": "", "metadata_db_ref": "sqlite:///u.db"}],
           records=[_Record("yaml_ws"), _Record("ws_ui")],
           yaml_ids={"yaml_ws"})
    result = svc.delete_workspace("yaml_ws")
    assert result["ok"] is False
    assert result["error_code"] == "YAML_WORKSPACE_READ_ONLY"


def test_delete_workspace_last_rejected(patch_env):
    store, _, _, context = patch_env
    _setup(store, context,
           rows=[{"workspace_id": "ws_only", "business_db_ref": "", "metadata_db_ref": "sqlite:///m.db"}],
           records=[_Record("ws_only")])
    result = svc.delete_workspace("ws_only")
    assert result["ok"] is False
    assert result["error_code"] == "LAST_WORKSPACE"
    assert "ws_only" in store.rows  # 未删


def test_delete_workspace_cascade_unbind(patch_env, monkeypatch, tmp_path):
    store, ds_store, connector, context = patch_env
    meta_file = tmp_path / "workspace_ws_del.db"
    meta_file.write_bytes(b"sqlite")
    _setup(store, context,
           rows=[
               {"workspace_id": "ws_del", "business_db_ref": "sqlite:///src.db",
                "metadata_db_ref": f"sqlite://{meta_file}"},
               {"workspace_id": "ws_other", "business_db_ref": "sqlite:///src.db",
                "metadata_db_ref": "sqlite:///other.db"},
           ],
           records=[_Record("default", "sqlite:///def.db"), _Record("ws_del", "sqlite:///src.db"),
                    _Record("ws_other", "sqlite:///src.db")])
    ds_store.by_workspace = {"ws_del": [{"source_id": "s1", "db_ref": "sqlite:///src.db"}]}

    result = svc.delete_workspace("ws_del")

    assert result["ok"] is True
    assert result["unbound_workspaces"] == ["ws_other"]
    assert store.unbound == [("ws_other", "")]
    assert "ws_del" not in store.rows
    # 引擎池双通道释放
    assert (f"sqlite://{meta_file}", True) in connector.invalidated
    assert (f"sqlite://{meta_file}", False) in connector.invalidated
    # 元库文件物理删除
    assert not meta_file.exists()


def test_delete_workspace_removes_unshared_schema_baseline(patch_env, monkeypatch, tmp_path):
    store, ds_store, connector, context = patch_env
    meta_file = tmp_path / "workspace_ws_del.db"
    meta_file.write_bytes(b"sqlite")
    artifact_root = tmp_path / "user"
    baseline = artifact_root / "artifact" / "inspection" / "baselines" / "src.json"
    baseline.parent.mkdir(parents=True)
    baseline.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(svc, "get_user_workspace_dir", lambda: artifact_root)
    monkeypatch.setattr(connector, "parse_db_ref",
                        lambda ref: {"type": "sqlite", "path": str(ref).replace("sqlite://", "")})
    _setup(store, context,
           rows=[
               {"workspace_id": "ws_del", "business_db_ref": "sqlite:///src.db",
                "metadata_db_ref": f"sqlite://{meta_file}"},
               {"workspace_id": "ws_other", "business_db_ref": "sqlite:///other.db",
                "metadata_db_ref": "sqlite:///other-meta.db"},
           ],
           records=[_Record("default"), _Record("ws_del", "sqlite:///src.db"),
                    _Record("ws_other", "sqlite:///other.db")])

    result = svc.delete_workspace("ws_del")

    assert result["ok"] is True
    assert not baseline.exists()


def test_delete_workspace_keeps_shared_schema_baseline(patch_env, monkeypatch, tmp_path):
    store, ds_store, connector, context = patch_env
    meta_file = tmp_path / "workspace_ws_del.db"
    meta_file.write_bytes(b"sqlite")
    artifact_root = tmp_path / "user"
    baseline = artifact_root / "artifact" / "inspection" / "baselines" / "src.json"
    baseline.parent.mkdir(parents=True)
    baseline.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(svc, "get_user_workspace_dir", lambda: artifact_root)
    monkeypatch.setattr(connector, "parse_db_ref",
                        lambda ref: {"type": "sqlite", "path": str(ref).replace("sqlite://", "")})
    _setup(store, context,
           rows=[
               {"workspace_id": "ws_del", "business_db_ref": "sqlite:///src.db",
                "metadata_db_ref": f"sqlite://{meta_file}"},
               {"workspace_id": "ws_other", "business_db_ref": "sqlite:///src.db",
                "metadata_db_ref": "sqlite:///other-meta.db"},
           ],
           records=[_Record("default"), _Record("ws_del", "sqlite:///src.db"),
                    _Record("ws_other", "sqlite:///src.db")])

    result = svc.delete_workspace("ws_del")

    assert result["ok"] is True
    assert baseline.exists()


def test_delete_workspace_keeps_binding_when_source_survives(patch_env, tmp_path):
    """同库源在其他空间也注册 → 删除本空间不解绑其他空间的绑定。"""
    store, ds_store, _, context = patch_env
    meta_file = tmp_path / "workspace_ws_del.db"
    meta_file.write_bytes(b"sqlite")
    _setup(store, context,
           rows=[
               {"workspace_id": "ws_del", "business_db_ref": "sqlite:///shared.db",
                "metadata_db_ref": f"sqlite://{meta_file}"},
               {"workspace_id": "ws_other", "business_db_ref": "sqlite:///shared.db",
                "metadata_db_ref": "sqlite:///other.db"},
           ],
           records=[_Record("default", "sqlite:///def.db"), _Record("ws_del", "sqlite:///shared.db"),
                    _Record("ws_other", "sqlite:///shared.db")])
    ds_store.by_workspace = {
        "ws_del": [{"source_id": "s_del", "db_ref": "sqlite:///shared.db"}],
        "ws_other": [{"source_id": "s_keep", "db_ref": "sqlite:///shared.db"}],
    }

    result = svc.delete_workspace("ws_del")

    assert result["ok"] is True
    assert result["unbound_workspaces"] == []
    assert store.unbound == []
    assert store.rows["ws_other"]["business_db_ref"] == "sqlite:///shared.db"


def test_delete_workspace_keeps_binding_when_yaml_declares_ref(patch_env, tmp_path):
    """绑定 ref 是 YAML 工作空间声明的库 → 与被删空间注册源同库也不解绑。"""
    store, ds_store, _, context = patch_env
    meta_file = tmp_path / "workspace_ws_del.db"
    meta_file.write_bytes(b"sqlite")
    _setup(store, context,
           rows=[
               {"workspace_id": "ws_del", "business_db_ref": "sqlite:///legacy.db",
                "metadata_db_ref": f"sqlite://{meta_file}"},
               {"workspace_id": "ws_ui", "business_db_ref": "sqlite:///legacy.db",
                "metadata_db_ref": "sqlite:///ui.db"},
           ],
           records=[_Record("yaml_ws", "sqlite:///legacy.db"), _Record("ws_del", "sqlite:///legacy.db"),
                    _Record("ws_ui", "sqlite:///legacy.db")],
           yaml_ids={"yaml_ws"})
    ds_store.by_workspace = {"ws_del": [{"source_id": "s_del", "db_ref": "sqlite:///legacy.db"}]}

    result = svc.delete_workspace("ws_del")

    assert result["ok"] is True
    assert result["unbound_workspaces"] == []
    assert store.rows["ws_ui"]["business_db_ref"] == "sqlite:///legacy.db"


def test_delete_workspace_unlink_failure_tolerated(patch_env, monkeypatch, tmp_path):
    store, ds_store, _, context = patch_env
    meta_file = tmp_path / "workspace_ws_x.db"
    meta_file.write_bytes(b"sqlite")
    _setup(store, context,
           rows=[{"workspace_id": "ws_x", "business_db_ref": "", "metadata_db_ref": f"sqlite://{meta_file}"}],
           records=[_Record("default"), _Record("ws_x")])

    def _boom(self):
        raise OSError("locked")

    monkeypatch.setattr(Path, "unlink", _boom)

    result = svc.delete_workspace("ws_x")

    assert result["ok"] is True
    assert "warning" in result and "locked" in result["warning"]
    assert "ws_x" not in store.rows


def test_delete_route(monkeypatch):
    """/v1 的删除接口把路径里的工作空间编号交给业务层。"""
    context = workspace_context.WorkspaceContext("ws_1", "ws_1", "", "sqlite:///unused.db")
    monkeypatch.setattr(workspace_context, "resolve", lambda workspace_id=None: context)
    monkeypatch.setattr(svc, "delete_workspace", lambda ws_id: {"ok": True, "workspace_id": ws_id})
    status, payload = call("DELETE", "/v1/workspaces/ws_1")
    assert status == 200 and data_of(payload)["workspace_id"] == "ws_1"
