# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""``/v1`` 的 Release 接口（G4）：发布、digest 幂等、导入、协议校验与本地重绑。

元库用测试进程的临时 SQLite（真 DDL），内容对象存储指向临时目录；跨工作空间导入
用手工构造的包模拟（与导出产物同构）。阶段门 G4 的验收点见
``docs/features/F_31_ontology-release-model.md``。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from dataswarm.knowledge.engine.release import service
from dataswarm.knowledge.engine.release.store import _ensured_refs
from tests.unit_tests.dataagent.fixtures.knowledge_fixture import WORKSPACE, prepare_metadata_db
from tests.unit_tests.knowledge_engine.v1.edke_helpers import call, data_of, import_release_package, unbind_release

ROOT = f"/v1/workspaces/{WORKSPACE}"
PUBLISH = f"{ROOT}/releases:publish"
IMPORT = f"{ROOT}/releases:import"
LIST = f"{ROOT}/releases"
WORKING_COPY = f"{ROOT}/working-copy"
VALIDATE = f"{ROOT}/working-copy:validate"

_KEY = {"Idempotency-Key": "test-key"}


@pytest.fixture()
def release_env(monkeypatch, tmp_path: Path):
    """临时元库 + 临时对象存储 + 工作空间桩（沿用 glossary 用例的环境契约）。"""
    from dataswarm.knowledge.engine.common import workspace_context

    db_path = prepare_metadata_db(monkeypatch, tmp_path)
    context = workspace_context.current_workspace()
    monkeypatch.setattr(workspace_context, "resolve", lambda workspace_id=None: context)
    monkeypatch.setattr(workspace_context, "set_current", lambda workspace_id=None: None)
    monkeypatch.setattr(workspace_context, "reset", lambda token: None)
    monkeypatch.setenv("JIUWENSWARM_RELEASE_OBJECT_DIR", str(tmp_path / "release-objects"))
    _ensured_refs.clear()
    yield db_path
    _ensured_refs.clear()


def _seed_term(db_path: Path, term_id: str, name: str) -> None:
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "INSERT INTO dw_ontology_terms (term_id,name,definition,synonyms,status,owner,source,tags,"
            "fingerprint,scope_json,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (term_id, name, f"{name}的定义", "[]", "active", "", "manual", "", "", "{}", "t0", "t0"),
        )


def _seed_knowledge(db_path: Path, asset_id: str) -> None:
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "INSERT INTO dw_business_knowledge (asset_id,workspace_id,asset_type,title,content,status,"
            "lineage_id,published_at,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (asset_id, WORKSPACE, "rule", f"规则{asset_id}", "内容", "published", "lin-1", "t0", "t0", "t0"),
        )


def _rows(db_path: Path, sql: str, params: tuple = ()) -> list[tuple]:
    with sqlite3.connect(db_path) as conn:
        return list(conn.execute(sql, params).fetchall())


def _package(term_id: str = "term_x", *, source_ids: list[str] | None = None) -> dict:
    from dataswarm.knowledge.engine.release import protocol
    refs = [{"source": source} for source in source_ids or []]
    return protocol.new_document(
        terms=[{"term_id": term_id, "name": f"导入术语{term_id}", "definition": "外部定义", "physical_refs": refs}],
        physical_contract={"sources": [{**ref, "refs": [ref]} for ref in refs]},
    )


def _malformed(document: dict) -> bytes:
    import io
    import json
    import zipfile

    from dataswarm.knowledge.engine.release import archive
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as package:
        package.writestr("manifest.json", json.dumps(archive.read_manifest(archive.package_release(_package()))))
        package.writestr("content.json", json.dumps(document))
    return out.getvalue()


# ---------------------------------------------------------------------------
# 发布
# ---------------------------------------------------------------------------

def test_publish_requires_idempotency_key(release_env) -> None:
    status, payload = call("POST", PUBLISH, body={})
    assert status == 400
    assert payload["error"]["code"] == "IDEMPOTENCY_KEY_REQUIRED"


