# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""``/v1`` 的产品会话接口与框架层 Release pin 核验（G5 第一批）。

覆盖设计《02-EDKE接口与执行上下文》§3.2 的 Session 语义：创建可带/不带 Release、
一次性补绑、不可改绑、关闭幂等留墓碑、迟到请求不复活；以及 ``release="required"``
接口的统一解析：缺失/异空间/失效/会话不一致全部 fail-closed，通过后处理函数拿到的
``request.release_id`` 是权威版本。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from dataswarm.knowledge.engine.release.store import _ensured_refs as release_ensured
from dataswarm.knowledge.engine.sessions.store import _ensured_refs as session_ensured
from dataswarm.knowledge.service.v1 import registry, router
from dataswarm.knowledge.service.v1.request import Principal
from dataswarm.knowledge.service.v1.router import route
from dataswarm.knowledge.service.v1.schema import Arr, Obj, Str
from tests.unit_tests.dataagent.fixtures.knowledge_fixture import WORKSPACE, prepare_metadata_db
from tests.unit_tests.knowledge_engine.v1.edke_helpers import call, call_on, data_of, isolated_router, unbind_release

ROOT = f"/v1/workspaces/{WORKSPACE}"
SESSIONS = f"{ROOT}/sessions"
PUBLISH = f"{ROOT}/releases:publish"

_KEY = {"Idempotency-Key": "test-key"}


@pytest.fixture()
def session_env(monkeypatch, tmp_path: Path):
    """临时元库 + 临时对象存储 + 工作空间桩（与 releases 用例同一环境契约）。"""
    from dataswarm.knowledge.engine.common import workspace_context

    db_path = prepare_metadata_db(monkeypatch, tmp_path)
    context = workspace_context.current_workspace()
    monkeypatch.setattr(workspace_context, "resolve", lambda workspace_id=None: context)
    monkeypatch.setattr(workspace_context, "set_current", lambda workspace_id=None: None)
    monkeypatch.setattr(workspace_context, "reset", lambda token: None)
    monkeypatch.setenv("JIUWENSWARM_RELEASE_OBJECT_DIR", str(tmp_path / "release-objects"))
    release_ensured.clear()
    session_ensured.clear()
    yield db_path
    release_ensured.clear()
    session_ensured.clear()


def _seed_term(db_path: Path) -> None:
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "INSERT INTO dw_ontology_terms (term_id,name,definition,synonyms,status,owner,source,tags,"
            "fingerprint,scope_json,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            ("term_1", "GMV", "成交总额", "[]", "active", "", "manual", "", "", "{}", "t0", "t0"),
        )


def _publish(db_path: Path, real=None) -> dict:
    _seed_term(db_path)
    if real is None:
        return data_of(call("POST", PUBLISH, body={}, headers=_KEY)[1])
    return data_of(call_on(real, "POST", PUBLISH, body={}, headers={"Idempotency-Key": "kp"})[1])


# ---------------------------------------------------------------------------
# Session 接口
# ---------------------------------------------------------------------------

def test_create_unbound_session(session_env) -> None:
    status, payload = call("POST", SESSIONS, body={"session_id": "sess_a"}, headers=_KEY)
    assert status == 201, payload
    view = data_of(payload)
    assert view["session_id"] == "sess_a"
    assert view["release_id"] is None
    assert view["status"] == "open"


def test_create_session_pinned_to_release(session_env) -> None:
    release = _publish(session_env)
    status, payload = call("POST", SESSIONS,
                           body={"session_id": "sess_a", "release_id": release["release_id"]},
                           headers=_KEY)
    assert status == 201, payload
    assert data_of(payload)["release_id"] == release["release_id"]


def test_create_is_semantically_idempotent(session_env) -> None:
    release = _publish(session_env)
    body = {"session_id": "sess_a", "release_id": release["release_id"]}
    first = data_of(call("POST", SESSIONS, body=body, headers=_KEY)[1])
    status, payload = call("POST", SESSIONS, body=body, headers={"Idempotency-Key": "k2"})
    assert status == 200
    assert data_of(payload)["created_at"] == first["created_at"]


