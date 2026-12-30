# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""/v1 的分析接口，分两组。

**分析动作**（``/analyses…``）：模型经技能或命令行调用的任务协议。原来是一个地址加请求体里的
``action``，现在每个动作是一个显式接口；请求体就是原来 ``payload`` 的形状，``analysis_id`` 取自路径。

**宿主专属的会话操作**（``/analysis-sessions/{session_id}:action``）：只接受带实例令牌的本机调用，
负责分析归属、插件派发、模型额度和报告交付确认。模型可调用的工具不能走这组接口。

分析的状态机、预算、证据和租约都在分析账本里，这里不做任何判断，只把请求交给
``runtime_api.handle`` 和 ``analysis_session.handle``。

**参数的取值也由账本校验。** 请求体里每个参数都登记了类型、是否必填和用途，但只作为说明：多出来的、
缺的、类型不对的参数原样交给账本，由它回答。账本的回答是写给模型看的（这个动作接受哪些参数、缺的
编号从哪里来），宿主还会把接口层的拒绝说成「知识服务不可用」，所以在接口层提前拦下反而让模型无从修正。
路径和请求体里的 ``analysis_id`` 是否一致、宿主专属操作的字段（它们由宿主程序构造，不经过模型）仍由
接口层校验。

这些接口都不要求 ``Idempotency-Key``：账本自己按 ``attempt_id``、租约、模型票据和派发额度保证幂等，
宿主对结果未知的调用不重放。
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from ....engine.analysis import notify, runtime_api, task_store, trace_view
from ....engine.analysis.tool_schema import payload_schema
from ....engine.sessions.service import ReleaseUnavailableError
from ...analysis_session import handle as session_handle
from ..errors import BAD_REQUEST, VALIDATION_FAILED, ApiError, define
from ..mapping import translated
from ..request import EventStream, V1Request
from ..router import route
from ..schema import Any_, Arr, Bool, Field, Int, Obj, OneOf, Str

TAG = "analyses"
CAP_RUN = "analysis:run"
CAP_READ = "analysis:read"
CAP_HOST = "analysis:host"
#: 请求体上限 16 MiB，与旧的宿主内部接口一致（旧的任务协议接口没有设上限，默认的 1 MiB 会拦下大的计划）
MAX_BODY_BYTES = 16 * 1024 * 1024
#: SSE 心跳间隔（秒）：没有事件时发注释行保持连接
SSE_HEARTBEAT_SECONDS = 15.0
#: 事件流订阅的会话编号上限
_MAX_SESSION_ID_LENGTH = 256
_ANALYSES = "/v1/workspaces/{workspace_id}/analyses"
_ANALYSIS = f"{_ANALYSES}/{{analysis_id}}"
_SESSION = "/v1/workspaces/{workspace_id}/analysis-sessions/{session_id}"
_RUNTIME_ROUTE = "POST /api/dataagent/analysis/runtime"
_SESSION_ROUTE = "POST /internal/analysis/session"
#: 按编号读取分析时找不到：旧接口对这种情况回答 404
ANALYSIS_NOT_FOUND = define("ANALYSIS_NOT_FOUND", 404, "分析不存在或不属于这个工作空间")

# ---------------------------------------------------------------------------
# 分析参数的说明
# ---------------------------------------------------------------------------

#: 参数的类型，用来说明每个参数；取值由分析账本按各自的契约校验
_OBJECT_KEYS = ("current_answer", "core_review", "intent", "entry_decision", "proposal", "report_spec")
_LIST_KEYS = ("read_requests", "tasks", "data_products", "assumptions", "perspectives")
_BOOL_KEYS = ("include_optional", "compile")
_STRING_KEYS = (
    "analysis_id", "attempt_id", "task_id", "lease", "summary", "report_spec_path", "question_raw", "answer",
)

