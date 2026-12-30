# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""/v1 的数据源接口：登记、编辑、删除、连通性测试，以及在一个数据源上浏览结构、执行只读 SQL。

数据源是工作空间级的资源，地址是 ``/v1/workspaces/{workspace_id}/data-sources/...``。取数一律按已登记的
``source_id`` 进行：连接引用只由服务端从登记信息里解析，调用方不能自带连接串。原来
``/datasource/read`` 里用 ``operation`` 区分的各种读取，在这里各自是一个显式的接口。

授权取数层（``access.read``）和 SQL 接口的结果原样放进 ``data``，一个字段不改名、不删除，``ok`` 也
留着：技能脚本经 dwcli 按字段直接消费这些载荷（``datasets``、``sql_identifier``、``identifier_quote``、
``columns``、``rows``、``data_scope`` 等）。这些接口的变化只在 HTTP 层：失败不再是 ``ok: false`` 加
200/500，而是错误 envelope。

对工作空间元数据库的只读查询在 ``/v1/workspaces/{workspace_id}/metadata-sql:*``，和业务库的 SQL 分开。
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from ....engine.access.business_data.base import TableNotFoundError
from ....engine.access.connectors import errors as connector_errors
from ....engine.access.db_connector import MAX_QUERY_ROWS
from ....engine.access.sql_accounting import SQLAdmissionError
from ....engine.databases import service as db_svc
from ....engine.datasource import access, registry
from ....engine.datasource import service as svc
from ....engine.sql import service as sql_svc
from ..errors import (
    BAD_REQUEST,
    METADATA_UNAVAILABLE,
    NOT_FOUND,
    RATE_LIMITED,
    RESOURCE_ID_CONFLICT,
    SOURCE_NOT_FOUND,
    SOURCE_UNAVAILABLE,
    VALIDATION_FAILED,
    ApiError,
    define,
    lookup,
)
from ..mapping import (
    CAPABILITY_UNSUPPORTED,
    CONNECTOR_DEPENDENCY_MISSING,
    FILE_ACCESS_DENIED,
    QUERY_VALIDATION_FAILED,
    SOURCE_DISABLED,
    WORKSPACE_CONTEXT_ERROR,
    check,
    translated,
)
from ..paging import paginate
from ..request import V1Request
from ..router import route
from ..schema import Any_, Arr, Bool, Field, Int, Obj, Str

logger = logging.getLogger(__name__)

TAG = "data-sources"
TAG_SQL = "sql"
CAP_READ = "source:read"
CAP_CONFIGURE = "source:configure"
CAP_METADATA_READ = "workspace:metadata-read"

SOURCE_ALREADY_BOUND = define("SOURCE_ALREADY_BOUND", 409, "同一个物理库在一个工作空间里只能登记一次")
WORKSPACE_ALREADY_BOUND = define("WORKSPACE_ALREADY_BOUND", 409, "工作空间已经绑定到另一个数据源")
YAML_WORKSPACE_READ_ONLY = define(
    "YAML_WORKSPACE_READ_ONLY", 409, "配置文件里声明的工作空间是只读的，要修改请改配置文件"
)
SOURCE_TYPE_UNAVAILABLE = define("SOURCE_TYPE_UNAVAILABLE", 400, "这种数据源类型当前不可用")
DB_NOT_FOUND = define("DB_NOT_FOUND", 400, "数据库不存在")
TEST_FAILED = define("TEST_FAILED", 400, "连接测试失败")
QUERY_FAILED = define("QUERY_FAILED", 422, "SQL 执行失败")
CREDENTIAL_REF_CONFLICT = define(
    "CREDENTIAL_REF_CONFLICT", 400, "外部凭据引用不能和表单里的内联敏感字段同时提供"
)

# 业务层用的错误码和 /v1 稳定错误码名字不同的，在这里对上
_CODE_ALIASES = {
    "INVALID_WORKSPACE": WORKSPACE_CONTEXT_ERROR.code,
    "invalid_workspace": WORKSPACE_CONTEXT_ERROR.code,
}
# 取数失败时业务层给出的错误码 → /v1 稳定错误码
_SQL_CODES = {
    "source_not_found": SOURCE_NOT_FOUND.code,
    "source_disabled": SOURCE_DISABLED.code,
    "query_validation_failed": QUERY_VALIDATION_FAILED.code,
    "capability_unsupported": CAPABILITY_UNSUPPORTED.code,
    "file_access_denied": FILE_ACCESS_DENIED.code,
    "connector_dependency_missing": CONNECTOR_DEPENDENCY_MISSING.code,
}
# 取数层没有区分「数据源连不上」和「SQL 被拒」的异常类型，只能按报错原文判断。这里只认明确的连通性
# 短语，判断不出来的一律按 QUERY_FAILED（让调用方去改 SQL）：把写错的 SQL 说成数据源故障更糟。
# 不能用 connection、connect 这种单词：取数层脱敏时把报错里的网址换成了「[connection]」，每条
# SQLAlchemy 报错都带它。
_TRANSIENT_MARKERS = (
    "can't connect", "cannot connect", "connection refused", "connection reset", "connection timed out",
    "connect timeout", "connection timeout", "login timeout", "timeout expired", "timed out", "statement timeout",
    "lost connection", "server closed the connection", "connection not available", "communication link failure",
    "communication channel", "too many connections", "no listener", "eof detected",
    "name or service not known", "name resolution", "no route to host", "network is unreachable",
    "database system is starting up", "database is locked", "unable to open database file",
)
_REDACTED_URL = "[connection]"
# 业务层只给了文字说明的失败，按文字识别出冲突（登记表的报错原文）
_CONFLICT_TEXTS = (
    ("already exists", RESOURCE_ID_CONFLICT.code),
    ("cannot be reused", RESOURCE_ID_CONFLICT.code),
    ("already registered in workspace", SOURCE_ALREADY_BOUND.code),
)
_ENVELOPE_KEYS = {"ok", "error", "error_code"}
#: 一次读取最多返回的行数；不大于 0 的 limit 也按这个上限处理
_MAX_ROWS = 10_000
#: SQL 执行请求接受的行数上限，对齐 db_connector.MAX_QUERY_ROWS；
#: 实际返回行数由执行层（datasource/access）收敛，这里只决定请求是否被接受
_SQL_MAX_ROWS = MAX_QUERY_ROWS