def test_rebinding_to_another_release_is_rejected(session_env) -> None:
    release = _publish(session_env)
    with sqlite3.connect(session_env) as conn:
        conn.execute("INSERT INTO dw_ontology_terms (term_id,name,definition,synonyms,status,owner,source,"
                     "tags,fingerprint,scope_json,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                     ("term_2", "净收入", "口径二", "[]", "active", "", "manual", "", "", "{}", "t1", "t1"))
    second = data_of(call("POST", PUBLISH, body={}, headers={"Idempotency-Key": "kp2"})[1])
    call("POST", SESSIONS, body={"session_id": "sess_a", "release_id": release["release_id"]}, headers=_KEY)
    status, payload = call("POST", SESSIONS, body={"session_id": "sess_a", "release_id": second["release_id"]},
                           headers={"Idempotency-Key": "k2"})
    assert status == 409
    assert payload["error"]["code"] == "RELEASE_BINDING_MISMATCH"


def test_unbound_session_binds_exactly_once(session_env) -> None:
    release = _publish(session_env)
    call("POST", SESSIONS, body={"session_id": "sess_a"}, headers=_KEY)
    status, payload = call("POST", SESSIONS, body={"session_id": "sess_a", "release_id": release["release_id"]},
                           headers={"Idempotency-Key": "k2"})
    assert status == 200
    assert data_of(payload)["release_id"] == release["release_id"]
    # 已绑定后不能借「补绑」改绑
    with sqlite3.connect(session_env) as conn:
        conn.execute("INSERT INTO dw_ontology_terms (term_id,name,definition,synonyms,status,owner,source,"
                     "tags,fingerprint,scope_json,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                     ("term_3", "留存", "口径三", "[]", "active", "", "manual", "", "", "{}", "t2", "t2"))
    other = data_of(call("POST", PUBLISH, body={}, headers={"Idempotency-Key": "kp3"})[1])
    status, payload = call("POST", SESSIONS, body={"session_id": "sess_a", "release_id": other["release_id"]},
                           headers={"Idempotency-Key": "k3"})
    assert status == 409
    assert payload["error"]["code"] == "RELEASE_BINDING_MISMATCH"


def test_closed_session_is_a_tombstone(session_env) -> None:
    release = _publish(session_env)
    call("POST", SESSIONS, body={"session_id": "sess_a", "release_id": release["release_id"]}, headers=_KEY)
    status, payload = call("POST", f"{SESSIONS}/sess_a:close", body={}, headers={"Idempotency-Key": "kc"})
    assert status == 200 and data_of(payload)["status"] == "closed"
    # 关闭幂等
    status, payload = call("POST", f"{SESSIONS}/sess_a:close", body={}, headers={"Idempotency-Key": "kc2"})
    assert status == 200 and data_of(payload)["status"] == "closed"
    # 墓碑不复活、不重绑
    status, payload = call("POST", SESSIONS, body={"session_id": "sess_a"}, headers={"Idempotency-Key": "k3"})
    assert status == 409 and payload["error"]["code"] == "SESSION_CLOSED"
    view = data_of(call("GET", f"{SESSIONS}/sess_a")[1])
    assert view["status"] == "closed" and view["closed_at"]


def test_create_rejects_unknown_or_invalid_release(session_env) -> None:
    status, payload = call("POST", SESSIONS, body={"session_id": "sess_a", "release_id": "rel_none"},
                           headers={"Idempotency-Key": "k-unknown"})
    assert status == 404 and payload["error"]["code"] == "RELEASE_NOT_FOUND"

    release = _publish(session_env)

    unbind_release(release["release_id"], "测试失效")
    status, payload = call("POST", SESSIONS, body={"session_id": "sess_a", "release_id": release["release_id"]},
                           headers={"Idempotency-Key": "k-invalid"})
    assert status == 409 and payload["error"]["code"] == "RELEASE_BINDING_UNAVAILABLE"


def test_get_missing_session(session_env) -> None:
    status, payload = call("GET", f"{SESSIONS}/sess_ghost")
    assert status == 404 and payload["error"]["code"] == "SESSION_NOT_FOUND"


def test_session_management_needs_capability(session_env) -> None:
    consumer = Principal("consumer", capabilities=frozenset({"session:read"}))
    registry.load()
    status, payload = call_on(registry.ROUTER, "POST", SESSIONS, body={"session_id": "sess_a"},
                              headers=_KEY, principal=consumer)
    assert status == 403 and payload["error"]["code"] == "ACCESS_DENIED"


# ---------------------------------------------------------------------------
# 框架层：release="required" 的统一解析
# ---------------------------------------------------------------------------

@pytest.fixture()
def pinned_api(monkeypatch, tmp_path, session_env):
    """带两个 release 必需接口的空路由：GET 版（query）与 POST 版（body）。

    同时交出隔离前的真实路由：隔离期间全局 ``call`` 会打到空路由，业务准备
    （发布/建会话）必须显式走真实路由。
    """
    registry.load()
    real = router.ROUTER
    seen: list[dict] = []
    with isolated_router() as fresh:

        @route("GET", "/v1/workspaces/{workspace_id}/facts", operation_id="listFacts", summary="facts",
               scope="workspace", release="required",
               query={"release_id": Str(default="", description="查询参数形态的版本参数"),
                      "session_id": Str(default="")},
               response=Obj({"workspace_id": Str(), "release_id": Str(), "facts": Arr(Str())}))
        def list_facts(req) -> dict:
            seen.append({"release_id": req.release_id, "session_id": req.params.get("session_id", "")})
            return {"facts": ["x"], "release_id": req.release_id}

        @route("POST", "/v1/workspaces/{workspace_id}/facts:search", operation_id="searchFacts",
               summary="search", scope="workspace", release="required", side_effects=False,
               body=Obj({"release_id": Str(required=True), "session_id": Str(default=""),
                         "query": Str(default="")}, additional=False),
               response=Obj({"workspace_id": Str(), "release_id": Str(), "hits": Arr(Str())}))
        def search_facts(req) -> dict:
            seen.append({"release_id": req.release_id, "session_id": req.body.get("session_id", "")})
            return {"hits": ["y"]}

        yield fresh, seen, real


def test_release_required_rejects_missing_release_id(pinned_api) -> None:
    fresh, seen, _real = pinned_api
    status, payload = call_on(fresh, "GET", f"{ROOT}/facts")
    assert status == 400 and payload["error"]["code"] == "RELEASE_REQUIRED"
    assert seen == []


def test_release_required_rejects_unknown_or_invalid(pinned_api, session_env) -> None:
    fresh, seen, real = pinned_api
    status, payload = call_on(fresh, "GET", f"{ROOT}/facts?release_id=rel_none")
    assert status == 404 and payload["error"]["code"] == "RELEASE_NOT_FOUND"

    release = _publish(session_env, real)

    unbind_release(release["release_id"], "测试失效")
    status, payload = call_on(fresh, "GET", f"{ROOT}/facts?release_id={release['release_id']}")
    assert status == 409 and payload["error"]["code"] == "RELEASE_BINDING_UNAVAILABLE"
    assert seen == []


def test_release_required_passes_and_fills_request_context(pinned_api, session_env) -> None:
    fresh, seen, real = pinned_api
    release = _publish(session_env, real)
    status, payload = call_on(fresh, "GET", f"{ROOT}/facts?release_id={release['release_id']}")
    assert status == 200
    assert data_of(payload)["release_id"] == release["release_id"]
    assert seen == [{"release_id": release["release_id"], "session_id": ""}]

    status, payload = call_on(fresh, "POST", f"{ROOT}/facts:search",
                              {"release_id": release["release_id"], "query": "q"})
    assert status == 200
    assert seen[-1]["release_id"] == release["release_id"]


def test_release_required_checks_session_pin(pinned_api, session_env) -> None:
    fresh, seen, real = pinned_api
    release = _publish(session_env, real)
    release_id = release["release_id"]
    # 未绑定会话：不能消费知识
    call_on(real, "POST", SESSIONS, body={"session_id": "sess_u"}, headers={"Idempotency-Key": "k1"})
    status, payload = call_on(fresh, "GET", f"{ROOT}/facts?release_id={release_id}&session_id=sess_u")
    assert status == 409 and payload["error"]["code"] == "SESSION_RELEASE_UNBOUND"
    # 绑定一致：通过
    call_on(real, "POST", SESSIONS, body={"session_id": "sess_b", "release_id": release_id},
            headers={"Idempotency-Key": "k2"})
    status, payload = call_on(fresh, "GET", f"{ROOT}/facts?release_id={release_id}&session_id=sess_b")
    assert status == 200
    # 版本不一致：拒绝
    with sqlite3.connect(session_env) as conn:
        conn.execute("INSERT INTO dw_ontology_terms (term_id,name,definition,synonyms,status,owner,source,"
                     "tags,fingerprint,scope_json,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                     ("term_9", "口径九", "九", "[]", "active", "", "manual", "", "", "{}", "t9", "t9"))
    other = data_of(call_on(real, "POST", PUBLISH, body={}, headers={"Idempotency-Key": "kp9"})[1])
    status, payload = call_on(fresh, "GET",
                              f"{ROOT}/facts?release_id={other['release_id']}&session_id=sess_b")
    assert status == 409 and payload["error"]["code"] == "RELEASE_BINDING_MISMATCH"
    # 关闭后的会话：迟到请求拒绝
    call_on(real, "POST", f"{SESSIONS}/sess_b:close", body={}, headers={"Idempotency-Key": "kclose"})
    status, payload = call_on(fresh, "GET", f"{ROOT}/facts?release_id={release_id}&session_id=sess_b")
    assert status == 409 and payload["error"]["code"] == "SESSION_CLOSED"
    # 不存在的会话
    status, payload = call_on(fresh, "GET", f"{ROOT}/facts?release_id={release_id}&session_id=sess_ghost")
    assert status == 404 and payload["error"]["code"] == "SESSION_NOT_FOUND"
    # 只有 pin 一致的那一次执行了处理函数
    assert seen == [{"release_id": release_id, "session_id": "sess_b"}]


def test_release_operations_declare_release_id(session_env) -> None:
    """契约：声明了 release 的接口必须自己声明 release_id 参数（GET 在 query，写在 body）。

    ``optional`` 的接口上它不能是必填：无版本的活读请求要能通过参数校验、到达 pin 解析，
    由实例开关决定放行还是拒绝。
    """
    registry.load()
    problems = []
    optional = []
    for operation in router.ROUTER.operations():
        if not operation.release:
            continue
        in_query = "release_id" in operation.query
        body_props = getattr(operation.body, "properties", {}) if operation.body is not None else {}
        in_body = "release_id" in body_props
        if not (in_query or in_body):
            problems.append((operation.operation_id, "release_id not declared"))
            continue
        if operation.release == "optional":
            optional.append(operation.operation_id)
            field = operation.query["release_id"] if in_query else body_props["release_id"]
            if field.required:
                problems.append((operation.operation_id, "release_id must not be required"))
    assert not problems, problems
    assert optional