#: 任务协议的全部动作（与 ``analysis_task`` 工具的枚举一致）
ACTIONS = (
    "start", "context", "submit-plan", "dispatch", "status", "review-core", "compute-results",
    "read-results", "fetch-prepare", "fetch-step", "fetch-run", "finish",
)
#: ``runtime_api.handle`` 为每个动作接受的参数，以及其中必填的参数（``analysis_id`` 除外）。
#: review-core 的 task_ids、answer 可以放在顶层，服务端会并入 core_review；三者至少给一个，由账本校验。
ACTION_FIELDS: dict[str, dict[str, bool]] = {
    "start": {"question_raw": True, "limits": False, "session_id": False, "analysis_effort": False},
    "context": {"attempt_id": True, "source_ids": False},
    "submit-plan": {
        "tasks": True, "intent": False, "assumptions": False, "summary": False, "perspectives": False,
        "data_products": False, "current_answer": False,
    },
    "dispatch": {"include_optional": False, "current_answer": False},
    "status": {},
    "review-core": {"core_review": False, "task_ids": False, "answer": False},
    "compute-results": {"attempt_id": True, "proposal": True},
    "read-results": {"read_requests": True},
    "fetch-prepare": {"attempt_id": True, "task_id": True, "lease": True},
    "fetch-step": {"attempt_id": True, "task_id": True, "lease": True, "proposal": False, "compile": False},
    "fetch-run": {"task_id": True, "lease": True},
    "finish": {"summary": False, "report_spec": False},
}


def _payload_type(key: str) -> str:
    """返回一个分析参数的类型名，用来说明这个参数；账本自己校验取值。

    模型填工具参数时会把用不到的可选参数填成 ``null``，所以每个参数都允许为空。工具 schema 以后新增
    的参数先按「任意值」说明：接口不能比工具更严，缺的类型由测试提醒补上。
    """
    if key in _OBJECT_KEYS:
        return "object"
    if key in _LIST_KEYS or key in {"task_ids", "source_ids"}:
        return "array"
    if key in _BOOL_KEYS:
        return "boolean"
    if key in _STRING_KEYS:
        return "string"
    if key == "limits":
        return "object"
    return "any"


_TYPE_LABELS = {"any": "任意值", "array": "数组", "boolean": "布尔值", "object": "对象", "string": "字符串"}
_TOOL_PAYLOAD = payload_schema()["properties"]
_NOT_FROM_THE_MODEL = {
    "analysis_effort": "分析强度：quick、standard 或 deep，缺省为 standard；经宿主会话执行时由用户选择，模型设置会被拒绝",
    "limits": "对所选强度的预算上限的覆盖；经宿主会话执行时不接受",
}


def _documented(key: str, required: bool = False) -> Field:
    """把一个分析参数声明成只做说明的成员：类型、是否必填和用途写进说明，取值交给分析账本校验。

    账本对填错的参数有一整套给模型看的回答（多出了哪些字段、这个动作接受什么、缺的东西从哪里来），
    接口层不在它前面拦下，否则模型看到的只是一句通用的校验失败。
    """
    text = f"{_TYPE_LABELS[_payload_type(key)]}，{'必填' if required else '可选'}"
    usage = _TOOL_PAYLOAD.get(key, {}).get("description") or _NOT_FROM_THE_MODEL.get(key)
    return Any_(nullable=True, description=f"{text}：{usage}" if usage else text)


def _payload_fields() -> dict[str, Field]:
    """``invoke`` 的 payload：与 ``analysis_task`` 工具的 payload 同一组键。

    是否必填随动作而定，所以这里不标必填；``analysis_effort`` 和 ``limits`` 也声明出来，账本拒绝模型
    自行设置它们时给模型的提示才能到达模型。
    """
    return {key: _documented(key) for key in (*_TOOL_PAYLOAD, *_NOT_FROM_THE_MODEL)}


def _parameters(action: str) -> dict[str, Field]:
    """一个动作接受的参数，按 :data:`ACTION_FIELDS` 标出哪些必填。"""
    return {key: _documented(key, required) for key, required in ACTION_FIELDS[action].items()}


_START_BODY = Obj(_parameters("start"), additional=True, description="开始分析时的参数，即原来 ``action=start`` 的 payload")


def _action_body(action: str) -> Field:
    """对一个已有分析执行动作时的请求体：这个动作自己的参数，即原来这个动作的 payload。

    请求体可以再带一份 ``analysis_id``；带了就必须与路径里的一致，``null`` 等同于不带。
    """
    members = _parameters(action)
    members["analysis_id"] = Str(nullable=True, description="可以省略；带了必须与路径里的一致")
    return Obj(members, additional=True)


def _usage() -> Field:
    return Obj({
        "model_calls": Int(default=0, description="进入这次分析之前宿主已经用掉的模型调用数"),
        "model_tokens": Int(default=0, description="进入这次分析之前宿主已经用掉的模型 token 数"),
    }, additional=False, description="宿主在发起分析前已经发生的模型用量")