def test_publish_empty_working_copy_rejected(release_env) -> None:
    status, payload = call("POST", PUBLISH, body={}, headers=_KEY)
    assert status == 422
    assert payload["error"]["code"] == "VALIDATION_FAILED"
    assert any("没有任何正式语义资产" in issue for issue in payload["error"]["details"]["issues"])
    assert _rows(release_env, "SELECT COUNT(*) FROM dw_workspace_releases") == [(0,)]


def test_publish_creates_release_and_switches_active(release_env) -> None:
    _seed_term(release_env, "term_1", "GMV")
    status, payload = call("POST", PUBLISH, body={}, headers=_KEY)
    assert status == 201, payload
    release = data_of(payload)
    assert release["release_id"].startswith("rel_")
    assert release["status"] == "ready"
    assert release["is_active"] is True
    assert release["asset_counts"]["terms"] == 1
    assert release["asset_counts"]["physical_sources"] == 0
    assert _rows(release_env, "SELECT active_release_id FROM dw_workspace_release_state") == [(release["release_id"],)]

    status, payload = call("GET", WORKING_COPY)
    assert data_of(payload)["active_release_id"] == release["release_id"]


def test_publish_excludes_deprecated_terms(release_env) -> None:
    """术语删除是软删除（deprecated 落库）；发布口径只收 active，计数与内容行都不含已删术语。"""
    _seed_term(release_env, "term_1", "GMV")
    with sqlite3.connect(release_env) as conn:
        conn.execute(
            "INSERT INTO dw_ontology_terms (term_id,name,definition,synonyms,status,owner,source,tags,"
            "fingerprint,scope_json,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            ("term_2", "已删术语", "应被过滤", "[]", "deprecated", "", "manual", "", "", "{}", "t0", "t0"),
        )
    status, payload = call("POST", VALIDATE, body={})
    assert status == 200, payload
    assert data_of(payload)["asset_counts"]["terms"] == 1
    release = data_of(call("POST", PUBLISH, body={}, headers=_KEY)[1])
    assert release["asset_counts"]["terms"] == 1


def test_publish_same_content_is_idempotent(release_env) -> None:
    _seed_term(release_env, "term_1", "GMV")
    first = data_of(call("POST", PUBLISH, body={}, headers=_KEY)[1])
    second = data_of(call("POST", PUBLISH, body={}, headers={"Idempotency-Key": "another-key"})[1])
    assert second["release_id"] == first["release_id"]
    assert second["content_digest"] == first["content_digest"]
    assert _rows(release_env, "SELECT COUNT(*) FROM dw_workspace_releases") == [(1,)]


def test_publish_ignores_timestamp_only_changes(release_env) -> None:
    _seed_term(release_env, "term_1", "GMV")
    first = data_of(call("POST", PUBLISH, body={}, headers=_KEY)[1])
    with sqlite3.connect(release_env) as conn:
        conn.execute("UPDATE dw_ontology_terms SET updated_at='t9' WHERE term_id='term_1'")
    second = data_of(call("POST", PUBLISH, body={}, headers={"Idempotency-Key": "k2"})[1])
    assert second["release_id"] == first["release_id"]


def test_publish_new_content_creates_new_release_and_reswitches_active(release_env) -> None:
    _seed_term(release_env, "term_1", "GMV")
    first = data_of(call("POST", PUBLISH, body={}, headers=_KEY)[1])
    _seed_term(release_env, "term_2", "净收入")
    second = data_of(call("POST", PUBLISH, body={}, headers={"Idempotency-Key": "k2"})[1])
    assert second["release_id"] != first["release_id"]
    assert second["content_digest"] != first["content_digest"]
    assert second["is_active"] is True
    # 旧版本保留、不再 active，但仍可读
    old = data_of(call("GET", f"{LIST}/{first['release_id']}")[1])
    assert old["is_active"] is False
    assert old["status"] == "ready"
    items = data_of(call("GET", LIST)[1])["items"]
    assert {item["release_id"] for item in items} == {second["release_id"], first["release_id"]}


