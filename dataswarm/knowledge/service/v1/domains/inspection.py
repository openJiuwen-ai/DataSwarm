# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""/v1 的巡检接口：发起巡检、读取批次和结果、检索发现的问题、准备修复方案、保存结果。

一次巡检是一个批次（run），检查一个数据源，产出各维度的结果文件；发现的每条问题是一条 finding，
可以据此生成修复方案。业务逻辑在 :mod:`dataswarm.knowledge.engine.governance.inspection_api`，
这里只负责声明参数、组装 ``data``，并把引擎的错误翻译成稳定错误码。

产品对用户的数据库只读：「执行修复」的地址保留，但恒返回 403 ``ACCESS_DENIED``。
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

from ....engine.governance import inspection_api
from ....engine.governance.inspection_api import ErrorCode, InspectionError
from ..errors import ACCESS_DENIED, SOURCE_NOT_FOUND, VALIDATION_FAILED, ApiError, define
from ..mapping import CAPABILITY_UNSUPPORTED, QUERY_VALIDATION_FAILED, SOURCE_DISABLED, translated
from ..paging import paginate
from ..request import V1Request
from ..router import route
from ..schema import Any_, Arr, Bool, Int, Obj, Str

TAG = "inspection"
CAP_READ = "inspection:read"
CAP_WRITE = "inspection:write"

INVALID_RUN_ID = define("INSPECTION_INVALID_RUN_ID", 400, "批次号无效：只能由字母、数字、连字符和下划线组成")
METADATA_DB_NOT_CONFIGURED = define(
    "INSPECTION_METADATA_DB_NOT_CONFIGURED", 400, "没有配置存放巡检结果的元数据库"
)
BASELINE_DB_REQUIRED = define(
    "INSPECTION_BASELINE_DB_REQUIRED", 400, "第一次巡检本地数据库需要提供一份干净的基线库（baseline_db）"
)
BASELINE_DB_NOT_ALLOWED = define("INSPECTION_BASELINE_DB_NOT_ALLOWED", 403, "基线库不在允许的目录里")
DB_NOT_ALLOWED = define("INSPECTION_DB_NOT_ALLOWED", 403, "被巡检的本地数据库不在允许的目录里")
SOURCE_UNAVAILABLE = define(
    "INSPECTION_SOURCE_UNAVAILABLE", 503, "被巡检的数据源暂时不可用，可以重试", retryable=True
)
RUN_NOT_FOUND = define("INSPECTION_RUN_NOT_FOUND", 404, "巡检批次不存在")
SUMMARY_NOT_FOUND = define("INSPECTION_SUMMARY_NOT_FOUND", 404, "这个批次还没有汇总结果")
ARTIFACT_NOT_FOUND = define("INSPECTION_ARTIFACT_NOT_FOUND", 404, "这个批次没有这个维度的结果")
FINDING_NOT_FOUND = define("INSPECTION_FINDING_NOT_FOUND", 404, "没有找到这条发现")
FIX_PLAN_NOT_FOUND = define("INSPECTION_FIX_PLAN_NOT_FOUND", 404, "这个批次还没有修复方案")
NO_FINDINGS = define("INSPECTION_NO_FINDINGS", 400, "这个批次的汇总里没有可以用来生成修复方案的发现")
ALREADY_RUNNING = define("INSPECTION_ALREADY_RUNNING", 409, "已经有一个巡检在运行，同一时间只能运行一个")
PIPELINE_START_FAILED = define("INSPECTION_PIPELINE_START_FAILED", 500, "巡检流程启动失败")
RUNS_QUERY_FAILED = define("INSPECTION_RUNS_QUERY_FAILED", 500, "查询巡检批次失败")
SESSION_BINDING_FAILED = define("INSPECTION_SESSION_BINDING_FAILED", 500, "保存会话绑定失败")
SCHEMA_VERSION_UNSUPPORTED = define("INSPECTION_SCHEMA_VERSION_UNSUPPORTED", 400, "不支持这个结果格式版本")
UNKNOWN_PERSIST_KIND = define("INSPECTION_UNKNOWN_PERSIST_KIND", 400, "不支持保存这种结果")
PERSIST_FAILED = define("INSPECTION_PERSIST_FAILED", 500, "保存巡检结果失败")
FIX_PLAN_TIMEOUT = define("INSPECTION_FIX_PLAN_TIMEOUT", 504, "生成修复方案超时，可以重试", retryable=True)
FIX_PLAN_FAILED = define("INSPECTION_FIX_PLAN_FAILED", 500, "生成修复方案失败")
FIX_PLAN_NO_JSON = define("INSPECTION_FIX_PLAN_NO_JSON", 500, "生成修复方案的脚本没有输出结果")
FIX_PLAN_BAD_JSON = define("INSPECTION_FIX_PLAN_BAD_JSON", 500, "生成修复方案的脚本输出的结果无法解析")