_BASE = "/v1/workspaces/{workspace_id}/data-sources"
_SOURCE = f"{_BASE}/{{source_id}}"
_TABLES = f"{_SOURCE}/catalog/tables"
_SQL = f"{_SOURCE}/sql"


def _connection_fields() -> dict[str, Field]:
    """全部数据源类型的连接字段并集：具体哪些必填由该类型的登记声明校验。"""
    keys: set[str] = set()
    for kind in registry.list_source_types():
        keys.update(field["key"] for field in kind["fields"])
    return {
        key: Any_(nullable=True, description="连接参数；每种数据源类型要求的字段见数据源类型目录")
        for key in sorted(keys)
    }


_CONNECTION = _connection_fields()
_BEHAVIOUR = {
    flag: Bool(description="登记后是否自动做这项处理；不传表示沿用原值（登记时默认开启）")
    for flag in svc._BEHAVIOR_FLAGS
}


# ---------------------------------------------------------------------------
# 业务结果 → 成功数据 / 稳定错误
# ---------------------------------------------------------------------------


def _without_ok(result: dict[str, Any]) -> dict[str, Any]:
    """Drop the legacy ``ok`` flag of a management result: success is already expressed by the envelope."""
    return {key: item for key, item in result.items() if key not in _ENVELOPE_KEYS}


def _failure(
    result: dict[str, Any], *, rules: tuple[tuple[str, str], ...] = (), default: str = VALIDATION_FAILED.code,
    drop: tuple[str, ...] = (),
) -> ApiError:
    """Turn a business result that reports ``ok: False`` into an error.

    Args:
        result: The failed business result.
        rules: ``(text, code)`` pairs checked against the error message when the result names no code;
            the first matching text wins. The conflict texts of the registry apply after these.
        default: Code to use when neither a code nor a text identifies the failure.
        drop: Result members that must not be shown to the caller.

    Returns:
        The error to raise; the remaining members of ``result`` become ``details``, which always
        carries the code under ``error_code`` so that clients can branch on it.
    """
    message = str(result.get("error") or "")
    details = {key: item for key, item in result.items() if key not in _ENVELOPE_KEYS and key not in drop}
    named = str(result.get("error_code") or "")
    code = _CODE_ALIASES.get(named, named)
    if not code:
        code = next((item for text, item in (*rules, *_CONFLICT_TEXTS) if text in message), default)
    elif lookup(code) is None:
        # 业务层给出了没登记过的错误码：用通用码回答，原文留在 details 里备查
        details["upstream_error_code"] = code
        code = default
    details["error_code"] = code
    return ApiError(code, message, details)


def _sql_failure(result: dict[str, Any], *, unavailable: str = SOURCE_UNAVAILABLE.code) -> ApiError:
    """Turn a failed query result into an error, keeping the database's own explanation.

    The database error text is what an agent needs to correct its SQL, so it stays in ``message``.

    Args:
        result: The failed query result.
        unavailable: Code to use when the text says the database could not be reached.

    Returns:
        The error to raise; the other members of ``result`` become ``details``.
    """
    message = str(result.get("error") or "")
    details = {key: item for key, item in result.items() if key not in _ENVELOPE_KEYS and key != "db_ref"}
    code = _SQL_CODES.get(str(result.get("error_code") or ""))
    if code is None:
        if _source_unreachable(message):
            return ApiError(unavailable, message, details)
        code = QUERY_FAILED.code
    return ApiError(code, message, details)


def _source_unreachable(message: str) -> bool:
    """Return whether the text of a failed query says that the source could not be reached."""
    text = message.replace(_REDACTED_URL, " ").lower()
    return any(marker in text for marker in _TRANSIENT_MARKERS)


@contextmanager
def _admitted() -> Iterator[None]:
    """Run a read, turning the refusal of a request-local SQL policy into a retryable error.

    Without this the refusal (a ``ValueError`` subclass) would surface as a server fault; every endpoint
    that executes SQL answers it the same way.
    """
    try:
        yield
    except SQLAdmissionError as exc:
        raise ApiError(RATE_LIMITED.code, f"取数被额度策略拒绝：{exc}", retryable=True) from exc


@contextmanager
def _catalog_errors() -> Iterator[None]:
    """Translate the failures of the table-browsing layer.

    ``KeyError`` and other defects are deliberately not caught: they are server faults and must stay
    a 500 instead of being disguised as ``not found``.
    """
    try:
        yield
    except TableNotFoundError as exc:
        raise ApiError(NOT_FOUND.code, str(exc)) from exc
    except connector_errors.QueryValidationError:
        raise
    except (IndexError, ValueError) as exc:
        raise ApiError(BAD_REQUEST.code, str(exc)) from exc