def _invoke_body() -> OneOf:
    payload = Obj(_payload_fields(), additional=True,
                  description="分析动作的参数，与 analysis_task 工具的 payload 同形；填错时由分析账本逐项回答")
    common = {
        "action": Str(required=True, enum=ACTIONS), "payload": payload,
        "analysis_id": Str(description="宿主当前持有的分析编号；宿主还没有分析时为空"),
    }
    delegated = {"submit-plan", "dispatch", "fetch-step", "fetch-run"}
    variants: dict[str, Field] = {}
    for action in ACTIONS:
        members = dict(common)
        if action == "start":
            members.update({
                "analysis_effort": Str(default="standard", description="用户为这次会话选择的分析强度"),
                "initial_usage": _usage(),
                "skill_loaded": Bool(description="dw-analysis 技能是否已经加载"),
                "skill_available": Bool(description="当前是否有权使用 dw-analysis"),
                "source_text": Str(default="", description="用户的原话，用来核对入口判定"),
            })
        if action in delegated:
            members["plugin"] = Bool(description="是否由取数插件执行子任务；由宿主控制，模型不能设置")
        variants[action] = Obj(members, additional=False)
    return OneOf("action", variants)


_TRACE = Obj({
    "analysis_id": Str(), "question": Str(), "status": Str(), "phase": Str(),
    "intent": Obj(additional=True, nullable=True), "tasks": Obj(additional=True),
    "usage": Obj(additional=True), "report": Obj(additional=True, nullable=True),
}, additional=True)
_RECEIPT = Obj({"analysis_id": Str(), "ok": Bool(), "status": Str(), "reason": Str()}, additional=True)


# ---------------------------------------------------------------------------
# 业务异常的翻译和两个入口
# ---------------------------------------------------------------------------


@contextmanager
def _ledger_errors(*, missing_is_404: bool = False) -> Iterator[None]:
    """把分析账本抛出的异常翻译成稳定错误，状态码沿用旧接口的选择。

    账本用 ``ValueError`` 报告它拒绝的请求（缺字段、状态不允许、租约失效……），用 ``PermissionError``
    报告越权（分析不属于这个会话、命中敏感列）。工作空间和连接器的异常交给 :func:`translated`，
    它们各有自己的稳定错误码。

    Args:
        missing_is_404: 按编号读取分析时，把「找不到」报告为 ``ANALYSIS_NOT_FOUND``（旧接口的回答）。
    """
    try:
        with translated():
            yield
    except ApiError:
        raise
    except ReleaseUnavailableError as exc:
        code = "RELEASE_BINDING_UNAVAILABLE" if "无法绑定" in exc.reason else "RELEASE_NOT_FOUND"
        raise ApiError(code, str(exc)) from exc
    except ValueError as exc:
        code = ANALYSIS_NOT_FOUND.code if missing_is_404 else BAD_REQUEST.code
        raise ApiError(code, str(exc)) from exc
    except KeyError as exc:
        raise ApiError(BAD_REQUEST.code, f"缺少必填字段：{exc}") from exc
    except TypeError as exc:
        raise ApiError(BAD_REQUEST.code, str(exc)) from exc


def _runtime_action(req: V1Request, action: str) -> dict:
    """对路径指明的分析执行一个任务协议动作：请求体就是原来 payload 的形状。"""
    analysis_id = req.path_params["analysis_id"]
    supplied = req.body.pop("analysis_id", None)
    if supplied is not None and str(supplied) != analysis_id:
        raise ApiError(VALIDATION_FAILED.code, "请求体里的 analysis_id 与路径不一致", {"fields": [{
            "name": "body.analysis_id", "reason": "conflict", "message": "请求体里的 analysis_id 与路径不一致",
        }]})
    with _ledger_errors():
        return runtime_api.handle(action, {**req.body, "analysis_id": analysis_id})


def _host(req: V1Request, operation: str) -> dict:
    """对路径指明的宿主会话执行一个宿主专属操作。"""
    with _ledger_errors():
        return session_handle({
            "operation": operation, "session_id": req.path_params["session_id"],
            "workspace_id": req.workspace_id, **req.body,
        })


# ---------------------------------------------------------------------------
# 分析动作：模型或命令行调用的任务协议
# ---------------------------------------------------------------------------

#: 任务协议动作共有的登记项：它们取代的是同一个旧地址
_TASK_OPTIONS: dict[str, Any] = {
    "tags": (TAG,), "scope": "workspace", "max_body_bytes": MAX_BODY_BYTES, "legacy": (_RUNTIME_ROUTE,),
}