# 解析被巡检的数据源时，数据源登记层可能拒绝的请求（沿用通用错误码）
_SOURCE_ERRORS = (
    ErrorCode.DB_NOT_ALLOWED,
    ErrorCode.SOURCE_UNAVAILABLE,
    SOURCE_NOT_FOUND.code,
    SOURCE_DISABLED.code,
    QUERY_VALIDATION_FAILED.code,
    CAPABILITY_UNSUPPORTED.code,
)

# 批次列表的一行，与批次 manifest 同形
_RUN = Obj({
    "run_id": Str(),
    "status": Str(description="queued、running、success 或 failed"),
    "db": Str(description="被巡检的数据库"),
    "started_at": Str(),
    "finished_at": Str(nullable=True),
    "session_id": Str(description="发起巡检的会话"),
    "assistant_session_id": Str(description="修复这个批次的治理助手会话"),
    "origin_session_deleted_at": Str(description="发起会话被删除的时间；没有删除则为空"),
    "artifact_dir": Str(),
    "errors": Arr(Str()),
}, additional=True)

# 一条 finding 的要点，与结果文件里的 finding 同形
_FINDING = Obj({
    "finding_uid": Str(),
    "dimension": Str(),
    "severity": Str(),
    "category": Str(),
    "summary": Str(),
    "object": Obj({"table": Str(), "column": Str()}, additional=True),
}, additional=True)

_SESSION_BODY = Obj({
    "session_id": Str(required=True, min_length=1, max_length=256, description="会话编号"),
}, additional=False)


@contextmanager
def _translated() -> Iterator[None]:
    """执行一段业务调用，把引擎的异常翻译成 ``/v1`` 错误。

    巡检自己的失败（``InspectionError``）按错误码翻译；数据源登记层的异常沿用通用翻译。
    """
    try:
        with translated():
            yield
    except InspectionError as exc:
        raise ApiError(exc.code, details=dict(exc.details)) from exc


def _meta_ref(req: V1Request) -> str:
    """返回存放巡检结果的元数据库；解析不到时按引擎给出的原因码拒绝。"""
    ref, reason = inspection_api.meta_ref(req.workspace_id)
    if not ref:
        raise ApiError(reason or ErrorCode.METADATA_DB_NOT_CONFIGURED)
    return ref


def _optional_meta_ref(req: V1Request) -> str | None:
    """同 :func:`_meta_ref`，但解析不到时返回 ``None``：有的接口没有元数据库也能工作。"""
    return inspection_api.meta_ref(req.workspace_id)[0]


def _session_id(req: V1Request) -> str:
    """返回请求体里的会话编号；只有空白的会话编号按校验失败处理。"""
    session_id = str(req.body["session_id"]).strip()
    if not session_id:
        raise ApiError(VALIDATION_FAILED.code, "session_id 不能为空")
    return session_id


@route(
    "GET", "/v1/workspaces/{workspace_id}/inspection-runs", operation_id="listInspectionRuns",
    summary="列出这个工作空间的巡检批次", tags=(TAG,), scope="workspace", capability=CAP_READ,
    listed=True, response=Obj({"items": Arr(_RUN)}),
    errors=(ErrorCode.METADATA_DB_NOT_CONFIGURED, ErrorCode.RUNS_QUERY_FAILED),
    description="批次状态以元数据库为准；排队或运行中超过时限的批次在读的时候判为失败。开始时间倒序。",
    legacy=("GET /api/inspection/runs",),
)
def list_runs(req: V1Request) -> dict:
    with _translated():
        return paginate(inspection_api.list_runs(_meta_ref(req), req.workspace_id), req.pager)