def _resolved(req: V1Request) -> access.ResolvedSource:
    """Resolve the source of the request through the registry; the caller never supplies a connection."""
    return access.resolve_source(req.path_params["source_id"], "", req.workspace_id)


def _present(req: V1Request) -> dict[str, Any]:
    """Return the request body without members sent as ``null``: to the business layer they mean "not sent"."""
    return {key: item for key, item in req.body.items() if item is not None}


def _read(req: V1Request, body: dict[str, Any]) -> dict[str, Any]:
    """Run one authorized read on the request's source; its payload becomes ``data`` unchanged."""
    return access.read({"source_id": req.path_params["source_id"], "workspace_id": req.workspace_id, **body})


def _log_bypass_query(workspace_id: str, sql: str, result: dict[str, Any]) -> None:
    """Account a query that did not come from an analysis task.

    ``sql:execute`` produces no analysis manifest, so without this record the query would be invisible
    on the trace page. Accounting is subordinate to the query itself: a failure here is logged and
    forgotten.
    """
    try:
        from ....engine.metrics import store as metrics_store

        metrics_store.log_query({
            "workspace_id": workspace_id,
            "question": "",
            "query_spec_json": "",
            "path": "sql_run",
            "authoritative": False,
            "generated_sql": sql[:500],
            "sql_params_json": "[]",
            "dialect": "",
            "executed": 1 if result.get("ok") else 0,
            "row_count": int(result.get("row_count") or 0),
            "elapsed_ms": int(result.get("elapsed_ms") or 0),
            "context_digest": "",
            "degraded_reason": str(result.get("error") or "")[:200],
        })
    except Exception:
        logger.exception("旁路 SQL 记账失败（忽略）")


# ---------------------------------------------------------------------------
# 响应形状
# ---------------------------------------------------------------------------

_DATA_SOURCE = Obj({
    "source_id": Str(),
    "ref": Str(description="数据源的连接引用，不含凭据，只作为标识使用"),
    "managed": Bool(),
    "role": Str(),
    "workspace_id": Str(),
    "workspace_name": Str(),
    "type": Str(description="数据源类型"),
    "bound": Bool(),
    "description": Str(),
    "auto_enrich": Bool(),
    "auto_publish": Bool(),
    "derive_entities": Bool(),
    "credential_ref": Str(description="外部凭据引用；本地凭据为空串"),
    "credential_version": Int(description="凭据版本，轮换时递增；从不返回凭据明文"),
    "created_at": Str(),
    "updated_at": Str(),
    "knowledge_derivation": Obj({}, description="知识派生任务的状态（提示信息）"),
}, additional=True, description="数据源；连接参数里的敏感字段不返回")

# 授权取数层每个结果都带的部分：能力与方言，不含连接配置
_ENVIRONMENT = {
    "ok": Bool(description="沿用取数层的载荷：成功时恒为 true；失败走错误 envelope，不出现在 data 里"),
    "source_id": Str(),
    "source_type": Str(),
    "engine": Str(),
    "sql_dialect": Str(nullable=True),
    "target_sql_dialect": Str(nullable=True),
    "config_version": Int(),
    "credential_ref": Str(description="外部凭据引用；本地凭据为空串"),
    "credential_version": Str(description="凭据版本；变化后必须换新连接池"),
    "database": Str(),
    "capabilities": Obj({
        "catalog": Bool(), "schema": Bool(), "query": Bool(), "sql_generation": Bool(),
    }, additional=False),
    "identifier_quote": Str(nullable=True),
    "identifier_quote_close": Str(nullable=True),
}
_CONTEXT = Obj({**_ENVIRONMENT, "workspace_id": Str()}, additional=False)

_ROWS = Obj({
    **_ENVIRONMENT,
    "columns": Arr(Str()),
    "rows": Arr(Arr(Any_()), description="结果行；每行是一个数组，顺序与 columns 一致"),
    "row_count": Int(),
    "truncated": Bool(description="是否因为行数上限被截断"),
    "elapsed_ms": Int(),
    "data_scope": Obj({}, description="这批数据相对完整数据的范围说明"),
}, additional=True)

_EXPLAIN = Obj({
    **_ENVIRONMENT,
    "explain": Arr(Arr(Any_()), description="执行计划的行；没有执行计划时为空"),
    "status": Str(description="CHECKED、SKIPPED、STATIC_ONLY 等"),
    "dialect": Str(),
}, additional=True)

_READ_ERRORS = ("SOURCE_NOT_FOUND", "SOURCE_DISABLED", "CAPABILITY_UNSUPPORTED")
_SQL_ERRORS = (
    "SOURCE_NOT_FOUND", "SOURCE_DISABLED", "QUERY_VALIDATION_FAILED", "CAPABILITY_UNSUPPORTED",
    "FILE_ACCESS_DENIED", "QUERY_FAILED", "SOURCE_UNAVAILABLE", "CONNECTOR_DEPENDENCY_MISSING",
)
#: 保存前连通性测试的三种失败：前端按它们分诊
_TRIAGE_ERRORS = ("SOURCE_TYPE_UNAVAILABLE", "DB_NOT_FOUND", "TEST_FAILED")
_CREATE_ERRORS = (
    "RESOURCE_ID_CONFLICT", "SOURCE_ALREADY_BOUND", "WORKSPACE_ALREADY_BOUND", "YAML_WORKSPACE_READ_ONLY",
    "CREDENTIAL_REF_CONFLICT", "CREDENTIAL_UNAVAILABLE", *_TRIAGE_ERRORS,
)
_UPDATE_ERRORS = (
    "SOURCE_NOT_FOUND", "WORKSPACE_CONTEXT_ERROR", "SOURCE_ALREADY_BOUND", "YAML_WORKSPACE_READ_ONLY",
    "CREDENTIAL_REF_CONFLICT", "CREDENTIAL_UNAVAILABLE", *_TRIAGE_ERRORS,
)