@route(
    "POST", _ANALYSES, operation_id="startAnalysis", summary="登记用户的原始问题并开始一次分析",
    capability=CAP_RUN, body=_START_BODY, response=_RECEIPT, **_TASK_OPTIONS,
    description="取代旧接口里 `action=start` 的调用；返回新的 `analysis_id`。",
)
def start_analysis(req: V1Request) -> dict:
    with _ledger_errors():
        return runtime_api.handle("start", dict(req.body))


@route(
    "GET", _ANALYSES, operation_id="listAnalyses", summary="列出工作空间里的分析",
    tags=(TAG,), capability=CAP_READ, scope="workspace", listed=True, page_size=(50, 100),
    query={"session_id": Str(default="", description="只列出这个产品会话名下的分析，并返回每条的任务明细")},
    response=Obj({"items": Arr(_TRACE)}, additional=True), legacy=("GET /api/dataagent/analysis/sessions",),
    description="账本一次最多给出最近 100 条分析，列表在这 100 条之内分页。",
)
def list_analyses(req: V1Request) -> dict:
    owner = str(req.params["session_id"])
    with _ledger_errors():
        states = task_store.list_states(limit=min(req.pager.offset + req.pager.page_size + 1, 100),
                                        owner_session_id=owner)
    rows = [trace_view.detail(state) for state in states] if owner else [trace_view.summary(state) for state in states]
    return req.pager.page(req.pager.slice(rows))


@route(
    "GET", _ANALYSIS, operation_id="getAnalysis", summary="读取一个分析的只读任务与上下文",
    tags=(TAG,), capability=CAP_READ, scope="workspace", response=_TRACE,
    legacy=("GET /api/dataagent/analysis/sessions/{id}", _RUNTIME_ROUTE), errors=("ANALYSIS_NOT_FOUND",),
    description="取代旧的分析详情地址，以及旧接口里 `action=status` 的调用；`data` 就是分析的任务与上下文本身。",
)
def get_analysis(req: V1Request) -> dict:
    with _ledger_errors(missing_is_404=True):
        state = task_store.get(req.path_params["analysis_id"])
    return trace_view.detail(state)


@route(
    "GET", f"{_ANALYSES}:events", operation_id="streamAnalysisEvents",
    summary="订阅一个会话的分析进度失效事件（SSE 流）",
    tags=(TAG,), capability=CAP_READ, scope="workspace", streaming=True,
    query={"session_id": Str(required=True, min_length=1, max_length=_MAX_SESSION_ID_LENGTH,
                            description="产品会话编号")},
    response=Obj({"workspace_id": Str(), "session_id": Str()}, additional=True),
    description="连接后先收到 sync 事件（当前会话的分析编号与 revision），"
                "之后每次提交收到 invalidate 事件（analysis_id、revision），15 秒无事件时发心跳注释行；"
                "客户端断开即释放订阅。成功时直接返回 text/event-stream，不使用 JSON 信封。",
)
def stream_analysis_events(req: V1Request) -> EventStream:
    session_id = str(req.params["session_id"]).strip()
    workspace_id = req.workspace_id
    # 先订阅再读取当前 revision，读取期间发生的提交不会漏掉
    subscription = notify.subscribe(workspace_id, session_id)
    try:
        states = task_store.list_states(limit=20, owner_session_id=session_id)
    except Exception:
        notify.unsubscribe(subscription)
        raise
    sync = {
        "session_id": session_id,
        "workspace_id": workspace_id,
        "analyses": [
            {"analysis_id": str(state.get("analysis_id") or ""), "revision": int(state.get("revision", 0))}
            for state in states
        ],
    }

    def frames() -> Iterator[tuple[str, dict[str, Any]] | None]:
        try:
            yield ("sync", sync)
            while True:
                payload = subscription.wait(SSE_HEARTBEAT_SECONDS)
                if payload is None:
                    if subscription.closed:
                        break
                    yield None
                else:
                    yield ("invalidate", payload)
        finally:
            notify.unsubscribe(subscription)

    return EventStream(frames())


@route(
    "POST", f"{_ANALYSIS}:context", operation_id="contextAnalysis", summary="取回公共召回材料",
    capability=CAP_RUN, body=_action_body("context"), response=_RECEIPT,
    description="取代旧接口里 `action=context` 的调用。", **_TASK_OPTIONS,
)
def context_analysis(req: V1Request) -> dict:
    return _runtime_action(req, "context")