@route(
    "POST", "/v1/workspaces/{workspace_id}/inspection-runs", operation_id="startInspectionRun",
    summary="发起一次巡检", tags=(TAG,), scope="workspace", capability=CAP_WRITE,
    side_effects=True, success_status=202,
    query={"ai": Bool(default=True, description="是否让巡检流程用模型解读结果")},
    body=Obj({
        "source_id": Str(default="", max_length=100,
                         description="被巡检的数据源编号；巡检本地文件也要先把它登记成数据源"),
        "db": Str(default="", max_length=500, description="与 source_id 对应的数据库引用或本地文件路径"),
        "baseline_db": Str(default="", max_length=500, description="本地 SQLite 的一份干净基线库"),
        "session_id": Str(default="", max_length=256, description="发起巡检的会话，用来追溯来源"),
    }, additional=False),
    response=Obj({
        "run_id": Str(),
        "status": Str(description="发起后是 queued"),
        "session_id": Str(),
        "manifest": Str(description="这个批次 manifest 的 /v1 地址"),
        "governance_url": Str(description="展示这个批次的治理页面地址"),
    }),
    errors=(
        ErrorCode.BASELINE_DB_REQUIRED, ErrorCode.BASELINE_DB_NOT_ALLOWED, *_SOURCE_ERRORS,
        ErrorCode.ALREADY_RUNNING, ErrorCode.PIPELINE_START_FAILED,
    ),
    description=(
        "请求立即返回，巡检流程在子进程里运行。同一时间只能运行一个巡检：已经有巡检在运行时返回 "
        "`INSPECTION_ALREADY_RUNNING`。第一次巡检本地 SQLite 数据库必须提供 `baseline_db`，"
        "基线库和被巡检的数据库都要在允许的目录里。"
    ),
    legacy=("POST /api/inspection/runs",),
)
def start_run(req: V1Request) -> dict:
    body = req.body
    with _translated():
        started = inspection_api.start_run(
            db=body["db"], workspace_id=req.workspace_id, source_id=body["source_id"],
            baseline_db=body["baseline_db"], session_id=body["session_id"], ai=req.params["ai"],
        )
    return {
        **started,
        "manifest": f"/v1/workspaces/{req.workspace_id}/inspection-runs/{started['run_id']}/manifest",
    }


@route(
    "GET", "/v1/workspaces/{workspace_id}/inspection-runs/{run_id}/summary",
    operation_id="getInspectionRunSummary", summary="读取巡检批次的汇总结果",
    tags=(TAG,), scope="workspace", capability=CAP_READ, response=Obj({"summary": Obj(additional=True)}),
    errors=(ErrorCode.INVALID_RUN_ID, ErrorCode.RUN_NOT_FOUND),
    legacy=("GET /api/inspection/runs/{run_id}",),
)
def run_summary(req: V1Request) -> dict:
    with _translated():
        return {"summary": inspection_api.run_summary(req.path_params["run_id"])}


@route(
    "GET", "/v1/workspaces/{workspace_id}/inspection-runs/{run_id}/manifest",
    operation_id="getInspectionRunManifest", summary="读取巡检批次的 manifest",
    tags=(TAG,), scope="workspace", capability=CAP_READ, response=Obj({"manifest": _RUN}, additional=True),
    errors=(ErrorCode.INVALID_RUN_ID, ErrorCode.RUN_NOT_FOUND),
    legacy=("GET /api/inspection/runs/{run_id}/manifest",),
)
def run_manifest(req: V1Request) -> dict:
    with _translated():
        return {"manifest": inspection_api.run_manifest(req.path_params["run_id"])}


@route(
    "GET", "/v1/workspaces/{workspace_id}/inspection-runs/{run_id}/artifacts/{dimension}",
    operation_id="getInspectionRunArtifact", summary="读取巡检批次某个维度最新的结果文件",
    tags=(TAG,), scope="workspace", capability=CAP_READ, response=Obj({"artifact": Obj(additional=True)}),
    errors=(ErrorCode.RUN_NOT_FOUND, ErrorCode.ARTIFACT_NOT_FOUND),
    description=(
        "维度是 `schema`、`data`、`zscore`、`lineage`、`column-lineage`、`root-cause`、`metric`、"
        "`task` 之一；这个批次还没有这个维度的结果时返回 `INSPECTION_ARTIFACT_NOT_FOUND`。"
    ),
    legacy=("GET /api/inspection/{dimension}",),
)
def run_artifact(req: V1Request) -> dict:
    with _translated():
        return {"artifact": inspection_api.run_artifact(req.path_params["run_id"], req.path_params["dimension"])}