# ---------------------------------------------------------------------------
# 数据源类型目录
# ---------------------------------------------------------------------------


@route(
    "GET", "/v1/data-source-types", operation_id="listDataSourceTypes",
    summary="列出数据源类型、每种类型的表单字段和当前是否可用", tags=(TAG,), capability=CAP_READ,
    response=Obj({"types": Arr(Obj({}, additional=True, description="一种数据源类型的声明"))}),
    legacy=("GET /api/dataagent/datasource/types",),
)
def list_data_source_types(req: V1Request) -> dict:
    with translated():
        return _without_ok(svc.list_source_types())


# ---------------------------------------------------------------------------
# 工作空间里的数据源
# ---------------------------------------------------------------------------


@route(
    "GET", _BASE, operation_id="listDataSources", summary="列出工作空间里登记的数据源",
    tags=(TAG,), scope="workspace", capability=CAP_READ, listed=True, page_size=(200, 1000),
    response=Obj({"items": Arr(_DATA_SOURCE), "yaml_workspace": Bool(description="工作空间是否由配置文件声明")}),
    legacy=("GET /api/dataagent/datasource/list",),
)
def list_data_sources(req: V1Request) -> dict:
    with translated():
        result = check(svc.list_datasources(workspace_id=req.workspace_id))
    return paginate(result["datasources"], req.pager, yaml_workspace=bool(result.get("yaml_workspace")))


@route(
    "POST", _BASE, operation_id="createDataSource", summary="在工作空间里登记一个数据源",
    tags=(TAG,), scope="workspace", capability=CAP_CONFIGURE, side_effects=True, success_status=201,
    body=Obj({
        "source_id": Str(required=True, max_length=64, description="数据源编号：1～64 位字母、数字、下划线或连字符"),
        "type": Str(required=True, description="数据源类型"),
        "description": Str(default="", max_length=500),
        "credential_ref": Str(nullable=True, max_length=255,
                              description="外部凭据引用（企业 Secret 引用）；与内联敏感字段不能同时提供"),
        "rebind": Bool(default=False, description="工作空间已经绑定了别的业务源时，改为绑定这一个；要用户明确同意后才传"),
        **_CONNECTION,
        **_BEHAVIOUR,
    }, additional=False),
    response=Obj({
        "source_id": Str(),
        "db_ref": Str(description="服务端解析出的连接引用，不含凭据，只作为标识使用"),
        "semantic_collection": Obj({}, description="登记后自动发起的语义采集的状态"),
        "schema_derivation": Obj({}, description="登记后自动发起的知识派生任务的状态"),
    }, additional=True),
    errors=_CREATE_ERRORS,
    legacy=("POST /api/dataagent/datasource/create",),
)
def create_data_source(req: V1Request) -> dict:
    params = {**_present(req), "workspace_id": req.workspace_id}
    with translated():
        result = svc.create_source(params)
    if result.get("ok") is False:
        raise _failure(result)
    return _without_ok(result)


@route(
    "PATCH", _SOURCE, operation_id="updateDataSource", summary="编辑数据源（密码留空沿用原值）",
    tags=(TAG,), scope="workspace", capability=CAP_CONFIGURE,
    body=Obj({
        **_CONNECTION,
        "type": Str(description="不传或与原类型一致；类型不能改，要换类型只能删除后重新登记"),
        "description": Str(max_length=500, nullable=True, description="不传则沿用原值"),
        "credential_ref": Str(max_length=255, nullable=True,
                              description="外部凭据引用；不传沿用原值，空串清除；与内联敏感字段不能同时提供"),
        **_BEHAVIOUR,
    }, additional=False),
    response=Obj({"source_id": Str(), "db_ref": Str()}, additional=True),
    errors=_UPDATE_ERRORS,
    legacy=("POST /api/dataagent/datasource/update",),
)
def update_data_source(req: V1Request) -> dict:
    params = {**_present(req), "source_id": req.path_params["source_id"], "workspace_id": req.workspace_id}
    with translated():
        result = svc.update_source(params)
    if result.get("ok") is False:
        raise _failure(result, rules=(
            ("source not found", SOURCE_NOT_FOUND.code),
            ("unavailable in the current workspace", SOURCE_NOT_FOUND.code),
            ("YAML", YAML_WORKSPACE_READ_ONLY.code),
        ))
    return _without_ok(result)


@route(
    "DELETE", _SOURCE, operation_id="deleteDataSource",
    summary="删除数据源，并在同一个事务里处理它对指标和知识的影响", tags=(TAG,), scope="workspace",
    capability=CAP_CONFIGURE,
    response=Obj({"source_id": Str()}, additional=True),
    errors=("SOURCE_NOT_FOUND", "WORKSPACE_CONTEXT_ERROR", "YAML_WORKSPACE_READ_ONLY"),
    legacy=("POST /api/dataagent/datasource/delete",),
)
def delete_data_source(req: V1Request) -> dict:
    with translated():
        result = svc.delete_source({"source_id": req.path_params["source_id"], "workspace_id": req.workspace_id})
    if result.get("ok") is False:
        raise _failure(result, rules=(
            ("unavailable in the current workspace", SOURCE_NOT_FOUND.code),
            ("YAML", YAML_WORKSPACE_READ_ONLY.code),
        ))
    return _without_ok(result)