@route(
    "POST", f"{_ANALYSIS}:submit-plan", operation_id="submitPlanAnalysis",
    summary="提交意图和分析计划；意图保存之后不能修改", capability=CAP_RUN,
    body=_action_body("submit-plan"), response=_RECEIPT,
    description="取代旧接口里 `action=submit-plan` 的调用。", **_TASK_OPTIONS,
)
def submit_plan_analysis(req: V1Request) -> dict:
    return _runtime_action(req, "submit-plan")


@route(
    "POST", f"{_ANALYSIS}:dispatch", operation_id="dispatchAnalysis",
    summary="按依赖和并发上限派发计划里的任务", capability=CAP_RUN,
    body=_action_body("dispatch"), response=_RECEIPT, description="取代旧接口里 `action=dispatch` 的调用。",
    **_TASK_OPTIONS,
)
def dispatch_analysis(req: V1Request) -> dict:
    return _runtime_action(req, "dispatch")


@route(
    "POST", f"{_ANALYSIS}:review-core", operation_id="reviewCoreAnalysis",
    summary="保存首轮综合答案和对必要缺口的判断", capability=CAP_RUN,
    body=_action_body("review-core"), response=_RECEIPT,
    description="取代旧接口里 `action=review-core` 的调用。", **_TASK_OPTIONS,
)
def review_core_analysis(req: V1Request) -> dict:
    return _runtime_action(req, "review-core")


@route(
    "POST", f"{_ANALYSIS}:compute-results", operation_id="computeResultsAnalysis",
    summary="用完整的已存结果做父级计算", capability=CAP_RUN, body=_action_body("compute-results"),
    response=_RECEIPT, description="取代旧接口里 `action=compute-results` 的调用。", **_TASK_OPTIONS,
)
def compute_results_analysis(req: V1Request) -> dict:
    return _runtime_action(req, "compute-results")


@route(
    "POST", f"{_ANALYSIS}:read-results", operation_id="readResultsAnalysis",
    summary="按读取请求批量读取已有的结果文件，不执行 SQL", capability=CAP_RUN,
    body=_action_body("read-results"), response=_RECEIPT,
    description="取代旧接口里 `action=read-results` 的调用。", **_TASK_OPTIONS,
)
def read_results_analysis(req: V1Request) -> dict:
    return _runtime_action(req, "read-results")


@route(
    "POST", f"{_ANALYSIS}:fetch-prepare", operation_id="fetchPrepareAnalysis", summary="取回一个任务的取数准备",
    capability=CAP_RUN, body=_action_body("fetch-prepare"), response=_RECEIPT,
    description="取代旧接口里 `action=fetch-prepare` 的调用。", **_TASK_OPTIONS,
)
def fetch_prepare_analysis(req: V1Request) -> dict:
    return _runtime_action(req, "fetch-prepare")


@route(
    "POST", f"{_ANALYSIS}:step", operation_id="stepAnalysis", summary="推进一个任务的一步取数",
    capability=CAP_RUN, body=_action_body("fetch-step"), response=_RECEIPT,
    description="取代旧接口里 `action=fetch-step` 的调用。", **_TASK_OPTIONS,
)
def step_analysis(req: V1Request) -> dict:
    return _runtime_action(req, "fetch-step")


@route(
    "POST", f"{_ANALYSIS}:run", operation_id="runAnalysis", summary="收取在途任务的执行结果",
    capability=CAP_RUN, body=_action_body("fetch-run"), response=_RECEIPT,
    description="取代旧接口里 `action=fetch-run` 的调用。子任务只能由宿主经取数插件派发，"
                "所以直接调用这个接口总是返回 `analysis_worker_unavailable`。", **_TASK_OPTIONS,
)
def run_analysis(req: V1Request) -> dict:
    return _runtime_action(req, "fetch-run")


@route(
    "POST", f"{_ANALYSIS}:finish", operation_id="finishAnalysis", summary="汇总证据并交付报告",
    capability=CAP_RUN, body=_action_body("finish"), response=_RECEIPT,
    description="取代旧接口里 `action=finish` 的调用。", **_TASK_OPTIONS,
)
def finish_analysis(req: V1Request) -> dict:
    return _runtime_action(req, "finish")