@route(
    "GET", "/v1/workspaces/{workspace_id}/inspection-findings", operation_id="searchInspectionFindings",
    summary="检索一个巡检批次里发现的问题", tags=(TAG,), scope="workspace", capability=CAP_READ,
    query={
        "run_id": Str(required=True, description="批次号；一次只能检索一个批次"),
        "q": Str(default="", max_length=200, description="关键词，匹配摘要、表、列和类别"),
        "selector": Str(default="", max_length=200, description="finding_uid 或原始编号，精确定位"),
        "limit": Int(default=20, ge=1, description="返回条数上限"),
    },
    response=Obj({"run_id": Str(), "items": Arr(_FINDING)}),
    errors=(ErrorCode.METADATA_DB_NOT_CONFIGURED,),
    legacy=("GET /api/inspection/findings",),
)
def search_findings(req: V1Request) -> dict:
    query = req.params
    with _translated():
        rows = inspection_api.search_findings(
            _meta_ref(req), query["run_id"], keyword=query["q"] or None,
            selector=query["selector"] or None, limit=query["limit"],
        )
    return {"run_id": query["run_id"], "items": rows}


@route(
    "GET", "/v1/workspaces/{workspace_id}/inspection-findings/{uid}", operation_id="getInspectionFinding",
    summary="读取一条发现的明细", tags=(TAG,), scope="workspace", capability=CAP_READ,
    query={"run_id": Str(required=True, description="批次号")},
    response=Obj({
        "run_id": Str(),
        "source": Str(description="db 表示读自元数据库，file 表示读自批次的结果文件"),
        "dimension": Str(nullable=True),
        "finding": Obj(additional=True),
    }),
    errors=(ErrorCode.RUN_NOT_FOUND, ErrorCode.FINDING_NOT_FOUND),
    legacy=("GET /api/inspection/findings/{uid}",),
)
def finding_detail(req: V1Request) -> dict:
    # 明细优先读元数据库，读不到时回退到批次的结果文件，所以没有元数据库也不拒绝
    with _translated():
        return inspection_api.finding_detail(
            _optional_meta_ref(req), req.params["run_id"], req.path_params["uid"]
        )


@route(
    "GET", "/v1/workspaces/{workspace_id}/inspection-fix-plans/{run_id}", operation_id="getInspectionFixPlan",
    summary="读取巡检批次最新的修复方案", tags=(TAG,), scope="workspace", capability=CAP_READ,
    response=Obj({"fix_plan": Obj(additional=True)}),
    errors=(ErrorCode.RUN_NOT_FOUND, ErrorCode.FIX_PLAN_NOT_FOUND),
    legacy=("GET /api/inspection/fix/plan",),
)
def get_fix_plan(req: V1Request) -> dict:
    with _translated():
        return {"fix_plan": inspection_api.fix_plan(req.path_params["run_id"])}


@route(
    "POST", "/v1/workspaces/{workspace_id}/inspection-fix-plans", operation_id="createInspectionFixPlan",
    summary="为一个巡检批次生成修复方案（只读，不执行）", tags=(TAG,), scope="workspace", capability=CAP_WRITE,
    side_effects=True, success_status=201,
    body=Obj({
        "run_id": Str(required=True, description="批次号"),
        "db": Str(default="", max_length=500,
                  description="数据库引用或本地文件路径；不传时用这个批次巡检的数据库"),
        "finding_uids": Arr(Str(), default=[], description="只为这些发现生成方案；不传时是全部"),
    }, additional=False),
    response=Obj({"fix_plan": Obj(additional=True)}),
    errors=(
        ErrorCode.INVALID_RUN_ID, ErrorCode.RUN_NOT_FOUND, ErrorCode.SUMMARY_NOT_FOUND, ErrorCode.NO_FINDINGS,
        *_SOURCE_ERRORS, ErrorCode.FIX_PLAN_FAILED, ErrorCode.FIX_PLAN_NO_JSON, ErrorCode.FIX_PLAN_BAD_JSON,
        ErrorCode.FIX_PLAN_TIMEOUT,
    ),
    description=(
        "同步等待生成修复方案的脚本，方案写进这个批次的目录并随响应返回。这一步不改任何数据；"
        "产品对用户的数据库只读，生成的方案不会被执行。"
    ),
    legacy=("POST /api/inspection/fix/plan",),
)
def create_fix_plan(req: V1Request) -> dict:
    body = req.body
    with _translated():
        plan = inspection_api.create_fix_plan(body["run_id"], db=body["db"], finding_uids=body["finding_uids"])
    return {"fix_plan": plan}