@route(
    "POST", f"{_BASE}:test-connection", operation_id="testDataSourceConnection",
    summary="用表单里填写的连接参数测试连通性（不保存）", tags=(TAG,), scope="workspace",
    capability=CAP_CONFIGURE,
    body=Obj({
        "type": Str(required=True, description="数据源类型"),
        "source_id": Str(description="编辑已有数据源时带上：密码填哨兵 __KEEP__ 则沿用已保存的密码"),
        **_CONNECTION,
    }, additional=False),
    response=Obj({"message": Str()}, additional=True),
    errors=_TRIAGE_ERRORS,
    legacy=("POST /api/dataagent/datasource/test",),
)
def test_data_source_connection(req: V1Request) -> dict:
    params = {**_present(req), "workspace_id": req.workspace_id}
    with translated():
        result = svc.test_connection(params)
    if result.get("ok") is False:
        raise _failure(result)
    return _without_ok(result)


# 登记在「读取单个数据源」之前：两者路径参数个数相同，同名的编号段会被先登记的接口抢走
@route(
    "GET", f"{_SOURCE}:probe", operation_id="probeDataSource",
    summary="测试一个已登记的数据源当前能否连通", tags=(TAG,), scope="workspace", capability=CAP_READ,
    response=Obj({"message": Str()}, additional=True),
    errors=("SOURCE_NOT_FOUND", "SOURCE_TYPE_UNAVAILABLE", "DB_NOT_FOUND", "TEST_FAILED", "WORKSPACE_CONTEXT_ERROR"),
    legacy=("GET /api/dataagent/datasource/probe",),
)
def probe_data_source(req: V1Request) -> dict:
    # 先过登记检查：未登记的源按「不存在」回答，而不是带着一句「db_ref 为空」的连通性失败
    with translated():
        _resolved(req)
        result = svc.probe_datasource("", workspace_id=req.workspace_id, source_id=req.path_params["source_id"])
    if result.get("ok") is False:
        raise _failure(result, default=TEST_FAILED.code, drop=("db_ref",))
    return _without_ok(result)


@route(
    "GET", _SOURCE, operation_id="getDataSource",
    summary="读取数据源的连接能力和 SQL 方言（不含连接配置）", tags=(TAG,), scope="workspace",
    capability=CAP_READ, response=_CONTEXT,
    description="取代旧 ``/datasource/read`` 的 ``operation=context``。",
    legacy=("POST /api/dataagent/datasource/read",),
)
def get_data_source(req: V1Request) -> dict:
    with translated():
        return _read(req, {"operation": "context"})


@route(
    "POST", f"{_BASE}:infer-schema", operation_id="inferSchema",
    summary="推断一个 CSV 文件（或目录下全部 CSV）的字段结构", tags=(TAG,), scope="workspace",
    capability=CAP_CONFIGURE,
    body=Obj({
        "path": Str(required=True, description="CSV 文件或目录；必须在服务端允许的数据目录内"),
        "sample_rows": Int(default=100, ge=1, le=1_000_000, description="参与推断的行数"),
    }, additional=False),
    response=Obj({
        "file": Str(),
        "columns": Arr(Obj({}, additional=True)),
        "row_count": Int(),
        "preview": Arr(Arr(Str())),
        "files": Arr(Obj({}, additional=True), description="传入目录时：每个文件一项"),
    }, additional=True),
    errors=("NOT_FOUND", "FILE_ACCESS_DENIED"),
    legacy=("POST /api/dataagent/datasource/infer",),
)
def infer_schema(req: V1Request) -> dict:
    with translated():
        result = svc.infer_csv_schema(req.body["path"], int(req.body["sample_rows"]))
    if result.get("ok") is False:
        raise _failure(result, rules=(
            ("file not found", NOT_FOUND.code),
            ("a local relative path is required", FILE_ACCESS_DENIED.code),
            ("outside allowed data roots", FILE_ACCESS_DENIED.code),
        ))
    return _without_ok(result)


# ---------------------------------------------------------------------------
# 浏览结构
# ---------------------------------------------------------------------------


@route(
    "GET", f"{_SOURCE}/catalog", operation_id="getDataSourceCatalog",
    summary="读取数据源的目录：有哪些 schema 和表（文件源是文件和数据集）", tags=(TAG,), scope="workspace",
    capability=CAP_READ,
    response=Obj({
        **_ENVIRONMENT,
        "schemas": Arr(Obj({"name": Str(), "tables": Arr(Obj({"name": Str(), "type": Str()}, additional=True))})),
        "datasets": Arr(Obj({}, additional=True, description="表或数据集：name、type、format、sql_identifier 等")),
        "complete": Bool(),
        "has_more": Bool(),
    }, additional=True),
    errors=_READ_ERRORS,
    legacy=("GET /api/dataagent/datasource/catalog", "POST /api/dataagent/datasource/read"),
)
def get_data_source_catalog(req: V1Request) -> dict:
    with translated():
        return _read(req, {"operation": "catalog"})


