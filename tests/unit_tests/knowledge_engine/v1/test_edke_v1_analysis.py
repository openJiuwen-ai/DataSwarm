# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""/v1 的分析接口：任务协议的各个动作，以及只接受本机实例令牌的宿主会话操作。

请求对象直接交给路由分发（见 edke_helpers），分析账本用临时元库真实运行；只有「账本抛出某种异常时
接口怎么回答」这类用例替身 ``runtime_api.handle``。客户端用例起一个进程内的桩服务，只记录请求。
"""

from __future__ import annotations

import ast
import http.server
import inspect
import json
import textwrap
import threading
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from dataswarm.knowledge.client import analysis_client
from dataswarm.knowledge.client.analysis_client import TOKEN_HEADER, AnalysisClient
from dataswarm.knowledge.engine.analysis import runtime_api
from dataswarm.knowledge.engine.analysis.session_runtime import AnalysisSession
from dataswarm.knowledge.engine.common import workspace_context
from dataswarm.knowledge.service import analysis_session
from dataswarm.knowledge.service.v1 import openapi, registry
from dataswarm.knowledge.service.v1.domains import analysis as routes  # 显式导入：登记分析接口
from dataswarm.knowledge.service.v1.router import Operation
from tests.unit_tests.knowledge_engine.v1.edke_helpers import call, data_of, instance_token

_LIMIT = 16 * 1024 * 1024
_ROOT = "/v1/workspaces/{workspace_id}"
_BASE = "/v1/workspaces/ws"
_HOST_OPERATIONS = {
    "begin", "invoke", "worker-step", "worker-closing", "worker-results", "view", "reserve-model", "settle-model",
    "budget-report", "delivery-check", "delivery-complete", "delivery-result", "current-answer",
}


@pytest.fixture
def workspaces(monkeypatch, tmp_path):
    """账本能用的最小环境：一个临时元库，以及共用它的两个工作空间。"""
    meta = f"sqlite://{tmp_path / 'meta.db'}"
    contexts = {name: SimpleNamespace(workspace_id=name, metadata_db_ref=meta, business_db_ref="duckdb://test")
                for name in ("ws", "other")}
    monkeypatch.setattr(workspace_context, "resolve", lambda workspace_id=None: contexts[workspace_id or "ws"])
    monkeypatch.setenv("JIUWENSWARM_DEPLOY_SCHEMA_DIR", str(Path(__file__).resolve().parents[4] / "deploy/schema"))
    return contexts


def _session() -> str:
    """取一个新的宿主会话编号：会话的执行归属在进程里一直存在，用例之间不能共用。"""
    return f"chat-{uuid4().hex[:10]}"


def _host(method: str, path: str, body=None, *, token: str | None = None, loopback: bool = True):
    """按宿主的方式调用宿主专属操作：来自本机回环地址，并带实例令牌。"""
    headers = {} if token is None else {TOKEN_HEADER: token}
    return call(method, path, body, headers, client_address="127.0.0.1" if loopback else "10.0.0.8")


def _start(question: str = "比较各地区订单金额", session_id: str = "") -> dict:
    status, payload = call("POST", f"{_BASE}/analyses", {"question_raw": question, "session_id": session_id})
    assert status == 200, payload
    return data_of(payload)


def _operations() -> dict[str, Operation]:
    return {op.operation_id: op for op in registry.load().operations() if op.tags == ("analyses",)}


# ---------------------------------------------------------------------------
# 登记与账本协议一致
# ---------------------------------------------------------------------------


def _runtime_tables() -> tuple[dict[str, set[str]], dict[str, set[str]]]:
    """从 ``runtime_api.handle`` 的源码里取出它自己的 allowed / required 两张表。"""
    tree = ast.parse(inspect.getsource(runtime_api.handle))
    tables = {
        node.targets[0].id: ast.literal_eval(node.value)
        for node in ast.walk(tree)
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name)
        and node.targets[0].id in {"allowed", "required"}
    }
    return tables["allowed"], tables["required"]


def test_every_tool_payload_parameter_has_a_declared_type():
    from dataswarm.knowledge.engine.analysis.tool_schema import payload_schema

    typed = set(routes._OBJECT_KEYS + routes._LIST_KEYS + routes._BOOL_KEYS + routes._STRING_KEYS)
    typed |= {"source_ids", "limits", "task_ids"}  # 数组、对象、布尔、字符串之外单独声明形状的键
    # 没有显式类型的键会按「任意值」说明；这里提醒把它的类型补进域模块
    assert set(payload_schema()["properties"]) <= typed
    assert all(routes._payload_type(key) != "any" for key in payload_schema()["properties"])
    assert set(routes._payload_fields()) == set(payload_schema()["properties"]) | {"analysis_effort", "limits"}


def test_declared_parameters_follow_the_ledger_protocol():
    allowed, required = _runtime_tables()
    assert set(routes.ACTIONS) == set(routes.ACTION_FIELDS) == set(allowed)
    for action, fields in routes.ACTION_FIELDS.items():
        # review-core 的 task_ids、answer 可以放在顶层，账本会把它们并入 core_review
        flat = {"task_ids", "answer"} if action == "review-core" else set()
        assert set(fields) == (allowed[action] | flat) - {"analysis_id"}, action
        needed = required[action] - {"analysis_id"}
        if action == "review-core":  # core_review 也可以用顶层的 task_ids、answer 代替
            needed -= {"core_review"}
        assert {key for key, is_required in fields.items() if is_required} == needed, action


def test_invoke_declares_the_host_fields_that_each_action_reads():
    body = _operations()["invokeAnalysisAction"].body
    common = {"action", "payload", "analysis_id"}
    assert body.discriminator == "action" and set(body.variants) == set(routes.ACTIONS)
    assert set(body.variants["start"].properties) == common | {
        "analysis_effort", "initial_usage", "skill_loaded", "skill_available", "source_text"}
    assert set(body.variants["status"].properties) == common
    for action in ("submit-plan", "dispatch", "fetch-step", "fetch-run"):
        assert set(body.variants[action].properties) == common | {"plugin"}
    # 声明的宿主字段都是会话路径真的从请求体读取的，没有凭空多出来的
    declared = set().union(*(set(variant.properties) for variant in body.variants.values())) - common - {"action"}
    read = set()
    for function in (analysis_session._handle, AnalysisSession.invoke):
        tree = ast.parse(textwrap.dedent(inspect.getsource(function)))
        read |= {node.args[0].value for node in ast.walk(tree)
                 if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                 and isinstance(node.func.value, ast.Name) and node.func.value.id == "body"
                 and node.func.attr == "get" and node.args and isinstance(node.args[0], ast.Constant)}
    assert declared <= read


def test_host_operations_accept_only_this_machine_with_the_instance_token():
    document = openapi.build_document(registry.load())
    sessions = [op for op in _operations().values() if "{session_id}" in op.path]
    assert {op.path.rsplit(":", 1)[1] for op in sessions} == _HOST_OPERATIONS
    for op in sessions:
        assert op.method == "POST" and op.security == "instance" and op.max_body_bytes == _LIMIT, op.operation_id
        assert op.legacy == ("POST /internal/analysis/session",)
        operation = document["paths"][op.path]["post"]
        assert operation["security"] == [{"instanceToken": []}]
        assert "AUTHENTICATION_FAILED" in operation["responses"]["401"]["description"]


def test_analysis_actions_are_bounded_and_need_no_idempotency_key():
    actions = [op for op in _operations().values() if "{session_id}" not in op.path]
    assert len(actions) == 14
    for op in actions:
        assert op.security == "local" and not op.side_effects, op.operation_id
        if op.body is not None:
            assert op.max_body_bytes == _LIMIT, op.operation_id
    document = openapi.build_document(registry.load())
    assert document["paths"][_ROOT + "/analyses"]["post"]["x-idempotency"] == "none"


def test_every_old_analysis_route_is_replaced_or_retired():
    replaced = {(row["legacy_method"], row["legacy_path"])
                for row in openapi.legacy_mapping(registry.load()) if "analysis" in row["legacy_path"]}
    assert replaced == {
        ("POST", "/api/dataagent/analysis/runtime"), ("GET", "/api/dataagent/analysis/sessions"),
        ("GET", "/api/dataagent/analysis/sessions/{id}"), ("POST", "/internal/analysis/session"),
    }


# ---------------------------------------------------------------------------
# 任务协议：模型或命令行调用的动作
# ---------------------------------------------------------------------------


def test_an_analysis_is_started_listed_and_read(workspaces):
    started = _start(session_id="trace-me")
    aid = started["analysis_id"]
    assert started["workspace_id"] == "ws" and started["status"] == "running"

    status, payload = call("GET", f"{_BASE}/analyses/{aid}")
    assert status == 200
    # 读取单个分析时 data 就是任务与上下文本身，与旧接口的输出形状相同
    trace = data_of(payload)
    assert trace["analysis_id"] == aid and trace["workspace_id"] == "ws"
    assert trace["tasks"] == {} and trace["question"] == "比较各地区订单金额"

    status, payload = call("GET", f"{_BASE}/analyses?session_id=trace-me")
    assert status == 200
    page = data_of(payload)
    assert [item["analysis_id"] for item in page["items"]] == [aid] and page["next_page_token"] == ""
    assert page["items"][0]["tasks"] == {}  # 按会话列出时带任务明细

    status, payload = call("GET", f"{_BASE}/analyses")
    assert [item["analysis_id"] for item in data_of(payload)["items"]] == [aid]
    assert "tasks" not in data_of(payload)["items"][0]  # 不按会话列出时是摘要

    status, payload = call("GET", f"{_BASE}/analyses?session_id=nobody")
    assert status == 200 and data_of(payload)["items"] == []


def test_reading_a_missing_analysis_is_not_found(workspaces):
    status, payload = call("GET", f"{_BASE}/analyses/analysis-missing")
    assert status == 404
    assert payload["error"]["code"] == "ANALYSIS_NOT_FOUND"
    assert payload["error"]["message"] == "analysis not found in current workspace"


def test_the_interface_checks_what_the_ledger_cannot_explain(workspaces, monkeypatch):
    monkeypatch.setattr(runtime_api, "handle", lambda *_a, **_k: pytest.fail("shape errors must not reach the ledger"))
    for method, path, body in [
        ("POST", f"{_BASE}/analyses", ["not", "an object"]),
        ("POST", f"{_BASE}/analyses/a1:finish", "not an object"),
        ("POST", f"{_BASE}/analyses/a1:finish", {"analysis_id": 7}),
    ]:
        status, payload = call(method, path, body)
        assert status == 422 and payload["error"]["code"] == "VALIDATION_FAILED", (path, payload)
    status, payload = call("GET", f"{_BASE}/analyses?limit=5")
    assert status == 422 and payload["error"]["code"] == "VALIDATION_FAILED"


def test_action_parameters_reach_the_ledger_for_it_to_judge(workspaces, monkeypatch):
    seen = []
    monkeypatch.setattr(runtime_api, "handle", lambda action, body: seen.append((action, body)) or {"ok": True})
    call("POST", f"{_BASE}/analyses", {"question_raw": "比较金额", "intent": {}})  # intent 要等公共语义返回后提交
    call("POST", f"{_BASE}/analyses", {"analysis_effort": None, "limits": None})  # 缺 question_raw
    call("POST", f"{_BASE}/analyses/a1:dispatch", {"tasks": [{"task_id": "t1"}], "include_optional": "yes"})
    call("POST", f"{_BASE}/analyses/a1:context", {"attempt_id": "x", "source_ids": "src"})
    call("POST", f"{_BASE}/analyses/a1:review-core", {"task_ids": ["t1"], "answer": "首轮答案"})
    call("POST", f"{_BASE}/analyses/a1:compute-results", {"attempt_id": "p1", "proposal": {"tool": "list_files"}})
    call("POST", f"{_BASE}/analyses/a1:step", {"attempt_id": "x", "task_id": "t1", "lease": "L", "proposal": None})
    # 模型填错的、填成 null 的、多出来的参数都原样到达账本，由它给模型逐项回答；接口层不比工具更严
    assert seen == [
        ("start", {"question_raw": "比较金额", "intent": {}}),
        ("start", {"analysis_effort": None, "limits": None}),
        ("dispatch", {"analysis_id": "a1", "tasks": [{"task_id": "t1"}], "include_optional": "yes"}),
        ("context", {"analysis_id": "a1", "attempt_id": "x", "source_ids": "src"}),
        ("review-core", {"analysis_id": "a1", "task_ids": ["t1"], "answer": "首轮答案"}),
        ("compute-results", {"analysis_id": "a1", "attempt_id": "p1", "proposal": {"tool": "list_files"}}),
        ("fetch-step", {"analysis_id": "a1", "attempt_id": "x", "task_id": "t1", "lease": "L", "proposal": None}),
    ]


def test_the_analysis_id_in_the_body_must_agree_with_the_path(workspaces, monkeypatch):
    seen = []
    monkeypatch.setattr(runtime_api, "handle", lambda action, body: seen.append((action, body)) or {"ok": True})
    status, payload = call("POST", f"{_BASE}/analyses/a1:finish", {"summary": "结论", "analysis_id": "a2"})
    assert status == 422
    assert payload["error"]["details"]["fields"][0]["name"] == "body.analysis_id"
    assert seen == []

    status, payload = call("POST", f"{_BASE}/analyses/a1:finish", {"summary": "结论", "analysis_id": "a1"})
    assert status == 200 and data_of(payload) == {"ok": True, "workspace_id": "ws"}
    status, payload = call("POST", f"{_BASE}/analyses/a1:finish", {})
    assert status == 200
    assert seen == [("finish", {"analysis_id": "a1", "summary": "结论"}), ("finish", {"analysis_id": "a1"})]


def test_ledger_failures_keep_their_status_and_message(workspaces, monkeypatch):
    path = f"{_BASE}/analyses/a1:finish"
    cases = [
        (PermissionError("orders.phone 是敏感列"), 403, "ACCESS_DENIED", "orders.phone 是敏感列"),
        (ValueError("missing action fields: lease"), 400, "BAD_REQUEST", "missing action fields: lease"),
        (KeyError("lease"), 400, "BAD_REQUEST", "缺少必填字段：'lease'"),
        (TypeError("proposal must be an object"), 400, "BAD_REQUEST", "proposal must be an object"),
        (workspace_context.WorkspaceContextRequired(["ws", "other"]), 400, "WORKSPACE_CONTEXT_REQUIRED", None),
        (RuntimeError("api_key=sk-abcdef123456"), 500, "INTERNAL_ERROR", "处理请求时出错，详情见引擎日志"),
    ]
    for error, status, code, message in cases:
        def failing(_action, _body, error=error):
            raise error

        monkeypatch.setattr(runtime_api, "handle", failing)
        status_, payload = call("POST", path, {})
        error_ = payload["error"]
        assert status_ == status and error_["code"] == code and error_["retryable"] is False, payload
        # 4xx 保留账本的原话（调用方据此修正请求）；内部错误的细节不外泄
        assert error_["message"] == (str(error) if message is None else message)
    assert "sk-abcdef123456" not in json.dumps(payload)


def test_the_ledger_keeps_its_own_messages_for_the_model(workspaces):
    aid = _start()["analysis_id"]
    status, payload = call("POST", f"{_BASE}/analyses/{aid}:finish", {"prepare_report": False})
    assert status == 400 and payload["error"]["code"] == "BAD_REQUEST"
    assert payload["error"]["message"] == (
        "unsupported action fields: prepare_report; finish accepts only: analysis_id, report_spec, summary")
    status, payload = call("POST", f"{_BASE}/analyses/{aid}:fetch-prepare", {"task_id": "t1", "lease": "L"})
    assert status == 400 and payload["error"]["code"] == "BAD_REQUEST"
    # 缺的编号从哪里来：这句话是写给模型看的
    assert payload["error"]["message"].startswith("missing action fields: attempt_id")
    assert "attempt_id 由 dispatch 或 fetch-prepare 返回，直接用返回值，不要自造" in payload["error"]["message"]
    status, payload = call("POST", f"{_BASE}/analyses/{aid}:dispatch", {})
    assert status == 400 and payload["error"]["code"] == "BAD_REQUEST"
    assert payload["error"]["message"] == "先submit-plan提交首次intent和计划，再dispatch"
    status, payload = call("POST", f"{_BASE}/analyses/{aid}:run", {"task_id": "t1", "lease": "L"})
    assert data_of(payload)["reason"] == "analysis_worker_unavailable"


def test_retired_execution_endpoints_are_gone(workspaces, monkeypatch):
    monkeypatch.setattr(runtime_api, "handle", lambda *_a, **_k: pytest.fail("retired endpoints must not run"))
    # /analyses/{编号} 这个形状现在只用于读取（取代 action=status），所以 POST 它是「方法不支持」
    for name in ("execute", "compile", "plan", "probe", "check-join", "efforts", "a1:status"):
        status, payload = call("POST", f"{_BASE}/analyses/{name}", {"sql": "select 1"})
        assert status == 405 and payload["error"]["code"] == "METHOD_NOT_ALLOWED", name


# ---------------------------------------------------------------------------
# 宿主专属的会话操作
# ---------------------------------------------------------------------------


def test_host_operations_need_a_loopback_caller_and_the_instance_token(workspaces):
    path = f"{_BASE}/analysis-sessions/{_session()}:begin"
    status, payload = _host("POST", path, {}, token=instance_token(), loopback=False)
    assert status == 403 and payload["error"]["code"] == "ACCESS_DENIED"
    status, payload = _host("POST", path, {})
    assert status == 401 and payload["error"]["code"] == "AUTHENTICATION_FAILED"
    status, payload = _host("POST", path, {}, token="not-the-instance-token")
    assert status == 401 and payload["error"]["code"] == "AUTHENTICATION_FAILED"
    status, payload = _host("POST", path, {}, token=instance_token())
    assert status == 200 and data_of(payload) == {"analysis_id": "", "workspace_id": "ws"}


def test_invoke_passes_the_host_fields_of_the_start_action_to_the_session(workspaces):
    session = _session()
    path = f"{_BASE}/analysis-sessions/{session}:invoke"
    start = {"action": "start", "payload": {"question_raw": "比较各地区订单金额"}, "skill_loaded": True}
    status, payload = _host("POST", path, start, token=instance_token())
    assert status == 200
    # 技能不可用是账本给模型看的回执，不是接口错误
    assert data_of(payload)["receipt"]["reason"] == "ENTRY_CAPABILITY_UNSUPPORTED"

    status, payload = _host("POST", path, {**start, "skill_available": True, "analysis_effort": "deep",
                                           "initial_usage": {"model_calls": 2, "model_tokens": 30}}, token=instance_token())
    assert status == 200
    started = data_of(payload)
    aid = started["analysis_id"]
    assert started["receipt"]["analysis_effort"] == "deep" and started["workspace_id"] == "ws"

    status, payload = call("GET", f"{_BASE}/analyses/{aid}")
    assert status == 200
    assert data_of(payload)["analysis_effort"] == "deep"  # 会话强度由宿主字段带进来

    status, payload = _host("POST", path.replace(":invoke", ":view"), {"analysis_id": aid}, token=instance_token())
    assert status == 200 and data_of(payload)["state"]["status"] == "running"


def test_a_mistyped_payload_gets_the_ledger_receipt_not_an_interface_error(workspaces):
    # 宿主 rail 把接口层的拒绝转述成「知识服务不可用」；账本的回执才告诉模型错在哪、接下来怎么做
    session = _session()
    aid = _start(session_id=session)["analysis_id"]
    base = f"{_BASE}/analysis-sessions/{session}"
    token = instance_token()
    status, result = _host("POST", f"{base}:begin", {}, token=token)  # 宿主先接上这个会话名下正在运行的分析
    assert data_of(result)["analysis_id"] == aid

    status, result = _host("POST", f"{base}:invoke", {"action": "finish", "payload": {
        "analysis_id": aid, "prepare_report": False}}, token=token)
    assert status == 200, result
    assert data_of(result)["receipt"] == {
        "ok": False, "error": "ValueError", "action": "finish",
        "detail": "unsupported action fields: prepare_report; finish accepts only: analysis_id, report_spec, summary",
        "next_action": "根据detail修正当前动作的具体参数；保留已成功任务和证据，不能猜造对象或重新开始分析。",
    }
    # 类型不对的参数同样到达账本：计划没被接受，账本说明怎么重提；先撞上账本的哪条规则由分析当时的进度决定
    status, result = _host("POST", f"{base}:invoke", {"action": "submit-plan", "payload": {
        "analysis_id": aid, "tasks": "x"}}, token=token)
    receipt = data_of(result)["receipt"]
    assert status == 200 and receipt["ok"] is False and receipt["status"] == "revise_plan"
    assert receipt["next_action"] == "修正草案后submit-plan重提；本次未创建任务或消耗执行轮次"

    # 会话还没有接上分析时，同样是账本在回答
    status, result = _host("POST", f"{_BASE}/analysis-sessions/{_session()}:invoke",
                           {"action": "dispatch", "payload": {}}, token=token)
    assert data_of(result)["receipt"]["detail"] == "分析不属于当前运行会话"


def test_invoke_rejects_host_fields_that_the_action_does_not_read(workspaces):
    path = f"{_BASE}/analysis-sessions/{_session()}:invoke"
    token = instance_token()
    cases = [
        ({"action": "context", "payload": {"attempt_id": "x"}, "skill_loaded": True}, "body.skill_loaded"),
        ({"action": "context", "payload": {"attempt_id": "x"}, "plugin": True}, "body.plugin"),
        ({"action": "restart", "payload": {}}, "body.action"),
        ({"payload": {"question_raw": "q"}}, "body.action"),
    ]
    for body, field in cases:
        status, payload = _host("POST", path, body, token=token)
        assert status == 422 and payload["error"]["code"] == "VALIDATION_FAILED", body
        assert payload["error"]["details"]["fields"][0]["name"] == field


def test_the_ledger_explains_to_the_model_why_it_cannot_choose_the_effort(workspaces):
    path = f"{_BASE}/analysis-sessions/{_session()}:invoke"
    body = {"action": "start", "skill_loaded": True, "skill_available": True,
            "payload": {"question_raw": "比较各地区订单金额", "analysis_effort": "deep"}}
    status, payload = _host("POST", path, body, token=instance_token())
    # 接口层接受这个字段（与工具 payload 同形）；账本的回执把原因和下一步告诉模型，不新建分析
    assert status == 200
    assert data_of(payload)["analysis_id"] == ""
    assert data_of(payload)["receipt"] == {
        "ok": False, "error": "ValueError", "action": "start", "detail": "分析强度由用户会话选择，不能由模型自行覆盖预算",
        "next_action": "根据detail修正当前动作的具体参数；保留已成功任务和证据，不能猜造对象或重新开始分析。",
    }


def test_budget_and_worker_operations_check_the_request_shape(workspaces):
    session = _session()
    aid = _start(session_id=session)["analysis_id"]
    token = instance_token()
    base = f"{_BASE}/analysis-sessions/{session}"
    cases = [
        ((f"{base}:reserve-model", {"analysis_id": aid, "input_text": "私有输入"}), "body.input_text"),
        ((f"{base}:reserve-model", {"analysis_id": aid, "input_tokens": True}), "body.input_tokens"),
        ((f"{base}:settle-model", {"analysis_id": aid, "actual_tokens": 1}), "body.ticket"),
        ((f"{base}:settle-model", {"analysis_id": aid, "ticket": "model-1", "actual_tokens": -1}), "body.actual_tokens"),
        ((f"{base}:worker-step", {"analysis_id": aid, "proposal": {}}), "body.grant_id"),
        ((f"{base}:worker-results", {"analysis_id": aid}), "body.receipts"),
        ((f"{base}:worker-results", {"analysis_id": aid, "receipts": [{"id": "g1"}]}), "body.receipts[0].calls"),
        ((f"{base}:delivery-complete", {"analysis_id": aid, "paths": "a.md"}), "body.paths"),
        ((f"{base}:view", {"analysis_id": aid, "operation": "settle-model"}), "body.operation"),  # 请求体改不了操作
    ]
    for (path, body), field in cases:
        status, payload = _host("POST", path, body, token=token)
        assert status == 422 and payload["error"]["code"] == "VALIDATION_FAILED", (path, payload)
        assert payload["error"]["details"]["fields"][0]["name"] == field

    # 账本自己校验的内容仍由账本回答：request_id 的规则在它那里
    status, payload = _host("POST", f"{base}:reserve-model", {"analysis_id": aid, "input_tokens": 120}, token=token)
    assert status == 400 and payload["error"]["message"] == "invalid model request_id"
    status, payload = _host("POST", f"{base}:reserve-model", {
        "analysis_id": aid, "request_id": "r1", "input_digest": "d" * 64, "input_tokens": 120, "max_output_tokens": 500,
    }, token=token)
    assert status == 200 and data_of(payload)["ticket"] == "model-r1"
    status, payload = _host("POST", f"{base}:view", {"analysis_id": aid}, token=token)
    assert status == 200 and data_of(payload)["state"]["status"] == "running"


def test_a_session_only_controls_its_own_analyses(workspaces):
    token = instance_token()
    owner, stranger = _session(), _session()
    first = _start(session_id=owner)["analysis_id"]
    second = _start(session_id=owner)["analysis_id"]

    status, payload = _host("POST", f"{_BASE}/analysis-sessions/{stranger}:view", {"analysis_id": first}, token=token)
    assert status == 403 and payload["error"]["code"] == "ACCESS_DENIED"
    assert "does not belong" in payload["error"]["message"]

    status, payload = _host("POST", f"/v1/workspaces/other/analysis-sessions/{owner}:view",
                            {"analysis_id": first}, token=token)
    assert status == 400 and payload["error"]["code"] == "BAD_REQUEST"
    assert "not found" in payload["error"]["message"]

    # 同一会话不能同时持有两个活跃分析
    status, payload = _host("POST", f"{_BASE}/analysis-sessions/{owner}:view", {"analysis_id": first}, token=token)
    assert status == 200
    status, payload = _host("POST", f"{_BASE}/analysis-sessions/{owner}:view", {"analysis_id": second}, token=token)
    assert status == 403 and "another analysis is active" in payload["error"]["message"]


def test_a_host_body_over_the_old_limit_is_refused_before_the_ledger(workspaces, monkeypatch):
    monkeypatch.setattr(analysis_session, "handle", lambda _body: pytest.fail("oversized bodies must not run"))
    path = f"{_BASE}/analysis-sessions/{_session()}:invoke"
    body = {"action": "start", "payload": {"question_raw": "q"}, "skill_loaded": True, "source_text": "x" * _LIMIT}
    status, payload = _host("POST", path, body, token=instance_token())
    assert status == 413 and payload["error"]["code"] == "PAYLOAD_TOO_LARGE"
    assert payload["error"]["details"] == {"limit_bytes": _LIMIT}


# ---------------------------------------------------------------------------
# 宿主客户端：只走 HTTP，调用 /v1 的 analysis-sessions 接口
# ---------------------------------------------------------------------------


class _Stub(http.server.BaseHTTPRequestHandler):
    """记录收到的请求，按脚本依次回答。"""

    def log_message(self, *_args):
        pass

    def _serve(self):
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        self.server.received.append((self.command, self.path, json.loads(raw) if raw else None,
                                     self.headers.get(TOKEN_HEADER)))
        status, payload = self.server.script.pop(0)
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = _serve
    do_POST = _serve


def _ok(data: dict) -> tuple[int, dict]:
    return 200, {"request_id": "req_1", "trace_id": "trace_1", "data": data}


def _error(status: int, code: str, message: str) -> tuple[int, dict]:
    return status, {"request_id": "req_1", "trace_id": "trace_1",
                    "error": {"code": code, "message": message, "retryable": False}}


@pytest.fixture
def engine(monkeypatch):
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Stub)
    server.received, server.script = [], []
    monkeypatch.setenv("DATASWARM_ENGINE_URL", f"http://127.0.0.1:{server.server_address[1]}")
    monkeypatch.setattr(analysis_client, "get_struct_change_token", lambda: "instance-token")
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server
    server.shutdown()
    server.server_close()


def test_client_sends_each_operation_to_its_own_address(engine):
    engine.script.append(_ok({"analysis_id": "a1"}))
    result = AnalysisClient().call("view", session_id="chat owner/1", workspace_id="team a", analysis_id="a1",
                                   analysis_effort="standard")
    assert result == {"analysis_id": "a1"}
    method, path, body, token = engine.received[0]
    assert (method, path) == ("POST", "/v1/workspaces/team%20a/analysis-sessions/chat%20owner%2F1:view")
    # 会话、工作空间和每次都附带的分析强度不进请求体
    assert body == {"analysis_id": "a1"} and token == "instance-token"


def test_client_sends_the_host_fields_that_the_action_reads(engine):
    client = AnalysisClient()
    bound = {"session_id": "chat", "workspace_id": "ws", "analysis_id": "a1", "analysis_effort": "deep"}
    calls = [
        ("invoke", {**bound, "analysis_id": "", "action": "start", "payload": {"question_raw": "q"},
                    "skill_loaded": True, "skill_available": True, "initial_usage": {"model_calls": 1},
                    "source_text": "q"}),
        ("invoke", {**bound, "action": "start", "payload": {"question_raw": "q"}}),
        ("invoke", {**bound, "action": "context", "payload": {"attempt_id": "x"}, "plugin": True}),
        ("invoke", {**bound, "action": "dispatch", "payload": {}, "plugin": True}),
        ("worker-step", {**bound, "grant_id": "g1", "proposal": {"sql": "select 1"}}),
    ]
    engine.script.extend([_ok({"analysis_id": "a1"})] * len(calls))
    for operation, arguments in calls:
        client.call(operation, **arguments)
    assert [(method, path.rsplit(":", 1)[1], body) for method, path, body, _token in engine.received] == [
        ("POST", "invoke", {"action": "start", "payload": {"question_raw": "q"}, "analysis_effort": "deep",
                            "initial_usage": {"model_calls": 1}, "skill_loaded": True, "skill_available": True,
                            "source_text": "q"}),
        ("POST", "invoke", {"action": "start", "payload": {"question_raw": "q"}, "analysis_id": "a1",
                            "analysis_effort": "deep"}),
        ("POST", "invoke", {"action": "context", "payload": {"attempt_id": "x"}, "analysis_id": "a1"}),
        ("POST", "invoke", {"action": "dispatch", "payload": {}, "analysis_id": "a1", "plugin": True}),
        ("POST", "worker-step", {"analysis_id": "a1", "grant_id": "g1", "proposal": {"sql": "select 1"}}),
    ]


def test_client_forwards_what_the_service_must_judge(engine):
    engine.script.append(_error(422, "VALIDATION_FAILED", "请求体校验失败"))
    with pytest.raises(ValueError, match="请求体校验失败"):
        AnalysisClient().call("reserve-model", session_id="chat", workspace_id="ws", analysis_id="a1",
                              input_tokens=10, input_text="私有输入")
    assert engine.received[0][2] == {"analysis_id": "a1", "input_tokens": 10, "input_text": "私有输入"}


def test_client_resolves_the_workspace_of_a_session_that_carries_none(engine):
    engine.script.extend([_ok({"workspace_id": "default-ws"}), _ok({"analysis_id": ""}), _ok({"analysis_id": ""})])
    client = AnalysisClient()
    client.call("begin", session_id="chat")
    client.call("begin", session_id="chat")
    assert [(method, path) for method, path, _body, _token in engine.received] == [
        ("GET", "/v1/workspaces:current?include_sources=false"),
        ("POST", "/v1/workspaces/default-ws/analysis-sessions/chat:begin"),
        ("POST", "/v1/workspaces/default-ws/analysis-sessions/chat:begin"),
    ]
    assert {token for _method, _path, _body, token in engine.received} == {"instance-token"}


def test_client_failures_keep_their_meaning_and_are_never_replayed(engine):
    client = AnalysisClient()
    for status in (400, 401, 403, 404, 409, 422, 413):
        engine.script.append(_error(status, "SOME_CODE", f"被拒绝 {status}"))
        with pytest.raises(ValueError, match=f"被拒绝 {status}"):
            client.call("view", session_id="chat", workspace_id="ws", analysis_id="a1")
    engine.script.append(_error(500, "INTERNAL_ERROR", "处理请求时出错"))
    engine.script.append(_ok({"analysis_id": "a1"}))  # 重放的话会成功：必须不被用到
    with pytest.raises(RuntimeError, match="处理请求时出错"):
        client.call("settle-model", session_id="chat", workspace_id="ws", analysis_id="a1", ticket="model-1")
    assert len(engine.received) == 8 and len(engine.script) == 1  # 备用的成功回答没有被用到


def test_client_refuses_what_it_cannot_send(engine, monkeypatch):
    monkeypatch.setenv("DATASWARM_ENGINE_URL", "http://10.0.0.8:30003")
    with pytest.raises(ValueError, match="loopback"):
        AnalysisClient().call("view", session_id="chat", workspace_id="ws")
    monkeypatch.setenv("DATASWARM_ENGINE_URL", "http://127.0.0.1:30003")
    with pytest.raises(ValueError, match="session_id is required"):
        AnalysisClient().call("view", workspace_id="ws")
    assert engine.received == []


def test_client_leaves_an_unknown_operation_to_the_service(engine):
    engine.script.append(_error(404, "NOT_FOUND", "接口不存在"))
    with pytest.raises(ValueError, match="接口不存在"):
        AnalysisClient().call("replay", session_id="chat", workspace_id="ws")
    assert engine.received[0][1] == "/v1/workspaces/ws/analysis-sessions/chat:replay"


def test_client_reads_the_product_session_release(engine):
    engine.script.append(_ok({"session_id": "s 1", "release_id": "rel_1"}))
    assert AnalysisClient().session_release("s 1", "ws") == "rel_1"
    assert engine.received[0][:2] == ("GET", "/v1/workspaces/ws/sessions/s%201")
    engine.script.append(_ok({"session_id": "s2", "release_id": None}))
    assert AnalysisClient().session_release("s2", "ws") == ""
    engine.script.append(_error(404, "SESSION_NOT_FOUND", "会话不存在"))
    assert AnalysisClient().session_release("s3", "ws") == ""