def test_publish_transaction_is_all_or_nothing(release_env, monkeypatch) -> None:
    _seed_term(release_env, "term_1", "GMV")
    from dataswarm.knowledge.engine.release import store

    def _boom(conn, workspace_id, release_id, *, set_by: str = "") -> None:
        raise RuntimeError("active 指针写入失败")

    monkeypatch.setattr(store, "set_active", _boom)
    with pytest.raises(RuntimeError):
        service.publish(created_by="tester")
    assert _rows(release_env, "SELECT COUNT(*) FROM dw_workspace_releases") == [(0,)]
    assert _rows(release_env, "SELECT COUNT(*) FROM dw_workspace_release_state") == [(0,)]


def test_publish_rejects_unknown_source_reference(release_env) -> None:
    with sqlite3.connect(release_env) as conn:
        conn.execute(
            "INSERT INTO dw_semantic_join_status (join_node_id,source_id,status,note,confirmed_by,confirmed_at) "
            "VALUES ('j1','ghost_src','verified','','tester','t0')"
        )
    status, payload = call("POST", PUBLISH, body={}, headers=_KEY)
    assert status == 422
    assert any("ghost_src" in issue for issue in payload["error"]["details"]["issues"])
    assert _rows(release_env, "SELECT COUNT(*) FROM dw_workspace_releases") == [(0,)]


# ---------------------------------------------------------------------------
# 导入
# ---------------------------------------------------------------------------

def test_import_creates_new_release_without_switching_active(release_env) -> None:
    task, _created = import_release_package(_package(), key="import")
    assert task["status"] == "succeeded" and task["result_kind"] == "release", task
    release_id = task["result_ref"]
    release = data_of(call("GET", f"{LIST}/{release_id}")[1])
    assert release["release_id"].startswith("rel_")
    assert release["release_id"] == _package()["release_id"]
    assert release["is_active"] is False
    assert release["asset_counts"]["terms"] == 1
    # 导入不切 active：指针仍然为空
    assert _rows(release_env, "SELECT COUNT(*) FROM dw_workspace_release_state") == [(0,)]
    # 导入内容不落 Working Copy（消费路径在 G5 起读 Release 内容）
    assert _rows(release_env, "SELECT COUNT(*) FROM dw_ontology_terms") == [(0,)]


def test_import_same_content_and_source_is_idempotent(release_env) -> None:
    first, _ = import_release_package(_package(), key="import-first")
    second, _ = import_release_package(_package(), key="import-second")
    assert second["status"] == "succeeded" and second["result_ref"] == first["result_ref"]
    assert _rows(release_env, "SELECT COUNT(*) FROM dw_workspace_releases") == [(1,)]


def test_import_different_content_is_installed_separately(release_env) -> None:
    first, _ = import_release_package(_package(), key="import-conflict-1")
    assert first["status"] == "succeeded"
    second, _ = import_release_package(_package("term_y"), key="import-conflict-2")
    assert second["status"] == "succeeded" and second["result_ref"] != first["result_ref"]
    assert _rows(release_env, "SELECT COUNT(*) FROM dw_workspace_releases") == [(2,)]


def test_import_keeps_unbound_installation_for_missing_source(release_env) -> None:
    task, _ = import_release_package(_package(source_ids=["ghost"]), key="import-ghost")
    assert task["status"] == "succeeded"
    view = data_of(call("GET", f"{LIST}/{task['result_ref']}")[1])
    assert view["status"] == "unbound" and not view["is_active"]
    assert view["binding_reason_code"] == "SOURCE_NOT_FOUND" and "ghost" in view["binding_reason_detail"]
    assert _rows(release_env, "SELECT COUNT(*) FROM dw_workspace_releases") == [(1,)]


def test_import_rejects_bad_format_and_digest(release_env) -> None:
    bad_version = _package()
    bad_version["format_version"] = 99
    task, _ = import_release_package(_malformed(bad_version), key="import-bad-version")
    assert task["status"] == "failed" and task["error"]["code"] == "VALIDATION_FAILED"
    assert "format_version" in task["error"]["message"]

    task, _ = import_release_package(_package(), key="import-bad-digest", content_digest="0" * 64)
    assert task["status"] == "failed" and task["error"]["code"] == "VALIDATION_FAILED"
    assert "声明的摘要" in task["error"]["message"]