@route(
    "POST", "/v1/workspaces/{workspace_id}/inspection-fix-plans/{run_id}:context",
    operation_id="buildInspectionFixContext", summary="准备勾选的发现的修复上下文",
    tags=(TAG,), scope="workspace", capability=CAP_READ,
    body=Obj({
        "finding_uids": Arr(Str(), required=True, min_length=1, max_length=200,
                            description="要放进上下文的 finding_uid"),
    }, additional=False),
    response=Obj({
        "run_id": Str(),
        "db_type": Str(),
        "db_identity": Str(description="被巡检数据库的标识，探测不到时为空"),
        "tables": Arr(Obj({
            "name": Str(),
            "key_model": Str(nullable=True, description="表的主键或唯一键模型；探测不到时没有这个字段"),
            "ops": Obj(additional=True, description="这张表支持哪些写操作，以及依据"),
        }, additional=True)),
        "items": Arr(Obj(additional=True), description="每条发现的要点：维度、严重级别、修复策略、涉及的字段"),
        "missing_uids": Arr(Str(), description="这个批次里没有找到的 finding_uid"),
    }),
    errors=(ErrorCode.INVALID_RUN_ID, ErrorCode.RUN_NOT_FOUND, ErrorCode.SUMMARY_NOT_FOUND, *_SOURCE_ERRORS),
    legacy=("POST /api/inspection/fix/context",),
)
def build_fix_context(req: V1Request) -> dict:
    with _translated():
        return inspection_api.fix_context(req.path_params["run_id"], finding_uids=req.body["finding_uids"])


@route(
    "POST", "/v1/workspaces/{workspace_id}/inspection-fix-plans/{run_id}:execute",
    operation_id="executeInspectionFixPlan", summary="不提供：产品对用户的数据库只读，不执行修复",
    tags=(TAG,), scope="workspace", capability=CAP_WRITE, body=Obj(additional=True), response=Obj({}),
    errors=("ACCESS_DENIED",),
    description="这个地址恒返回 403 `ACCESS_DENIED`，不执行任何修复。",
    legacy=("POST /api/inspection/fix/execute",),
)
def execute_fix_plan(req: V1Request) -> dict:
    raise ApiError(ACCESS_DENIED.code, "产品对用户的数据库只读，不提供执行修复")


@route(
    "POST", "/v1/workspaces/{workspace_id}/inspection-results:persist", operation_id="persistInspectionResult",
    summary="把一次巡检的完整结果存进元数据库", tags=(TAG,), scope="workspace", capability=CAP_WRITE,
    side_effects=True,
    body=Obj({
        "kind": Str(required=True, description="结果的种类，目前只有 run"),
        "schema_version": Int(required=True, description="结果格式版本，目前只有 1"),
        "payload": Obj(required=True, description="巡检流程输出的完整结果"),
    }, additional=False),
    response=Obj({
        "status": Str(),
        "runs": Int(description="写入的批次数"),
        "findings": Int(description="写入的 finding 数"),
        "uid_missing_skipped": Int(description="因为缺少 finding_uid 而跳过的条数"),
        "db": Str(nullable=True, description="元数据库的类型"),
    }),
    errors=(
        ErrorCode.SCHEMA_VERSION_UNSUPPORTED, ErrorCode.UNKNOWN_PERSIST_KIND,
        ErrorCode.METADATA_DB_NOT_CONFIGURED, ErrorCode.PERSIST_FAILED,
    ),
    legacy=("POST /api/inspection/persist",),
)
def persist_result(req: V1Request) -> dict:
    body = req.body
    with _translated():
        return inspection_api.persist_result(
            meta_ref=_meta_ref(req), kind=body["kind"], schema_version=body["schema_version"], payload=body["payload"]
        )