# ---------------------------------------------------------------------------
# 宿主专属的会话操作：分析归属、插件派发、模型额度、报告交付
# ---------------------------------------------------------------------------

#: 宿主专属操作共有的登记项：它们取代的是同一个旧接口
_HOST_OPTIONS: dict[str, Any] = {
    "tags": (TAG,), "capability": CAP_HOST, "scope": "workspace", "security": "instance",
    "max_body_bytes": MAX_BODY_BYTES, "legacy": (_SESSION_ROUTE,), "errors": ("AUTHENTICATION_FAILED",),
}
_ANALYSIS_ONLY = Obj({"analysis_id": Str(description="宿主当前持有的分析编号；没有则为空")}, additional=False)
#: ``begin`` 另带 fork 出的会话的来源编号：请求体只接受声明过的字段，这里不声明的话
#: fork 任务的第一轮对话会在请求体校验被拒（见 B_10）
_BEGIN_BODY = Obj({
    "analysis_id": Str(description="宿主当前持有的分析编号；没有则为空"),
    "forked_from": Str(default="", description="fork 出的会话的来源会话编号；建立版本绑定时接管来源的绑定（含未绑定）"),
}, additional=False)
#: 各操作成功时 ``data`` 的形状
_ANALYSIS_ID = Obj({"analysis_id": Str()}, additional=True)
_INVOKED = Obj({"analysis_id": Str(), "receipt": Obj(additional=True)}, additional=True)
_STATE = Obj({"analysis_id": Str(), "state": Obj(additional=True)}, additional=True)
_REPORT = Obj({"analysis_id": Str(), "report": Obj(additional=True)}, additional=True)


@route(
    "POST", f"{_SESSION}:begin", operation_id="beginAnalysisSession",
    summary="取回这个宿主会话当前持有的分析；知识服务重启之后据此重新接上", body=_BEGIN_BODY,
    response=_ANALYSIS_ID, **_HOST_OPTIONS,
)
def begin_session(req: V1Request) -> dict:
    return _host(req, "begin")


@route(
    "POST", f"{_SESSION}:invoke", operation_id="invokeAnalysisAction",
    summary="以宿主会话的身份执行一个分析动作：校验分析归属，并记录模型用量", body=_invoke_body(),
    response=_INVOKED, **_HOST_OPTIONS,
)
def invoke_session(req: V1Request) -> dict:
    return _host(req, "invoke")


@route(
    "POST", f"{_SESSION}:worker-step", operation_id="analysisWorkerStep",
    summary="取数插件以派发给它的额度推进一个子任务的一步", body=Obj({
        "analysis_id": Str(required=True),
        "grant_id": Str(required=True, description="派发给这个子任务的额度编号"),
        "proposal": Any_(required=True, description="这一步要执行的动作"),
    }, additional=False), response=Obj({"done": Bool()}, additional=True), **_HOST_OPTIONS,
)
def worker_step(req: V1Request) -> dict:
    return _host(req, "worker-step")


@route(
    "POST", f"{_SESSION}:worker-closing", operation_id="analysisWorkerClosing",
    summary="主管进入收尾阶段：子任务不再新增取数", body=_ANALYSIS_ONLY, response=_ANALYSIS_ID, **_HOST_OPTIONS,
)
def worker_closing(req: V1Request) -> dict:
    return _host(req, "worker-closing")


@route(
    "POST", f"{_SESSION}:worker-results", operation_id="analysisWorkerResults",
    summary="提交子任务的回执并结算它们的额度", body=Obj({
        "analysis_id": Str(),
        "receipts": Arr(Obj({
            "id": Str(required=True, description="额度编号，即派发时拿到的任务编号"),
            "calls": Int(required=True, description="这个子任务实际用掉的调用数"),
            "tokens": Int(required=True, description="这个子任务实际用掉的 token 数"),
            "exhausted": Bool(description="额度是否已经用完"),
        }, additional=True), required=True, description="子任务的回执"),
        "cancelled": Bool(default=False, description="这批回执是因为主管取消了子任务而产生的"),
    }, additional=False), response=Obj({
        "jobs": Arr(Any_(), description="下一步可以派发给取数插件的任务"),
        "receipt": Obj(additional=True, description="给主管模型的回执"),
        "closing": Bool(description="分析是否已经进入收尾阶段"),
    }, additional=True), **_HOST_OPTIONS,
)
def worker_results(req: V1Request) -> dict:
    return _host(req, "worker-results")