def test_import_rejects_unknown_section(release_env) -> None:
    package = _package()
    package["surprise"] = [{"x": 1}]
    task, _ = import_release_package(_malformed(package), key="import-unknown-section")
    assert task["status"] == "failed" and task["error"]["code"] == "VALIDATION_FAILED"
    assert "surprise" in task["error"]["message"]


# ---------------------------------------------------------------------------
# 失效、校验与查询
# ---------------------------------------------------------------------------

def test_reimport_preserves_unbound_and_explicit_bind_recovers(release_env) -> None:
    first, _ = import_release_package(_package(), key="initial")
    rid = first["result_ref"]
    unbind_release(rid, "引用的物理对象已删除")
    repeated, _ = import_release_package(_package(), key="repeat")
    assert repeated["status"] == "succeeded" and repeated["result_ref"] == rid
    validation = data_of(call("GET", f"{LIST}/{rid}/validation")[1])
    assert validation["status"] == "unbound" and "物理对象" in validation["binding_reason_detail"]
    assert not data_of(call("GET", f"{LIST}?status=ready")[1])["items"]
    assert data_of(call("GET", f"{LIST}?status=unbound")[1])["items"][0]["release_id"] == rid
    status, payload = call("POST", f"{LIST}/{rid}:bind", body={}, headers=_KEY)
    assert status == 200 and data_of(payload)["status"] == "ready"
    assert data_of(call("GET", WORKING_COPY)[1])["active_release_id"] is None


def test_validate_working_copy_dry_run(release_env) -> None:
    result = data_of(call("POST", VALIDATE, body={})[1])
    assert result["ok"] is False and result["issues"]
    _seed_term(release_env, "term_1", "GMV")
    result = data_of(call("POST", VALIDATE, body={})[1])
    assert result["ok"] is True and result["issues"] == []
    assert _rows(release_env, "SELECT COUNT(*) FROM dw_workspace_releases") == [(0,)]


def test_release_not_found(release_env) -> None:
    status, payload = call("GET", f"{LIST}/rel_missing")
    assert status == 404
    assert payload["error"]["code"] == "RELEASE_NOT_FOUND"


def test_release_content_round_trip(release_env) -> None:
    _seed_term(release_env, "term_1", "GMV")
    _seed_knowledge(release_env, "asset_1")
    published = data_of(call("POST", PUBLISH, body={}, headers=_KEY)[1])
    parsed, row = service.load_release_content(published["release_id"])
    assert row["content_digest"] == published["content_digest"]
    assert [term["term_id"] for term in parsed["terms"]] == ["term_1"]
    assert [asset["asset_id"] for asset in parsed["knowledge"]] == ["asset_1"]


# ---------------------------------------------------------------------------
# 手动切换生效版本（只移动 active 指针）
# ---------------------------------------------------------------------------

def _activate(release_id: str) -> str:
    return f"{LIST}/{release_id}:activate"


def test_activate_switches_active_pointer_without_new_content(release_env) -> None:
    _seed_term(release_env, "term_1", "GMV")
    first = data_of(call("POST", PUBLISH, body={}, headers=_KEY)[1])
    _seed_term(release_env, "term_2", "净收入")
    second = data_of(call("POST", PUBLISH, body={}, headers={"Idempotency-Key": "k2"})[1])
    status, payload = call("POST", _activate(first["release_id"]), body={}, headers=_KEY)
    assert status == 200, payload
    assert data_of(payload)["release_id"] == first["release_id"] and data_of(payload)["is_active"] is True
    # 只移动指针：没有新版本，Working Copy 内容不变
    assert _rows(release_env, "SELECT COUNT(*) FROM dw_workspace_releases") == [(2,)]
    assert _rows(release_env, "SELECT active_release_id FROM dw_workspace_release_state") == [(first["release_id"],)]
    assert data_of(call("GET", f"{LIST}/{second['release_id']}")[1])["is_active"] is False
    assert data_of(call("GET", WORKING_COPY)[1])["active_release_id"] == first["release_id"]