@route(
    "GET", f"{_SOURCE}/catalog/schemas", operation_id="listSourceSchemas",
    summary="列出一个数据源里的数据库", tags=(TAG,), scope="workspace", capability=CAP_READ,
    listed=True, page_size=(200, 1000), response=Obj({"items": Arr(Obj({}, additional=True))}),
    errors=("SOURCE_NOT_FOUND", "SOURCE_DISABLED", "BAD_REQUEST"),
    legacy=("GET /api/dataagent/databases",),
)
def list_source_schemas(req: V1Request) -> dict:
    with translated(), _catalog_errors():
        databases = db_svc.list_databases(_resolved(req).row["db_ref"])
    return paginate(databases, req.pager)


@route(
    "GET", _TABLES, operation_id="listSourceTables", summary="列出一个数据源里的表",
    tags=(TAG,), scope="workspace", capability=CAP_READ, listed=True, page_size=(500, 2000),
    response=Obj({"items": Arr(Obj({}, additional=True, description="表及其行数、列数、分层等元信息"))}),
    errors=("SOURCE_NOT_FOUND", "SOURCE_DISABLED", "BAD_REQUEST", "NOT_FOUND"),
    legacy=("GET /api/dataagent/databases/{db}/tables",),
)
def list_source_tables(req: V1Request) -> dict:
    with translated(), _catalog_errors():
        tables = db_svc.list_tables(_resolved(req).row["db_ref"])
    return paginate(tables, req.pager)


@route(
    "GET", f"{_TABLES}/{{table}}", operation_id="getSourceTable",
    summary="读取一张表的详情：建表语句、列、索引、行数", tags=(TAG,), scope="workspace",
    capability=CAP_READ, response=Obj({"table": Obj({}, additional=True), "workspace_id": Str()}, additional=False),
    errors=("SOURCE_NOT_FOUND", "SOURCE_DISABLED", "BAD_REQUEST", "NOT_FOUND"),
    legacy=("GET /api/dataagent/databases/{db}/tables/{table}",),
)
def get_source_table(req: V1Request) -> dict:
    with translated(), _catalog_errors():
        return {"table": db_svc.get_table_detail(_resolved(req).row["db_ref"], req.path_params["table"])}


@route(
    "GET", f"{_TABLES}/{{table}}/page", operation_id="pageSourceTable",
    summary="分页读取一张表的数据（带偏移）", tags=(TAG,), scope="workspace", capability=CAP_READ,
    query={
        "offset": Int(default=0, ge=0, description="跳过的行数"),
        "limit": Int(default=10, ge=1, le=_MAX_ROWS, description="返回的行数"),
    },
    response=Obj({
        "rows": Arr(Arr(Any_()), description="结果行；每行是一个数组，顺序与 columns 一致"),
        "columns": Arr(Str()),
        "total": Int(description="全表行数"),
    }, additional=True),
    errors=("SOURCE_NOT_FOUND", "SOURCE_DISABLED", "BAD_REQUEST", "NOT_FOUND"),
    legacy=("GET /api/dataagent/databases/{db}/tables/{table}/preview",),
)
def page_source_table(req: V1Request) -> dict:
    with translated(), _catalog_errors():
        return dict(db_svc.preview_table(
            _resolved(req).row["db_ref"], req.path_params["table"], req.params["limit"], req.params["offset"],
        ))


@route(
    "GET", f"{_TABLES}/{{table}}/preview", operation_id="previewSourceTable",
    summary="读取一张表开头的一段数据，并说明这段数据的范围", tags=(TAG,), scope="workspace",
    capability=CAP_READ, query={"limit": Int(default=100, ge=1, le=_MAX_ROWS)}, response=_ROWS,
    errors=(*_READ_ERRORS, "QUERY_VALIDATION_FAILED", "RATE_LIMITED"),
    description="取代旧 ``/datasource/preview`` 和 ``/datasource/read`` 的 ``operation=preview``。",
    legacy=("GET /api/dataagent/datasource/preview", "POST /api/dataagent/datasource/read"),
)
def preview_source_table(req: V1Request) -> dict:
    with translated(), _admitted():
        return _read(req, {"operation": "preview", "dataset": req.path_params["table"], "limit": req.params["limit"]})


@route(
    "GET", f"{_TABLES}/{{table}}/columns", operation_id="getSourceTableColumns",
    summary="读取一张表的列", tags=(TAG,), scope="workspace", capability=CAP_READ,
    query={"schema": Str(description="同一个实例里有多个库时，表所在的 schema")},
    response=Obj({
        **_ENVIRONMENT,
        "table": Str(description="解析后的表标识，可以直接用在 SQL 里"),
        "dataset": Str(),
        "sql_schema": Str(nullable=True),
        "columns": Arr(Obj({"name": Str(), "type": Str()}, additional=True)),
    }, additional=True),
    errors=(*_READ_ERRORS, "QUERY_VALIDATION_FAILED"),
    description="取代旧 ``/datasource/schema`` 和 ``/datasource/read`` 的 ``operation=schema``。",
    legacy=("GET /api/dataagent/datasource/schema", "POST /api/dataagent/datasource/read"),
)
def get_source_table_columns(req: V1Request) -> dict:
    with translated():
        return _read(req, {
            "operation": "schema", "dataset": req.path_params["table"], "schema": req.params.get("schema"),
        })


@route(
    "GET", f"{_SOURCE}/catalog/columns", operation_id="getSourceColumns",
    summary="一次读取数据源里全部表的列", tags=(TAG,), scope="workspace", capability=CAP_READ,
    response=Obj({**_ENVIRONMENT, "tables": Arr(Obj({}, additional=True))}, additional=True),
    errors=_READ_ERRORS,
    description="取代旧 ``/datasource/read`` 的 ``operation=schema-columns``。",
    legacy=("POST /api/dataagent/datasource/read",),
)
def get_source_columns(req: V1Request) -> dict:
    with translated():
        return _read(req, {"operation": "schema-columns"})


