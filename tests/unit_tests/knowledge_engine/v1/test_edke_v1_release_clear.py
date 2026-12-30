# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""``/v1`` 的清空生效版本接口（F_44）。

清空删除 active 指针行（无行 = 从未设置的初态），之后新开的会话不再默认绑定、
未绑定的会话按 Working Copy 活读。企业实例（``DATASWARM_REQUIRE_RELEASE``）
三处拒绝：清空本身、无版本的活读消费、未绑定的分析启动（最后一条见
``test_analysis_release_pin``）。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from dataswarm.knowledge.engine.release.store import _ensured_refs
from tests.unit_tests.dataagent.fixtures.knowledge_fixture import WORKSPACE, prepare_metadata_db
from tests.unit_tests.knowledge_engine.v1.edke_helpers import call, data_of

ROOT = f"/v1/workspaces/{WORKSPACE}"
PUBLISH = f"{ROOT}/releases:publish"
CLEAR = f"{ROOT}/releases/active:clear"
WORKING_COPY = f"{ROOT}/working-copy"

_KEY = {"Idempotency-Key": "clear-key"}


@pytest.fixture()
def release_env(monkeypatch, tmp_path: Path):
    """临时元库 + 临时对象存储 + 工作空间桩（与 releases 用例同环境契约）。"""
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


def _rows(db_path: Path, sql: str, params: tuple = ()) -> list[tuple]:
    with sqlite3.connect(db_path) as conn:
        return list(conn.execute(sql, params).fetchall())


def test_clear_empties_the_active_pointer(release_env) -> None:
    _seed_term(release_env, "term_1", "GMV")
    published = data_of(call("POST", PUBLISH, body={}, headers=_KEY)[1])
    assert data_of(call("GET", WORKING_COPY)[1])["active_release_id"] == published["release_id"]
    status, payload = call("POST", CLEAR, body={}, headers=_KEY)
    assert status == 200, payload
    assert data_of(payload) == {"workspace_id": WORKSPACE, "active_release_id": None}
    # 指针行删除（无行 = 从未设置的初态），版本台账不动
    assert _rows(release_env, "SELECT COUNT(*) FROM dw_workspace_release_state") == [(0,)]
    assert _rows(release_env, "SELECT COUNT(*) FROM dw_workspace_releases") == [(1,)]
    assert data_of(call("GET", WORKING_COPY)[1])["active_release_id"] is None


def test_clear_is_idempotent_and_requires_a_key(release_env) -> None:
    _seed_term(release_env, "term_1", "GMV")
    data_of(call("POST", PUBLISH, body={}, headers=_KEY)[1])
    # 缺幂等键拒绝（有副作用的写）
    assert call("POST", CLEAR, body={})[0] == 400
    # 清空已空的指针同样成功
    for key in ("clear-1", "clear-2"):
        status, payload = call("POST", CLEAR, body={}, headers={"Idempotency-Key": key})
        assert status == 200, payload
        assert data_of(payload)["active_release_id"] is None


def test_clear_rejected_when_instance_requires_release(release_env, monkeypatch) -> None:
    _seed_term(release_env, "term_1", "GMV")
    published = data_of(call("POST", PUBLISH, body={}, headers=_KEY)[1])
    monkeypatch.setenv("DATASWARM_REQUIRE_RELEASE", "1")
    # 企业实例：会话必须固定版本，不能把生效版本清空
    status, payload = call("POST", CLEAR, body={}, headers=_KEY)
    assert status == 403, payload
    assert payload["error"]["code"] == "RELEASE_REQUIRED_STRICT"
    # 被拒绝时指针保持原值：企业实例始终有一个生效版本，新会话必然绑定
    assert data_of(call("GET", WORKING_COPY)[1])["active_release_id"] == published["release_id"]


def test_optional_consumption_follows_the_switch(release_env, monkeypatch) -> None:
    """可活读消费接口：无版本请求按实例开关放行或拒绝（F_44，D3/D5）。"""
    _seed_term(release_env, "term_1", "GMV")
    published = data_of(call("POST", PUBLISH, body={}, headers=_KEY)[1])
    resolve = f"{ROOT}/glossary:resolve?release_id={published['release_id']}&q=GMV"
    live = f"{ROOT}/glossary:resolve?q=GMV"
    # 个人实例（默认）：固定版本照常；无版本按 Working Copy 活读
    assert call("GET", resolve)[0] == 200
    status, payload = call("GET", live)
    assert status == 200, payload
    assert data_of(payload)["query"] == "GMV"
    # 企业实例：携带版本照常，无版本的活读被拒绝
    monkeypatch.setenv("DATASWARM_REQUIRE_RELEASE", "true")
    assert call("GET", resolve)[0] == 200
    status, payload = call("GET", live)
    assert (status, payload["error"]["code"]) == (403, "RELEASE_REQUIRED_STRICT")


def test_clear_requires_capability(release_env) -> None:
    from dataswarm.knowledge.service.v1.request import Principal

    _seed_term(release_env, "term_1", "GMV")
    data_of(call("POST", PUBLISH, body={}, headers=_KEY)[1])
    consumer = Principal("consumer", capabilities=frozenset({"release:read"}))
    from tests.unit_tests.knowledge_engine.v1.test_edke_v1_releases import call_on_router

    status, payload = call_on_router("POST", CLEAR, body={}, headers=_KEY, principal=consumer)
    assert status == 403, payload
    assert payload["error"]["code"] == "ACCESS_DENIED"
    assert _rows(release_env, "SELECT COUNT(*) FROM dw_workspace_release_state") == [(1,)]