def test_activate_is_idempotent_and_requires_idempotency_key(release_env) -> None:
    _seed_term(release_env, "term_1", "GMV")
    published = data_of(call("POST", PUBLISH, body={}, headers=_KEY)[1])
    status, payload = call("POST", _activate(published["release_id"]), body={})
    assert status == 400 and payload["error"]["code"] == "IDEMPOTENCY_KEY_REQUIRED"
    # 切到当前已是生效版本的版本按成功返回
    for key in ("activate-1", "activate-2"):
        status, payload = call("POST", _activate(published["release_id"]), body={}, headers={"Idempotency-Key": key})
        assert status == 200 and data_of(payload)["is_active"] is True, payload


def test_activate_imported_release(release_env) -> None:
    task, _created = import_release_package(_package(), key="import")
    imported = task["result_ref"]
    status, payload = call("POST", _activate(imported), body={}, headers=_KEY)
    assert status == 200, payload
    assert data_of(payload)["is_active"] is True and imported == _package()["release_id"]
    assert _rows(release_env, "SELECT active_release_id FROM dw_workspace_release_state") == [(imported,)]


def test_activate_rejects_invalid_release(release_env) -> None:
    _seed_term(release_env, "term_1", "GMV")
    first = data_of(call("POST", PUBLISH, body={}, headers=_KEY)[1])
    _seed_term(release_env, "term_2", "净收入")
    second = data_of(call("POST", PUBLISH, body={}, headers={"Idempotency-Key": "k2"})[1])
    unbind_release(first["release_id"], "引用的物理对象已删除")
    status, payload = call("POST", _activate(first["release_id"]), body={}, headers=_KEY)
    assert status == 409
    assert payload["error"]["code"] == "RELEASE_BINDING_UNAVAILABLE"
    # 被拒绝时指针保持原值
    assert _rows(release_env, "SELECT active_release_id FROM dw_workspace_release_state") == [(second["release_id"],)]


def test_activate_unknown_release_is_not_found(release_env) -> None:
    status, payload = call("POST", _activate("rel_missing"), body={}, headers=_KEY)
    assert status == 404
    assert payload["error"]["code"] == "RELEASE_NOT_FOUND"


def test_unbound_active_selection_is_retained_until_cleared(release_env) -> None:
    _seed_term(release_env, "term_1", "GMV")
    published = data_of(call("POST", PUBLISH, body={}, headers=_KEY)[1])
    assert published["is_active"] is True
    assert data_of(call("GET", WORKING_COPY)[1])["active_release_id"] == published["release_id"]

    unbind_release(published["release_id"], "引用的物理对象已删除")

    rows = {row["release_id"]: row for row in data_of(call("GET", LIST)[1])["items"]}
    assert rows[published["release_id"]]["status"] == "unbound"
    assert rows[published["release_id"]]["is_active"] is True
    assert data_of(call("GET", f"{LIST}/{published['release_id']}")[1])["is_active"] is True
    assert data_of(call("GET", WORKING_COPY)[1])["active_release_id"] == published["release_id"]
    assert _rows(release_env, "SELECT active_release_id FROM dw_workspace_release_state") == [(published["release_id"],)]
    # 失效不等于清空：清空接口照常可以删掉这行指针
    status, payload = call("POST", f"{ROOT}/releases/active:clear", body={}, headers=_KEY)
    assert status == 200 and data_of(payload)["active_release_id"] is None, payload
    assert _rows(release_env, "SELECT COUNT(*) FROM dw_workspace_release_state") == [(0,)]