@route(
    "GET", f"{_TABLES}/{{table}}/values", operation_id="getSourceTableValues",
    summary="读取一张表里若干列的去重取值", tags=(TAG,), scope="workspace", capability=CAP_READ,
    query={
        "columns": Str(required=True, description="列名，多个用逗号分隔"),
        "limit": Int(default=1000, ge=1, le=_MAX_ROWS, description="最多返回的取值个数（上限 1000）"),
    },
    response=_ROWS,
    errors=(*_READ_ERRORS, "QUERY_VALIDATION_FAILED", "RATE_LIMITED"),
    description="取代旧 ``/datasource/read`` 的 ``operation=values``。",
    legacy=("POST /api/dataagent/datasource/read",),
)
def get_source_table_values(req: V1Request) -> dict:
    names = [name.strip() for name in str(req.params["columns"]).split(",") if name.strip()]
    with translated(), _admitted():
        return _read(req, {
            "operation": "values", "dataset": req.path_params["table"], "columns": names, "limit": req.params["limit"],
        })


@route(
    "GET", f"{_TABLES}/{{table}}/count", operation_id="countSourceTable",
    summary="统计一张表的行数", tags=(TAG,), scope="workspace", capability=CAP_READ, response=_ROWS,
    errors=(*_READ_ERRORS, "QUERY_VALIDATION_FAILED", "RATE_LIMITED"),
    description="取代旧 ``/datasource/read`` 的 ``operation=count``。",
    legacy=("POST /api/dataagent/datasource/read",),
)
def count_source_table(req: V1Request) -> dict:
    with translated(), _admitted():
        return _read(req, {"operation": "count", "dataset": req.path_params["table"]})


@route(
    "POST", f"{_TABLES}:schema-snapshot", operation_id="snapshotSourceSchema",
    summary="一次读取多张表的结构、索引和建表语句", tags=(TAG,), scope="workspace", capability=CAP_READ,
    body=Obj({
        "tables": Arr(Str(), description="表名清单；不传则读取全部表"),
        "columns_only": Bool(default=False, description="只读列结构，不统计行数、不探测索引和建表语句"),
    }, additional=False),
    response=Obj({
        "tables": Arr(Obj({"table": Str()}, additional=True, description="每张表一项；读取失败的表带 error")),
        "table_count": Int(),
        "elapsed_ms": Int(),
    }, additional=True),
    errors=("SOURCE_NOT_FOUND", "SOURCE_DISABLED", "QUERY_FAILED", "SOURCE_UNAVAILABLE"),
    legacy=("POST /api/dataagent/databases/schema-snapshot",),
)
def snapshot_source_schema(req: V1Request) -> dict:
    tables = req.body.get("tables")
    with translated():
        result = db_svc.schema_snapshot(
            _resolved(req).row["db_ref"], [str(name) for name in tables] if tables is not None else None,
            columns_only=bool(req.body["columns_only"]),
        )
    if result.get("ok") is False:
        raise _sql_failure(result)
    return _without_ok(result)


@route(
    "GET", f"{_TABLES}:search", operation_id="searchSourceTables", summary="按表名搜索",
    tags=(TAG,), scope="workspace", capability=CAP_READ,
    query={"q": Str(required=True, description="表名包含的文字"), "top_k": Int(default=10, ge=0, le=1000)},
    response=Obj({"results": Arr(Obj({}, additional=True)), "query": Str()}, additional=True),
    errors=("SOURCE_NOT_FOUND", "SOURCE_DISABLED", "QUERY_FAILED", "SOURCE_UNAVAILABLE"),
    legacy=("GET /api/dataagent/databases/search",),
)
def search_source_tables(req: V1Request) -> dict:
    with translated():
        result = db_svc.search_tables(_resolved(req).row["db_ref"], req.params["q"], req.params["top_k"])
    if result.get("ok") is False:
        raise _sql_failure(result)
    return _without_ok(result)


@route(
    "GET", f"{_SOURCE}/catalog:schema-gap", operation_id="analyzeSourceSchemaGap",
    summary="检查数仓的各个分层里是否都有表", tags=(TAG,), scope="workspace", capability=CAP_READ,
    query={
        "business": Str(default="", description="业务线，只用于回显"),
        "layers": Str(default="ODS,DWD,DWS,ADS", description="要检查的分层，逗号分隔"),
    },
    response=Obj({
        "business": Str(),
        "gap": Obj({}, description="每个分层一项：count、tables、missing"),
        "total_tables": Int(),
    }, additional=True),
    errors=("SOURCE_NOT_FOUND", "SOURCE_DISABLED", "QUERY_FAILED", "SOURCE_UNAVAILABLE"),
    legacy=("GET /api/dataagent/databases/schema-gap",),
)
def analyze_source_schema_gap(req: V1Request) -> dict:
    with translated():
        result = db_svc.schema_gap_analysis(_resolved(req).row["db_ref"], req.params["business"], req.params["layers"])
    if result.get("ok") is False:
        raise _sql_failure(result)
    return _without_ok(result)


# ---------------------------------------------------------------------------
# SQL
# ---------------------------------------------------------------------------

