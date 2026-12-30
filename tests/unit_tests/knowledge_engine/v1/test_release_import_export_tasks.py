# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""G8 导入/导出异步任务：上传目标绑定、finalize 状态机、租约 fencing 与制品过期。

锁定设计《02-EDKE接口与执行上下文》§6 与《04-存储与异步任务》§2：
- 导入 ``awaiting_upload → queued → running → succeeded/failed/expired``；
- 上传目标短期且绑定 Task，错误 token/过期目标不能继续导入；
- 失败任务不能复活，修正后必须新建任务；
- 导出产出 24h 制品与短期下载凭证，过期后对象回收；
- 多副本认领靠租约 + fencing，旧 worker 晚到不能提交结果；
- 未引用对象由清理器延迟回收，不删除 Release 仍引用的内容。
"""

from __future__ import annotations

import os
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from dataswarm.knowledge.engine.common import workspace_context
from dataswarm.knowledge.engine.release import archive, content, objects
from dataswarm.knowledge.engine.release import store as release_store
from dataswarm.knowledge.engine.release.store import _ensured_refs
from dataswarm.knowledge.engine.tasks import service as task_service
from dataswarm.knowledge.engine.tasks import store as task_store
from dataswarm.knowledge.engine.tasks import worker
from tests.unit_tests.dataagent.fixtures.knowledge_fixture import WORKSPACE, prepare_metadata_db
from tests.unit_tests.knowledge_engine.v1.edke_helpers import call, data_of, memory_store, readonly_consumer

ROOT = f"/v1/workspaces/{WORKSPACE}"
PUBLISH = f"{ROOT}/releases:publish"
IMPORT = f"{ROOT}/releases:import"


@pytest.fixture()
def task_env(monkeypatch, tmp_path: Path):
    """临时元库 + 对象目录 + 工作空间桩；任务/Release schema 都走真实 DDL。"""
    db_path = prepare_metadata_db(monkeypatch, tmp_path)
    context = workspace_context.current_workspace()
    monkeypatch.setattr(workspace_context, "resolve", lambda workspace_id=None: context)
    monkeypatch.setattr(workspace_context, "set_current", lambda workspace_id=None: None)
    monkeypatch.setattr(workspace_context, "reset", lambda token: None)
    monkeypatch.setenv("JIUWENSWARM_RELEASE_OBJECT_DIR", str(tmp_path / "release-objects"))
    _ensured_refs.clear()
    task_store._ensured_refs.clear()
    yield db_path
    _ensured_refs.clear()
    task_store._ensured_refs.clear()


def _seed_term(db_path: Path, term_id: str = "term_1", name: str = "GMV") -> None:
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "INSERT INTO dw_ontology_terms (term_id,name,definition,synonyms,status,owner,source,tags,"
            "fingerprint,scope_json,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (term_id, name, f"{name}的定义", "[]", "active", "", "manual", "", "", "{}", "t0", "t0"),
        )


def _package(term_id: str = "term_x") -> dict[str, Any]:
    from dataswarm.knowledge.engine.release import protocol
    return protocol.new_document(terms=[{"term_id": term_id, "name": f"导入术语{term_id}", "definition": "外部定义"}])


def _rows(db_path: Path, sql: str, params: tuple = ()) -> list[tuple]:
    with sqlite3.connect(db_path) as conn:
        return list(conn.execute(sql, params).fetchall())


def _request(method: str, path: str, body: Any = None, headers: dict | None = None) -> tuple[int, dict]:
    with memory_store():
        return call(method, path, body, headers)


def _create_import(data: bytes, *, key: str, digest: str = "") -> dict[str, Any]:
    body: dict[str, Any] = {"size_bytes": len(data)}
    if digest:
        body["content_digest"] = digest
    status, payload = _request("POST", IMPORT, body, {"Idempotency-Key": key})
    assert status == 202, payload
    return data_of(payload)


_UPLOAD_KEYS = iter(f"upload-{index}" for index in range(10000))


def _upload(task_id: str, token: str, data: bytes, *, content_type: str = "application/zip",
            key: str = "") -> tuple[int, dict]:
    headers = {"Content-Type": content_type,
               "Idempotency-Key": key or f"{task_id}-{next(_UPLOAD_KEYS)}"}
    return _request("POST", f"/v1/tasks/{task_id}:upload?token={token}", data, headers)


def test_upload_response_carries_package_manifest(task_env: Path) -> None:
    """上传响应附 package_manifest：finalize 前确认「这是哪个版本导出的包」。"""
    data = archive.package_release(_package())
    created = _create_import(data, key="manifest-create")
    status, payload = _upload(created["task"]["task_id"], created["upload"]["token"], data, key="manifest-upload")
    assert status == 200, payload
    manifest = data_of(payload)["package_manifest"]
    assert manifest["release_id"] == _package()["release_id"]
    assert manifest["package_kind"] == "dataswarm.release"
    assert manifest["format_version"] == 2
    assert manifest["content_digest"]
    assert set(manifest) == {"release_id", "package_kind", "format_version", "content_digest"}


def _get_task(task_id: str) -> dict[str, Any]:
    status, payload = _request("GET", f"/v1/tasks/{task_id}")
    assert status == 200, payload
    return data_of(payload)


# ---------------------------------------------------------------------------
# 导入任务状态机
# ---------------------------------------------------------------------------


def test_import_task_lifecycle_and_upload_target_binding(task_env: Path) -> None:
    data = archive.package_release(_package())
    created = _create_import(data, key="lifecycle", digest=content.logical_digest(_package()))
    task, upload = created["task"], created["upload"]
    assert task["status"] == "awaiting_upload" and task["task_type"] == "release_import"
    assert upload["task_id"] == task["task_id"] and upload["max_bytes"] == archive.MAX_PACKAGE_BYTES
    assert upload["expires_at"] and upload["token"]

    # 上传目标凭证绑定 Task：错 token 拒绝且任务保持待上传
    status, payload = _upload(task["task_id"], "wrong-token", data)
    assert status == 403 and payload["error"]["code"] == "ACCESS_DENIED"
    assert _get_task(task["task_id"])["status"] == "awaiting_upload"

    # 二进制接口只接受声明的媒体类型
    status, payload = _upload(task["task_id"], upload["token"], data, content_type="text/plain")
    assert status == 415 and payload["error"]["code"] == "UNSUPPORTED_MEDIA_TYPE"

    status, payload = _upload(task["task_id"], upload["token"], data)
    assert status == 200, payload
    uploaded = data_of(payload)
    assert uploaded["input_bytes"] == len(data) and uploaded["status"] == "awaiting_upload"

    status, payload = _request("POST", f"/v1/tasks/{task['task_id']}:finalize", {})
    assert status == 400 and payload["error"]["code"] == "IDEMPOTENCY_KEY_REQUIRED"
    status, payload = _request("POST", f"/v1/tasks/{task['task_id']}:finalize", {},
                               {"Idempotency-Key": "finalize"})
    assert status == 202, payload
    assert data_of(payload)["status"] == "queued"

    worker.run_once(owner="lifecycle-worker")
    finished = _get_task(task["task_id"])
    assert finished["status"] == "succeeded" and finished["result_kind"] == "release"
    release_id = finished["result_ref"]
    status, payload = _request("GET", f"{ROOT}/releases/{release_id}")
    release = data_of(payload)
    assert release["release_id"] == _package()["release_id"] and release["is_active"] is False
    assert _rows(task_env, "SELECT COUNT(*) FROM dw_workspace_release_state") == [(0,)]

    # 终态任务不能再 finalize / 再上传
    status, payload = _request("POST", f"/v1/tasks/{task['task_id']}:finalize", {},
                               {"Idempotency-Key": "finalize-again"})
    assert status == 409 and payload["error"]["code"] == "TASK_NOT_FINALIZABLE"
    status, payload = _upload(task["task_id"], upload["token"], data)
    assert status == 409 and payload["error"]["code"] == "TASK_NOT_FINALIZABLE"


def test_upload_requires_idempotency_key_and_replays_the_recorded_response(task_env: Path) -> None:
    data = archive.package_release(_package())
    created = _create_import(data, key="upload-idem")
    task, upload = created["task"], created["upload"]
    upload_path = f"/v1/tasks/{task['task_id']}:upload?token={upload['token']}"

    status, payload = _request("POST", upload_path, data, {"Content-Type": "application/zip"})
    assert status == 400 and payload["error"]["code"] == "IDEMPOTENCY_KEY_REQUIRED"
    assert _get_task(task["task_id"])["status"] == "awaiting_upload"

    # 同键重放返回已记录的响应；同键不同包按内容摘要判冲突（三条请求共用同一幂等存储）
    with memory_store():
        status, payload = call("POST", upload_path, data,
                               {"Content-Type": "application/zip", "Idempotency-Key": "upload-once"})
        assert status == 200, payload
        replay = call("POST", upload_path, data,
                      {"Content-Type": "application/zip", "Idempotency-Key": "upload-once"})
        assert replay[0] == 200 and data_of(replay[1])["input_bytes"] == len(data)
        status, payload = call("POST", upload_path, b"not-a-zip",
                               {"Content-Type": "application/zip", "Idempotency-Key": "upload-once"})
    assert status == 409 and payload["error"]["code"] == "IDEMPOTENCY_CONFLICT"
    assert _get_task(task["task_id"])["status"] == "awaiting_upload"


def test_expired_upload_target_marks_task_expired(task_env: Path) -> None:
    data = archive.package_release(_package())
    created = _create_import(data, key="expired")
    task_id = created["task"]["task_id"]
    with sqlite3.connect(task_env) as conn:
        conn.execute("UPDATE dw_async_tasks SET upload_expires_at=? WHERE task_id=?",
                     ("2000-01-01T00:00:00+08:00", task_id))
    status, payload = _upload(task_id, created["upload"]["token"], data)
    assert status == 409 and payload["error"]["code"] == "TASK_NOT_FINALIZABLE"
    task = _get_task(task_id)
    assert task["status"] == "expired" and task["error"]["code"] == "UPLOAD_TARGET_EXPIRED"
    status, payload = _request("POST", f"/v1/tasks/{task_id}:finalize", {}, {"Idempotency-Key": "finalize"})
    assert status == 409 and payload["error"]["code"] == "TASK_NOT_FINALIZABLE"
    assert _rows(task_env, "SELECT COUNT(*) FROM dw_workspace_releases") == [(0,)]


def test_failed_finalize_cannot_be_revived_by_reupload(task_env: Path) -> None:
    data = b"not-a-zip-package"
    created = _create_import(data, key="broken")
    task_id = created["task"]["task_id"]
    status, payload = _upload(task_id, created["upload"]["token"], data)
    assert status == 200, payload
    status, payload = _request("POST", f"/v1/tasks/{task_id}:finalize", {},
                               {"Idempotency-Key": "finalize"})
    assert status == 422 and payload["error"]["code"] == "VALIDATION_FAILED"
    task = _get_task(task_id)
    assert task["status"] == "failed" and task["error"]["code"] == "VALIDATION_FAILED"
    status, payload = _upload(task_id, created["upload"]["token"], archive.package_release(_package()))
    assert status == 409 and payload["error"]["code"] == "TASK_NOT_FINALIZABLE"
    assert _rows(task_env, "SELECT COUNT(*) FROM dw_workspace_releases") == [(0,)]


# ---------------------------------------------------------------------------
# 导出任务与制品
# ---------------------------------------------------------------------------


def _publish_for_export(task_env: Path, key: str = "export-source") -> str:
    _seed_term(task_env)
    status, payload = _request("POST", PUBLISH, {}, {"Idempotency-Key": key})
    assert status == 201, payload
    return str(data_of(payload)["release_id"])


def test_export_task_produces_expiring_artifact_with_short_lived_download(task_env: Path) -> None:
    release_id = _publish_for_export(task_env)
    status, payload = _request("POST", f"{ROOT}/releases/{release_id}:export", {},
                               {"Idempotency-Key": "export"})
    assert status == 202, payload
    task = data_of(payload)
    assert task["status"] == "queued" and task["task_type"] == "release_export"

    worker.run_once(owner="export-worker")
    task = _get_task(task["task_id"])
    assert task["status"] == "succeeded" and task["result_kind"] == "artifact"
    artifact_id = task["result_ref"]

    status, payload = _request("GET", f"/v1/artifacts/{artifact_id}")
    assert status == 200, payload
    artifact = data_of(payload)
    assert artifact["status"] == "ready" and artifact["content_type"] == "application/zip"
    assert artifact["size_bytes"] > 0 and len(artifact["sha256"]) == 64
    assert "object_key" not in artifact and "path" not in artifact
    download = artifact["download"]
    assert download["token"] and download["expires_at"]

    data = task_service.verify_artifact_download(artifact_id, download["token"])
    package = archive.unpack_release(data)
    release_row = release_store.get_release(WORKSPACE, release_id)
    assert release_row is not None
    assert content.logical_digest(package) == release_row["content_digest"]
    with pytest.raises(PermissionError):
        task_service.verify_artifact_download(artifact_id, "forged-token")

    # 制品默认 24 小时过期；到期清理删除对象，读取返回 410
    row = task_store.get_artifact_row(artifact_id)
    assert row is not None and objects.has_object(str(row["object_key"]))
    outcome = task_service.expire_artifacts(now=datetime.now().astimezone() + timedelta(hours=25))
    assert outcome == {"expired": 1, "deleted_objects": 1}
    assert not objects.has_object(str(row["object_key"]))
    status, payload = _request("GET", f"/v1/artifacts/{artifact_id}")
    assert status == 410 and payload["error"]["code"] == "ARTIFACT_EXPIRED"
    assert _get_task(task["task_id"])["status"] == "succeeded"


def test_artifact_requires_export_capability_and_missing_resources_use_stable_codes(
    task_env: Path,
) -> None:
    from dataswarm.knowledge.service.v1 import registry
    from tests.unit_tests.knowledge_engine.v1.edke_helpers import call_on

    release_id = _publish_for_export(task_env)
    _request("POST", f"{ROOT}/releases/{release_id}:export", {}, {"Idempotency-Key": "export-cap"})
    worker.run_once(owner="export-cap-worker")
    rows = _rows(task_env, "SELECT result_ref FROM dw_async_tasks WHERE status='succeeded'")
    artifact_id = str(rows[0][0])
    registry.load()
    status, payload = call_on(registry.ROUTER, "GET", f"/v1/artifacts/{artifact_id}",
                              principal=readonly_consumer())
    assert status == 403 and payload["error"]["code"] == "ACCESS_DENIED"

    status, payload = _request("GET", "/v1/tasks/task_missing")
    assert status == 404 and payload["error"]["code"] == "TASK_NOT_FOUND"
    status, payload = _request("GET", "/v1/artifacts/art_missing")
    assert status == 404 and payload["error"]["code"] == "ARTIFACT_NOT_FOUND"


# ---------------------------------------------------------------------------
# 租约与 fencing
# ---------------------------------------------------------------------------


def test_lease_expiry_reclaims_and_old_worker_cannot_commit(task_env: Path) -> None:
    release_id = _publish_for_export(task_env)
    _request("POST", f"{ROOT}/releases/{release_id}:export", {}, {"Idempotency-Key": "fence"})
    old = task_store.claim_next_task("worker-old", lease_seconds=60)
    assert old is not None and old["status"] == "running" and old["fencing_generation"] == 1
    with sqlite3.connect(task_env) as conn:
        conn.execute("UPDATE dw_async_tasks SET lease_until=? WHERE task_id=?",
                     ("2000-01-01T00:00:00+08:00", old["task_id"]))
    new = task_store.claim_next_task("worker-new", lease_seconds=60)
    assert new is not None and new["task_id"] == old["task_id"]
    assert new["fencing_generation"] == 2 and new["lease_owner"] == "worker-new"

    with task_store.transaction() as conn:
        stale = task_store.finish_claimed_task(
            conn, old["task_id"], owner="worker-old", fencing_generation=1,
            status=task_store.STATUS_SUCCEEDED, result_kind="artifact", result_ref="art_forged",
        )
    assert stale == 0
    current = task_store.get_task(old["task_id"])
    assert current is not None and current["status"] == "running" and current["lease_owner"] == "worker-new"
    assert _rows(task_env, "SELECT COUNT(*) FROM dw_artifacts") == [(0,)]

    with task_store.transaction() as conn:
        fresh = task_store.finish_claimed_task(
            conn, old["task_id"], owner="worker-new", fencing_generation=2,
            status=task_store.STATUS_FAILED, error_code="TEST", error_message="done",
        )
    assert fresh == 1


def test_old_import_worker_fence_lost_leaves_no_release(task_env: Path) -> None:
    data = archive.package_release(_package())
    created = _create_import(data, key="fence-import")
    task_id = created["task"]["task_id"]
    _upload(task_id, created["upload"]["token"], data)
    _request("POST", f"/v1/tasks/{task_id}:finalize", {}, {"Idempotency-Key": "finalize"})
    old = task_store.claim_next_task("worker-old", lease_seconds=60)
    assert old is not None
    with sqlite3.connect(task_env) as conn:
        conn.execute("UPDATE dw_async_tasks SET lease_until=? WHERE task_id=?",
                     ("2000-01-01T00:00:00+08:00", task_id))
    new = task_store.claim_next_task("worker-new", lease_seconds=60)
    assert new is not None and new["fencing_generation"] == old["fencing_generation"] + 1

    worker._run_import(old, owner="worker-old", now=datetime.now().astimezone())
    assert _rows(task_env, "SELECT COUNT(*) FROM dw_workspace_releases") == [(0,)]
    current = task_store.get_task(task_id)
    assert current is not None and current["status"] == "running" and current["lease_owner"] == "worker-new"


# ---------------------------------------------------------------------------
# 孤儿对象清理
# ---------------------------------------------------------------------------


def test_orphan_cleanup_keeps_referenced_release_objects(task_env: Path) -> None:
    release_id = _publish_for_export(task_env, key="orphan-source")
    row = release_store.get_release(WORKSPACE, release_id)
    assert row is not None
    release_key = str(row["content_digest"])
    orphan_key = "ff" + "0" * 62
    objects.write_object(orphan_key, b"orphan")
    for key in (release_key, orphan_key):
        os.utime(objects.object_path(key), (1, 1))

    outcome = task_service.cleanup_orphan_objects(grace_seconds=0)
    assert outcome["status"] == "ok" and outcome["deleted"] >= 1
    assert objects.has_object(release_key) is True
    assert objects.has_object(orphan_key) is False


def test_scope_free_task_routes_locate_workspace_across_registry(tmp_path: Path, monkeypatch) -> None:
    """多工作空间且无当前上下文时，scope=none 任务/制品接口跨空间定位（G10 冒烟暴露）。

    每个空间一张元库；任务建在 ws-a 后，不带任何空间上下文调用
    get/upload/finalize/get_artifact 必须定位到 ws-a 并落到正确元库，
    而不是抛 WORKSPACE_CONTEXT_REQUIRED 或读默认库落空。
    """
    from dataswarm.knowledge.engine.common import workspace_context as wc
    from dataswarm.knowledge.engine.common.schema.ensure import ensure_system_schema

    db_a, db_b = tmp_path / "ws-a.db", tmp_path / "ws-b.db"
    for ref in (f"sqlite://{db_a}", f"sqlite://{db_b}"):
        ensure_system_schema(ref)
    ctx_a = wc.WorkspaceContext("ws-a", "空间A", "", f"sqlite://{db_a}")
    ctx_b = wc.WorkspaceContext("ws-b", "空间B", "", f"sqlite://{db_b}")
    mapping = {"ws-a": ctx_a, "ws-b": ctx_b}

    def fake_resolve(workspace_id=None):
        if workspace_id is None:
            raise wc.WorkspaceContextRequired(["ws-a", "ws-b"])
        if workspace_id in mapping:
            return mapping[workspace_id]
        raise wc.WorkspaceNotFound(workspace_id)

    monkeypatch.setattr(wc, "resolve", fake_resolve)
    monkeypatch.setattr(wc, "list_workspaces", lambda: [ctx_a, ctx_b])
    monkeypatch.delenv("JIUWENSWARM_ORCH_DB", raising=False)
    monkeypatch.delenv("JIUWENSWARM_WORKSPACE_ID", raising=False)
    monkeypatch.setenv("JIUWENSWARM_RELEASE_OBJECT_DIR", str(tmp_path / "objects"))
    task_store._ensured_refs.clear()

    data = archive.package_release(_package("term_multi_ws"))
    token = wc.set_current("ws-a")
    try:
        created = task_service.create_import_task(declared_bytes=len(data), principal_id="g10")
    finally:
        wc.reset(token)
    task_id = created["task"]["task_id"]

    # 无当前空间：查询、上传、finalize 都要跨空间定位到 ws-a
    view = task_service.get_task(task_id)
    assert view["workspace_id"] == "ws-a" and view["status"] == "awaiting_upload"
    view = task_service.upload_package(task_id, created["upload"]["token"], data)
    assert view["input_bytes"] == len(data)
    view = task_service.finalize_task(task_id)
    assert view["status"] == "queued"

    with pytest.raises(task_service.TaskNotFoundError):
        task_service.get_task("task_does_not_exist")

    # 制品同样跨空间定位：行在 ws-a，无上下文读取拿到元数据与下载凭证
    artifact_id = "art_multws000001"
    token = wc.set_current("ws-a")
    try:
        with task_store.transaction() as conn:
            task_store.insert_artifact(conn, {
                "artifact_id": artifact_id, "workspace_id": "ws-a", "task_id": "",
                "size_bytes": 8, "sha256": "0" * 64, "object_key": "0" * 64,
                "expires_at": "2999-01-01T00:00:00+00:00",
            })
    finally:
        wc.reset(token)
    artifact = task_service.get_artifact(artifact_id)
    assert artifact["workspace_id"] == "ws-a" and artifact["download"]["token"]

    # 定位作用域不泄漏：结束后仍是无上下文形态
    with pytest.raises(wc.WorkspaceContextRequired):
        wc.current_workspace()


# ---------------------------------------------------------------------------
# 受控下载通道（非 /v1：GET /download/artifacts/{artifact_id}?token=...）
# ---------------------------------------------------------------------------


class _StubDownloadHandler:
    """进程内桩处理器：记录状态码、响应头与写出的字节。"""

    def __init__(self, path: str) -> None:
        self.path = path
        self.status = 0
        self.headers: list[tuple[str, str]] = []
        self.body = bytearray()

    def send_response(self, code: int) -> None:
        self.status = code

    def send_header(self, key: str, value: str) -> None:
        self.headers.append((key, value))

    def end_headers(self) -> None:
        return None

    def _write_json(self, status: int, payload: dict) -> None:
        self.status = status

    @property
    def wfile(self) -> _StubDownloadHandler:
        return self

    def write(self, data: bytes) -> None:
        self.body.extend(data)


def test_artifact_download_channel_serves_zip_bytes(task_env: Path) -> None:
    """正确凭证经下载通道拿到完整 ZIP 字节；坏凭证 403，非 GET 405。"""
    from dataswarm.knowledge.service import artifact_download

    release_id = _publish_for_export(task_env, key="export-dl-src")
    status, payload = _request("POST", f"{ROOT}/releases/{release_id}:export", {},
                               {"Idempotency-Key": "export-dl"})
    assert status == 202, payload
    task = data_of(payload)
    worker.run_once(owner="export-dl-worker")
    artifact_id = _get_task(task["task_id"])["result_ref"]
    download = data_of(_request("GET", f"/v1/artifacts/{artifact_id}")[1])["download"]

    ok = _StubDownloadHandler(f"/download/artifacts/{artifact_id}?token={download['token']}")
    artifact_download.handle(ok, f"/download/artifacts/{artifact_id}", "GET")
    assert ok.status == 200
    assert dict(ok.headers)["Content-Type"] == "application/zip"
    assert "attachment" in dict(ok.headers)["Content-Disposition"]
    assert bytes(ok.body) == task_service.verify_artifact_download(artifact_id, download["token"])

    forged = _StubDownloadHandler(f"/download/artifacts/{artifact_id}?token=forged-token")
    artifact_download.handle(forged, f"/download/artifacts/{artifact_id}", "GET")
    assert forged.status == 403

    post = _StubDownloadHandler(f"/download/artifacts/{artifact_id}?token={download['token']}")
    artifact_download.handle(post, f"/download/artifacts/{artifact_id}", "POST")
    assert post.status == 405