def test_workspace_gets_an_active_release_again_after_invalidation(release_env) -> None:
    """生效版本失效后：切到另一个未失效版本或再发布，照常得到生效版本。"""
    _seed_term(release_env, "term_1", "GMV")
    first = data_of(call("POST", PUBLISH, body={}, headers=_KEY)[1])
    _seed_term(release_env, "term_2", "净收入")
    second = data_of(call("POST", PUBLISH, body={}, headers={"Idempotency-Key": "k2"})[1])
    unbind_release(second["release_id"], "引用的物理对象已删除")
    assert data_of(call("GET", WORKING_COPY)[1])["active_release_id"] == second["release_id"]

    status, payload = call("POST", _activate(first["release_id"]), body={}, headers=_KEY)
    assert status == 200 and data_of(payload)["is_active"] is True, payload
    assert data_of(call("GET", WORKING_COPY)[1])["active_release_id"] == first["release_id"]

    _seed_term(release_env, "term_3", "毛利")
    third = data_of(call("POST", PUBLISH, body={}, headers={"Idempotency-Key": "k3"})[1])
    assert third["is_active"] is True
    assert data_of(call("GET", f"{LIST}/{first['release_id']}")[1])["is_active"] is False


def test_activate_requires_capability(release_env) -> None:
    from dataswarm.knowledge.service.v1.request import Principal

    _seed_term(release_env, "term_1", "GMV")
    published = data_of(call("POST", PUBLISH, body={}, headers=_KEY)[1])
    consumer = Principal("consumer", capabilities=frozenset({"release:read"}))
    status, payload = call_on_router("POST", _activate(published["release_id"]), body={}, headers=_KEY,
                                     principal=consumer)
    assert status == 403
    assert payload["error"]["code"] == "ACCESS_DENIED"
    assert _rows(release_env, "SELECT active_release_id FROM dw_workspace_release_state") == [(published["release_id"],)]


# ---------------------------------------------------------------------------
# 能力分离（企业只读消费的服务端强制基础）
# ---------------------------------------------------------------------------

def test_publish_requires_capability(release_env) -> None:
    from dataswarm.knowledge.service.v1.request import Principal

    _seed_term(release_env, "term_1", "GMV")
    consumer = Principal("consumer", capabilities=frozenset({"release:read"}))
    status, payload = call_on_router("POST", PUBLISH, body={}, headers=_KEY, principal=consumer)
    assert status == 403
    assert payload["error"]["code"] == "ACCESS_DENIED"


def test_import_requires_capability(release_env) -> None:
    from dataswarm.knowledge.service.v1.request import Principal

    publisher = Principal("publisher", capabilities=frozenset({"release:publish"}))
    status, payload = call_on_router("POST", IMPORT, body={"package": _package()}, headers=_KEY,
                                     principal=publisher)
    assert status == 403
    assert payload["error"]["code"] == "ACCESS_DENIED"


def test_readonly_consumer_reads_the_workspace_but_cannot_mutate_releases(release_env) -> None:
    from tests.unit_tests.knowledge_engine.v1.edke_helpers import readonly_consumer

    _seed_term(release_env, "term_1", "GMV")
    consumer = readonly_consumer()
    status, payload = call_on_router("GET", WORKING_COPY, body=None, headers={}, principal=consumer)
    assert status == 200 and data_of(payload)["active_release_id"] is None
    status, payload = call_on_router("GET", LIST, body=None, headers={}, principal=consumer)
    assert status == 200 and data_of(payload)["items"] == []
    for method, path, body in [("POST", PUBLISH, {}), ("POST", VALIDATE, {}),
                               ("POST", IMPORT, {"package": _package()}), ("POST", _activate("rel_any"), {})]:
        status, payload = call_on_router(method, path, body=body, headers=_KEY, principal=consumer)
        assert status == 403 and payload["error"]["code"] == "ACCESS_DENIED", (path, payload)
    assert _rows(release_env, "SELECT COUNT(*) FROM dw_workspace_releases") == [(0,)]


def call_on_router(method: str, path: str, *, body, headers, principal) -> tuple[int, dict]:
    from dataswarm.knowledge.service.v1 import registry
    from tests.unit_tests.knowledge_engine.v1.edke_helpers import call_on

    registry.load()
    return call_on(registry.ROUTER, method, path, body=body, headers=headers, principal=principal)