_EXECUTE_BODY = Obj({
    "sql": Str(required=True),
    "params": Any_(nullable=True, description="绑定参数"),
    "limit": Int(default=100, le=_SQL_MAX_ROWS, description="返回的行数上限；不大于 0 表示按服务端上限"),
}, additional=False)
_PREVIEW_BODY = Obj({
    "sql": Str(required=True),
    "mode": Str(default="explain", enum=("explain", "static"),
                description="explain 向数据源要执行计划（需要连接）；static 只在服务端做只读校验，不连数据源"),
}, additional=False)


@route(
    "POST", f"{_SQL}:execute", operation_id="executeSql", summary="在数据源上执行一条只读 SQL",
    tags=(TAG_SQL,), scope="workspace", capability=CAP_READ, body=_EXECUTE_BODY, response=_ROWS,
    errors=(*_SQL_ERRORS, "RATE_LIMITED"),
    description=(
        "数据库拒绝这条 SQL 时返回 422 QUERY_FAILED，数据库的报错原文在 message 里，方便改正 SQL。"
        "取代旧 ``/sql/run``（业务库）、``/datasource/query`` 和 ``/datasource/read`` 的 ``operation=query``。"
    ),
    legacy=("POST /api/dataagent/sql/run", "POST /api/dataagent/datasource/query", "POST /api/dataagent/datasource/read"),
)
def execute_sql(req: V1Request) -> dict:
    source_id, sql, params = req.path_params["source_id"], req.body["sql"], req.body.get("params")
    with translated(), _admitted():
        if params is None:
            result = sql_svc.run_sql("", sql, req.body["limit"], workspace_id=req.workspace_id, role="business",
                                     source_id=source_id)
        else:
            result = svc.query_source(source_id, sql, params, req.body["limit"])
    _log_bypass_query(req.workspace_id, sql, result)
    if result.get("ok") is False:
        raise _sql_failure(result)
    return result


@route(
    "POST", f"{_SQL}:preview", operation_id="previewSql", summary="预检一条 SQL：要执行计划，或只做只读校验",
    tags=(TAG_SQL,), scope="workspace", capability=CAP_READ, body=_PREVIEW_BODY, response=_EXPLAIN,
    errors=_SQL_ERRORS,
    description="取代旧 ``/sql/explain`` 和 ``/datasource/read`` 的 ``operation=preflight``、``operation=validate``。",
    legacy=("POST /api/dataagent/sql/explain", "POST /api/dataagent/datasource/read"),
)
def preview_sql(req: V1Request) -> dict:
    source_id, sql = req.path_params["source_id"], req.body["sql"]
    with translated():
        if req.body["mode"] == "static":
            return _read(req, {"operation": "validate", "sql": sql})
        result = sql_svc.explain_sql("", sql, workspace_id=req.workspace_id, role="business", source_id=source_id)
    if result.get("ok") is False:
        raise _sql_failure(result)
    return result


@route(
    "POST", "/v1/workspaces/{workspace_id}/metadata-sql:execute", operation_id="executeMetadataSql",
    summary="只读查询这个工作空间自己的元数据库", tags=(TAG_SQL,), scope="workspace",
    capability=CAP_METADATA_READ,
    body=Obj({"sql": Str(required=True), **_EXECUTE_BODY.properties}, additional=False),
    response=Obj({
        "ok": Bool(),
        "rows": Arr(Arr(Any_()), description="结果行；每行是一个数组，顺序与 columns 一致"),
        "columns": Arr(Str()),
        "truncated": Bool(),
        "row_count": Int(),
        "elapsed_ms": Int(nullable=True),
        "db_ref": Str(description="元数据库的连接引用，不含凭据"),
        "workspace_id": Str(),
    }, additional=False),
    errors=("QUERY_FAILED", "METADATA_UNAVAILABLE", "WORKSPACE_BUSINESS_NOT_BOUND", "DB_REF_NOT_ALLOWED",
            "WORKSPACE_CONTEXT_ERROR"),
    description="取代旧 ``/sql/run`` 的 ``role=metadata`` 用法。",
    legacy=("POST /api/dataagent/sql/run",),
)
def execute_metadata_sql(req: V1Request) -> dict:
    sql, limit = req.body["sql"], req.body["limit"]
    with translated():
        result = sql_svc.run_sql("", sql, limit, workspace_id=req.workspace_id, role="metadata")
    _log_bypass_query(req.workspace_id, sql, result)
    if result.get("ok") is False:
        raise _sql_failure(result, unavailable=METADATA_UNAVAILABLE.code)
    return result


@route(
    "POST", "/v1/workspaces/{workspace_id}/metadata-sql:preview", operation_id="previewMetadataSql",
    summary="预检一条写给元数据库的 SQL", tags=(TAG_SQL,), scope="workspace", capability=CAP_METADATA_READ,
    body=Obj({"sql": Str(required=True)}, additional=False),
    response=Obj({"ok": Bool(), **_EXPLAIN.properties, "workspace_id": Str()}, additional=False),
    errors=("QUERY_FAILED", "METADATA_UNAVAILABLE", "WORKSPACE_BUSINESS_NOT_BOUND", "DB_REF_NOT_ALLOWED",
            "WORKSPACE_CONTEXT_ERROR"),
    description="取代旧 ``/sql/explain`` 的 ``role=metadata`` 用法。",
    legacy=("POST /api/dataagent/sql/explain",),
)
def preview_metadata_sql(req: V1Request) -> dict:
    with translated():
        result = sql_svc.explain_sql("", req.body["sql"], workspace_id=req.workspace_id, role="metadata")
    if result.get("ok") is False:
        raise _sql_failure(result, unavailable=METADATA_UNAVAILABLE.code)
    return result