@route(
    "POST", f"{_SESSION}:view", operation_id="getAnalysisSessionState",
    summary="读取宿主控制所需的状态、状态快照和恢复摘要", body=_ANALYSIS_ONLY, response=Obj({
        "analysis_id": Str(), "state": Obj(additional=True, description="主管控制需要的少量事实"),
        "snapshot": Obj(additional=True, description="当前的状态快照"), "recovery": Obj(additional=True),
        "behavior_policy": Obj(additional=True),
    }, additional=True), **_HOST_OPTIONS,
)
def session_view(req: V1Request) -> dict:
    return _host(req, "view")


@route(
    "POST", f"{_SESSION}:reserve-model", operation_id="reserveModelBudget",
    summary="为一次父级模型调用预占额度，返回模型票据", body=Obj({
        "analysis_id": Str(),
        "request_id": Str(default="", description="宿主为这次模型调用指定的编号；同一编号重复预占返回同一张票据"),
        "input_digest": Str(default="", description="模型输入的摘要；宿主只提交摘要，不提交输入本身"),
        "input_tokens": Int(default=0, description="宿主估算的输入 token 数"),
        "max_output_tokens": Int(default=0, description="为输出预留的 token 数"),
        "delivery": Bool(default=False, description="这次调用是否用于交付"),
    }, additional=False), response=Obj({
        "analysis_id": Str(), "ticket": Str(description="模型票据；结算时带上"),
        "closing_snapshot": Obj(additional=True, description="额度已经用完时没有票据，改为返回收尾快照"),
    }, additional=True), **_HOST_OPTIONS,
)
def reserve_model(req: V1Request) -> dict:
    return _host(req, "reserve-model")


@route(
    "POST", f"{_SESSION}:settle-model", operation_id="settleModelBudget", summary="按实际用量结算一张模型票据",
    body=Obj({
        "analysis_id": Str(),
        "ticket": Str(required=True, description="预占额度时拿到的模型票据"),
        "actual_tokens": Int(ge=0, description="实际的 token 数；不传表示只按预占结算"),
    }, additional=False), response=_STATE, **_HOST_OPTIONS,
)
def settle_model(req: V1Request) -> dict:
    return _host(req, "settle-model")


@route(
    "POST", f"{_SESSION}:budget-report", operation_id="getAnalysisBudgetReport", summary="按当前账本生成预算报告",
    body=Obj({
        "analysis_id": Str(),
        "reason": Str(default="", description="提前收尾时记录的原因"),
    }, additional=False), response=_REPORT, **_HOST_OPTIONS,
)
def budget_report(req: V1Request) -> dict:
    return _host(req, "budget-report")


@route(
    "POST", f"{_SESSION}:delivery-check", operation_id="checkAnalysisDelivery",
    summary="取回已校验报告的文件路径和交付版本", body=_ANALYSIS_ONLY, response=_REPORT, **_HOST_OPTIONS,
)
def delivery_check(req: V1Request) -> dict:
    return _host(req, "delivery-check")


@route(
    "POST", f"{_SESSION}:delivery-complete", operation_id="confirmAnalysisDelivery", summary="确认报告文件已经交付给用户",
    body=Obj({
        "analysis_id": Str(),
        "paths": Arr(Str(), required=True, description="实际交付的文件路径，必须与已校验的报告文件一致"),
    }, additional=False), response=_ANALYSIS_ID, **_HOST_OPTIONS,
)
def delivery_complete(req: V1Request) -> dict:
    return _host(req, "delivery-complete")


@route(
    "POST", f"{_SESSION}:delivery-result", operation_id="recordAnalysisDeliveryResult",
    summary="登记宿主发送报告文件时的工具参数和结果", body=Obj({
        "analysis_id": Str(),
        "arguments": Any_(description="发送文件工具的参数"),
        "result": Any_(description="发送文件工具返回的结果"),
    }, additional=False), response=_ANALYSIS_ID, **_HOST_OPTIONS,
)
def delivery_result(req: V1Request) -> dict:
    return _host(req, "delivery-result")


@route(
    "POST", f"{_SESSION}:current-answer", operation_id="getAnalysisCurrentAnswer",
    summary="取回服务端校验过的当前业务结论", body=_ANALYSIS_ONLY,
    response=Obj({"analysis_id": Str(), "summary": Str()}, additional=True), **_HOST_OPTIONS,
)
def current_answer(req: V1Request) -> dict:
    return _host(req, "current-answer")