@route(
    "POST", "/v1/workspaces/{workspace_id}/inspection-fixes:persist", operation_id="persistInspectionFixes",
    summary="把修复记录存进元数据库", tags=(TAG,), scope="workspace", capability=CAP_WRITE, side_effects=True,
    body=Obj({
        "schema_version": Int(required=True, description="记录格式版本，目前只有 1"),
        "fixes": Arr(Arr(Any_()), required=True,
                     description="修复记录；每条是一个数组，按 dw_inspection_fixes 表的列顺序排列"),
    }, additional=False),
    response=Obj({
        "status": Str(),
        "submitted": Int(description="写入的记录数"),
        "db": Str(nullable=True, description="元数据库的类型"),
    }),
    errors=(ErrorCode.SCHEMA_VERSION_UNSUPPORTED, ErrorCode.METADATA_DB_NOT_CONFIGURED, ErrorCode.PERSIST_FAILED),
    legacy=("POST /api/inspection/fix/persist",),
)
def persist_fixes(req: V1Request) -> dict:
    with _translated():
        return inspection_api.persist_fixes(
            meta_ref=_meta_ref(req), schema_version=req.body["schema_version"], fixes=req.body["fixes"]
        )


@route(
    "POST", "/v1/workspaces/{workspace_id}/inspection-runs/{run_id}:bind-session",
    operation_id="bindInspectionRunSession", summary="记下发起巡检的会话，用来追溯巡检来源",
    tags=(TAG,), scope="workspace", capability=CAP_WRITE, side_effects=True, body=_SESSION_BODY,
    response=Obj({"run_id": Str(), "session_id": Str()}),
    errors=(ErrorCode.INVALID_RUN_ID, ErrorCode.RUN_NOT_FOUND),
    description=(
        "对话触发巡检时可能没有记下发起会话，之后用这个接口补绑。以批次目录里的 manifest 为准，"
        "元数据库尽力同步。"
    ),
    legacy=("POST /api/inspection/runs/{run_id}/bind-session",),
)
def bind_run_session(req: V1Request) -> dict:
    with _translated():
        return inspection_api.bind_session(
            meta_ref=_optional_meta_ref(req), run_id=req.path_params["run_id"], session_id=_session_id(req)
        )


@route(
    "POST", "/v1/workspaces/{workspace_id}/inspection-runs/{run_id}:assistant-session",
    operation_id="bindInspectionAssistantSession", summary="记下修复这个批次的治理助手会话",
    tags=(TAG,), scope="workspace", capability=CAP_WRITE, side_effects=True, body=_SESSION_BODY,
    response=Obj({"run_id": Str(), "assistant_session_id": Str(), "affected_rows": Int()}),
    errors=(ErrorCode.INVALID_RUN_ID, ErrorCode.METADATA_DB_NOT_CONFIGURED, ErrorCode.SESSION_BINDING_FAILED),
    legacy=("POST /api/inspection/runs/{run_id}/assistant-session",),
)
def bind_assistant_session(req: V1Request) -> dict:
    with _translated():
        return inspection_api.bind_assistant_session(
            meta_ref=_meta_ref(req), run_id=req.path_params["run_id"], session_id=_session_id(req)
        )


@route(
    "POST", "/v1/workspaces/{workspace_id}/inspection-runs/{run_id}:origin-session-deleted",
    operation_id="markInspectionOriginSessionDeleted", summary="标记发起巡检的会话已被删除",
    tags=(TAG,), scope="workspace", capability=CAP_WRITE, side_effects=True, body=_SESSION_BODY,
    response=Obj({"run_id": Str(), "origin_session_deleted_at": Str(), "affected_rows": Int()}),
    errors=(ErrorCode.INVALID_RUN_ID, ErrorCode.METADATA_DB_NOT_CONFIGURED, ErrorCode.SESSION_BINDING_FAILED),
    description="批次保留、仍然可以查看和修复，只是不再关联发起会话。只在批次仍指向这个会话时生效。",
    legacy=("POST /api/inspection/runs/{run_id}/origin-session-deleted",),
)
def mark_origin_session_deleted(req: V1Request) -> dict:
    with _translated():
        return inspection_api.mark_origin_session_deleted(
            meta_ref=_meta_ref(req), run_id=req.path_params["run_id"], session_id=_session_id(req)
        )
