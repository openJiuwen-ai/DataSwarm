# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""/v1 的接口登记、地址匹配和请求分发。

每个接口用 :func:`route` 显式登记：方法、地址、查询参数、请求体和响应的形状、需要的能力、
是否属于某个工作空间、有没有副作用，以及它取代了哪些旧地址。没有登记的地址一律 404，
不存在按前缀兜底的路由。

一次请求按固定的顺序检查，任何一步不过都不会执行后面的步骤：

1. 地址匹配到唯一一个接口；
2. 调用方持有这个接口需要的能力；
3. 路径里的工作空间存在，并把它设为这次请求的工作空间上下文；
4. 查询参数和请求体符合声明（未声明的字段 422）；
5. 有副作用的 ``POST`` 带了 ``Idempotency-Key``，并且不是同一把键的另一个请求；
6. 执行接口，结果放进成功 envelope，并回显实际生效的 ``workspace_id``。
"""

from __future__ import annotations

import contextvars
import dataclasses
import hmac
import ipaddress
import json
import logging
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import unquote

from ...engine.common import workspace_context
from ...engine.common.redact import mask_sensitive
from ..internal_auth import get_struct_change_token
from . import idempotency, paging, pins
from .errors import (
    ACCESS_DENIED,
    AUTHENTICATION_FAILED,
    IDEMPOTENCY_STORE_UNAVAILABLE,
    INTERNAL_ERROR,
    INVALID_JSON,
    METHOD_NOT_ALLOWED,
    NOT_FOUND,
    PAYLOAD_TOO_LARGE,
    UNSUPPORTED_MEDIA_TYPE,
    VALIDATION_FAILED,
    WORKSPACE_NOT_FOUND,
    ApiError,
    lookup,
)
from .request import EventStream, V1Request, V1Response, trace_id_from_headers
from .schema import Field, Int, Issue, Obj, OneOf, Str, validate

logger = logging.getLogger(__name__)

#: 没有单独声明上限的接口，请求体最多 1 MiB
DEFAULT_MAX_BODY_BYTES = 1024 * 1024
#: 任何接口的请求体都不能超过这个大小（文档上传的 JSON 带 Base64 编码，上限留到 64 MiB）
ABSOLUTE_MAX_BODY_BYTES = 64 * 1024 * 1024

Handler = Callable[[V1Request], dict[str, Any]]

_PATH_PARAM = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}(?::([A-Za-z][A-Za-z0-9-]*))?")
_ACTION_SUFFIX = re.compile(r"\}:[A-Za-z][A-Za-z0-9-]*$")
#: 能力名的动作后缀：这些能力只允许读，不能单独保护会改状态的接口
_READ_ONLY_ACTIONS = frozenset({"read", "metadata-read"})


@dataclass(frozen=True)
class Operation:
    """一个正式接口。

    Attributes:
        method: HTTP 方法，大写。
        path: 地址模板，例如 ``/v1/workspaces/{workspace_id}/data-sources``。
        operation_id: OpenAPI 里的 ``operationId``，全局唯一。
        summary: 一句话用途。
        handler: 处理函数，接收 :class:`V1Request``，返回成功 envelope 里的 ``data``。
        tags: OpenAPI 分组。
        capability: 需要的能力；``None`` 表示任何调用方都可以调用。
        scope: ``workspace`` 表示地址里有 ``{workspace_id}``，``none`` 表示不属于某个工作空间。
        release: ``required`` 表示这是知识消费接口：请求必须显式带 ``release_id``（GET 在查询参数、
            有请求体的在请求体里），路由统一解析 Release 归属与状态，并核验与 Session 绑定一致，
            之后处理函数才能执行；失败时不触碰任何数据面。``optional``（F_44）表示可活读：携带时
            走相同校验，缺失时保持空、处理函数按 Working Copy 实时读（企业实例
            ``DATASWARM_REQUIRE_RELEASE`` 缺失即拒绝）。空串表示与 Release 无关。
        query: 声明的查询参数。
        body: 请求体的形状；``None`` 表示这个接口不接受请求体。
        side_effects: 是否有副作用。有副作用的 ``POST`` 必须带 ``Idempotency-Key``。
        success_status: 成功时的状态码。
    also_returns: 处理函数有时会改用的其他成功状态码（通过 ``V1Request.response_status``），
        只用于文档；例如声明 202 的接口在当场完成时返回 200。
        response: 成功响应里 ``data`` 的形状。
        legacy: 这个接口取代的旧地址，写成 ``"METHOD /path"``。
        errors: 除通用错误之外，这个接口会返回的稳定错误码。
        listed: 是否为列表接口（自动获得 ``page_size`` 和 ``page_token`` 两个参数）。
        page_size: 列表接口的默认和最大每页条数；非列表接口是 ``(0, 0)``。
        max_body_bytes: 请求体上限；``None`` 表示用默认上限。
        description: 补充说明。
        binary_media_type: 非空表示请求体是二进制流而不是 JSON（例如 Release 包 ZIP 上传），
            路由校验 Content-Type 与大小上限后把原始字节交给处理函数。
        security: 认证方式：``local``（个人版本机调用）或 ``instance``（只接受带实例令牌的本机调用）。
        guard: 接口自己的准入检查，在解析请求参数之前执行；拒绝时抛出 :class:`ApiError`。
            例如实例设置接口核对请求来自哪个页面，不让未受信任的调用方先拿到参数校验的结果。
    """

    method: str
    path: str
    operation_id: str
    summary: str
    handler: Handler
    tags: tuple[str, ...] = ()
    capability: str | None = None
    scope: str = "none"
    release: str = ""
    query: dict[str, Field] = dataclasses.field(default_factory=dict)
    body: Field | OneOf | None = None
    side_effects: bool = False
    success_status: int = 200
    also_returns: tuple[int, ...] = ()
    guard: Callable[[V1Request], None] | None = None
    response: Field = dataclasses.field(default_factory=lambda: Obj({}))
    legacy: tuple[str, ...] = ()
    errors: tuple[str, ...] = ()
    listed: bool = False
    page_size: tuple[int, int] = (paging.DEFAULT_PAGE_SIZE, 200)
    max_body_bytes: int | None = None
    description: str = ""
    binary_media_type: str = ""
    security: str = "local"
    streaming: bool = False

    @property
    def path_params(self) -> list[str]:
        """Names of the parameters in the address, in order."""
        return [found.group(1) for found in _PATH_PARAM.finditer(self.path)]


def compile_path(template: str) -> re.Pattern[str]:
    """Compile an address template into a regular expression with one named group per parameter."""
    if not template.startswith("/v1/") or template != template.rstrip("/") or "//" in template:
        raise ValueError(f"/v1 path must start with /v1/ and have no trailing or doubled slash: {template}")
    pattern = ""
    for segment in template.split("/")[1:]:
        found = _PATH_PARAM.fullmatch(segment)
        if found:
            name, action = found.group(1), found.group(2)
            # 编号里可以带冒号：动作是这一段里最后一次出现的「:动作」，所以编号用贪婪匹配
            pattern += f"/(?P<{name}>[^/]+)" if not action else f"/(?P<{name}>[^/]+):{re.escape(action)}"
        else:
            if "{" in segment or "}" in segment or segment in ("", ".", ".."):
                raise ValueError(f"invalid path segment {segment!r} in {template}")
            pattern += "/" + re.escape(segment)
    return re.compile("^" + pattern + "$")


class Router:
    """全部已登记的 ``/v1`` 接口。"""

    def __init__(self) -> None:
        self._routes: list[tuple[Operation, re.Pattern[str], int]] = []

    def add(self, operation: Operation) -> Operation:
        """Register ``operation``.

        Raises:
            ValueError: When the method and path, or the operation id, are already registered, or
                when the declaration is inconsistent.
        """
        if (operation.method, operation.path) in {(op.method, op.path) for op, _, _ in self._routes}:
            raise ValueError(f"route already registered: {operation.method} {operation.path}")
        if operation.operation_id in {op.operation_id for op, _, _ in self._routes}:
            raise ValueError(f"operation_id already registered: {operation.operation_id}")
        names = set(operation.path_params)
        if ("workspace_id" in names) != (operation.scope == "workspace"):
            raise ValueError(f"{{workspace_id}} belongs to workspace-scoped routes only: {operation.path}")
        if names & set(operation.query):
            raise ValueError(f"parameters declared both in path and query: {sorted(names & set(operation.query))}")
        if (operation.method in {"POST", "PATCH", "PUT"} and operation.body is None
                and not operation.binary_media_type and operation.side_effects):
            raise ValueError(f"write route without a body declaration: {operation.method} {operation.path}")
        if (operation.side_effects or operation.method in {"PUT", "PATCH", "DELETE"}) and operation.capability:
            action = operation.capability.rsplit(":", 1)[-1]
            if action in _READ_ONLY_ACTIONS:
                raise ValueError(
                    f"state-changing route cannot rely on read-only capability {operation.capability!r}: "
                    f"{operation.method} {operation.path}"
                )
        if operation.security not in {"local", "instance"}:
            raise ValueError(f"unknown security mode {operation.security!r}: {operation.method} {operation.path}")
        if operation.streaming and operation.method != "GET":
            raise ValueError(f"only GET routes may stream: {operation.method} {operation.path}")
        if operation.release not in {"", "required", "optional"}:
            raise ValueError(f"release must be \"\", \"required\" or \"optional\": {operation.method} {operation.path}")
        for status in operation.also_returns:
            if not isinstance(status, int) or isinstance(status, bool) or not 200 <= status < 300:
                raise ValueError(f"also_returns must list 2xx statuses, got {status!r}: {operation.method} {operation.path}")
        for entry in operation.legacy:
            parts = entry.split(" ", 1) if isinstance(entry, str) else []
            if len(parts) != 2 or parts[0] not in {"GET", "POST", "PUT", "PATCH", "DELETE"} or not parts[1].startswith("/"):
                raise ValueError(f"legacy routes are written \"METHOD /path\", got {entry!r}: {operation.method} {operation.path}")
        pattern = compile_path(operation.path)
        self._routes.append((operation, pattern, len(names)))
        # 参数少的地址更具体：/analyses/efforts 不会被 /analyses/{analysis_id} 抢走。
        # 参数个数相同时带动作的优先：编号里可以带冒号，/{source_id}:probe 必须排在 /{source_id} 前面
        self._routes.sort(key=lambda item: (item[2], 0 if _ACTION_SUFFIX.search(item[0].path) else 1))
        return operation

    def operations(self) -> list[Operation]:
        """Return every registered operation in a stable order."""
        return sorted((op for op, _, _ in self._routes), key=lambda op: (op.path, op.method))

    def match(self, method: str, path: str) -> tuple[Operation, dict[str, str]]:
        """Find the operation that serves ``method path``.

        Args:
            method: HTTP method, upper-case.
            path: Request path without the query string.

        Returns:
            The operation and its decoded path parameters.

        Raises:
            ApiError: ``NOT_FOUND`` when no path matches, ``METHOD_NOT_ALLOWED`` when the path
                belongs to other methods only.
        """
        allowed: set[str] = set()
        for operation, pattern, _count in self._routes:
            found = pattern.match(path)
            if not found:
                continue
            if operation.method != method:
                allowed.add(operation.method)
                continue
            return operation, {name: unquote(value) for name, value in found.groupdict().items()}
        if allowed:
            raise ApiError(METHOD_NOT_ALLOWED.code, headers={"Allow": ", ".join(sorted(allowed))})
        raise ApiError(NOT_FOUND.code, "接口不存在")


ROUTER = Router()


def route(method: str, path: str, *, operation_id: str, summary: str, **options: Any) -> Callable[[Handler], Handler]:
    """Register the decorated function as a ``/v1`` operation.

    Args:
        method: HTTP method.
        path: Address template.
        operation_id: Globally unique ``operationId``.
        summary: One-line purpose.
        **options: Other :class:`Operation` members.

    Returns:
        The decorated handler.
    """
    method = method.upper()
    if options.pop("listed", False):
        query = dict(options.get("query") or {})
        default_size, max_size = options.get("page_size") or (paging.DEFAULT_PAGE_SIZE, 200)
        query.setdefault("page_size", Int(ge=1, default=default_size,
                                          description=f"每页条数；超过上限时按上限（{max_size}）处理"))
        query.setdefault("page_token", Str(description="上一页响应里的 next_page_token；第一页不传"))
        options["query"] = query
        options["listed"] = True
        options["page_size"] = (default_size, max_size)
    else:
        options["listed"] = False
        options["page_size"] = (0, 0)

    def decorate(handler: Handler) -> Handler:
        ROUTER.add(Operation(method, path, operation_id, summary, handler, **options))
        return handler

    return decorate


# ---------------------------------------------------------------------------
# 分发
# ---------------------------------------------------------------------------


def _issues(issues: list[Issue]) -> dict[str, Any]:
    return {"fields": [{"name": issue.name, "reason": issue.reason, "message": issue.message} for issue in issues]}


def _redact(value: Any) -> Any:
    if isinstance(value, str):
        return mask_sensitive(value)
    if isinstance(value, dict):
        return {key: _redact(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_redact(item) for item in value]
    return value


def error_response(request: V1Request, error: ApiError) -> V1Response:
    """Build the error envelope of ``error`` for ``request``."""
    registered = lookup(error.code)
    payload: dict[str, Any] = {
        "request_id": request.request_id,
        "trace_id": request.trace_id,
        "error": {
            "code": error.code,
            "message": mask_sensitive(error.message) or (registered.message if registered else ""),
            "retryable": error.can_retry,
        },
    }
    if error.details:
        payload["error"]["details"] = _redact(error.details)
    return V1Response(error.status, payload, dict(error.headers))


def dispatch(request: V1Request) -> V1Response:
    """Serve one ``/v1`` request. This is the only entry point of the formal API.

    The HTTP layer and in-process callers both come through here, so they share identity,
    validation, idempotency and error envelopes.

    Args:
        request: The request; ``method``, ``path`` and the fields filled by the transport must be set.

    Returns:
        The response, in the success or the error envelope. A client that disconnected is reported
        by re-raising the connection error for the HTTP layer.
    """
    try:
        return _dispatch(request)
    except ApiError as error:
        if error.status >= 500:
            logger.warning("[v1] %s %s -> %s: %s", request.method, request.path, error.code, error.message)
        return error_response(request, error)
    except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
        raise
    except Exception:
        logger.exception("[v1] 处理请求时出错：%s %s request_id=%s", request.method, request.path, request.request_id)
        return error_response(request, ApiError(INTERNAL_ERROR.code))


def _dispatch(request: V1Request) -> V1Response:
    request.trace_id = trace_id_from_headers(request.headers)
    operation, path_params = ROUTER.match(request.method, request.path)
    request.operation = operation
    request.path_params = path_params
    if not request.principal.allows(operation.capability):
        raise ApiError(ACCESS_DENIED.code, "没有权限执行这个操作", {"operation": operation.operation_id})
    if operation.security == "instance":
        _check_instance_caller(request)
    if operation.guard is not None:
        operation.guard(request)

    values, issues = _validate_query(operation, request)
    if issues:
        raise ApiError(VALIDATION_FAILED.code, "查询参数校验失败", _issues(issues))
    request.params = values
    request.pager = paging.Pager.from_request(
        values,
        default_size=operation.page_size[0] or paging.DEFAULT_PAGE_SIZE,
        max_size=operation.page_size[1] or 1,
        filters={key: item for key, item in values.items() if key not in ("page_size", "page_token")},
    )

    token = None
    if operation.scope == "workspace":
        token = _enter_workspace(request, path_params["workspace_id"])
    try:
        request.body = _validate_body(operation, request)
        if operation.release == "required":
            pins.enter(request)
        elif operation.release == "optional":
            pins.enter_optional(request)
        if operation.method == "POST" and operation.side_effects:
            return _idempotent(request, operation)
        if operation.streaming:
            stream = operation.handler(request)
            if not isinstance(stream, EventStream):
                raise TypeError(f"{operation.operation_id} must return EventStream, got {type(stream).__name__}")
            return V1Response(200, {}, headers={"X-Request-Id": request.request_id}, stream=stream)
        return _success(request, operation, operation.handler(request))
    finally:
        if token is not None:
            workspace_context.reset(token)


def _check_instance_caller(request: V1Request) -> None:
    """Only a loopback caller that presents the instance token may use host-only operations.

    Raises:
        ApiError: ``ACCESS_DENIED`` for a remote caller, ``AUTHENTICATION_FAILED`` for a missing or
            wrong token.
    """
    try:
        loopback = ipaddress.ip_address(request.client_address.strip("[]")).is_loopback
    except ValueError:
        loopback = False
    if not loopback:
        raise ApiError(ACCESS_DENIED.code, "这个接口只接受来自本机的调用")
    supplied = request.header("x-jiuwen-struct-change-token")
    if not supplied or not hmac.compare_digest(get_struct_change_token(), supplied):
        raise ApiError(AUTHENTICATION_FAILED.code, "实例令牌无效")


def _success(request: V1Request, operation: Operation, data: Any) -> V1Response:
    if not isinstance(data, dict):
        raise TypeError(f"{operation.operation_id} must return a dict, got {type(data).__name__}")
    if operation.scope == "workspace":
        data.setdefault("workspace_id", request.workspace_id)
    status = operation.success_status if request.response_status is None else request.response_status
    if not isinstance(status, int) or isinstance(status, bool) or not 200 <= status < 300:
        raise TypeError(f"{operation.operation_id} chose a success status outside 2xx: {status!r}")
    return V1Response(status, {
        "request_id": request.request_id, "trace_id": request.trace_id, "data": data,
    })


def _validate_query(operation: Operation, request: V1Request) -> tuple[dict[str, Any], list[Issue]]:
    issues: list[Issue] = []
    values: dict[str, Any] = {}
    for name, spec in operation.query.items():
        supplied = request.query.get(name, [])
        if not supplied:
            if spec.has_default():
                values[name] = spec.default
            elif spec.required:
                issues.append(Issue(name, "missing", "缺少必填的查询参数"))
            continue
        if len(supplied) > 1:
            issues.append(Issue(name, "repeated", "这个查询参数只能出现一次"))
            continue
        values[name], found = validate(spec, supplied[0], name, coerce=True)
        issues.extend(found)
    for name in request.query:
        if name not in operation.query:
            issues.append(Issue(name, "unknown_parameter", "接口不接受这个查询参数"))
    if issues:
        return {}, issues
    values.update({key: item for key, item in request.path_params.items() if key != "workspace_id"})
    return values, []


def _validate_body(operation: Operation, request: V1Request) -> Any:
    raw = request.raw_body or b""
    limit = DEFAULT_MAX_BODY_BYTES if operation.max_body_bytes is None else operation.max_body_bytes
    if len(raw) > limit:
        raise ApiError(PAYLOAD_TOO_LARGE.code, f"请求体超过这个接口的上限（{limit} 字节）", {"limit_bytes": limit})
    if operation.binary_media_type:
        if not raw:
            return b""
        content_type = request.header("content-type").split(";", 1)[0].strip().lower()
        if content_type != operation.binary_media_type:
            raise ApiError(UNSUPPORTED_MEDIA_TYPE.code, f"请求体必须使用 {operation.binary_media_type}")
        return raw
    if not raw.strip():
        if operation.body is None:
            return {}
        if isinstance(operation.body, Field) and operation.body.type == "object":
            return _check(operation.body, {})
        raise ApiError(VALIDATION_FAILED.code, "请求体不能为空")
    content_type = request.header("content-type").split(";", 1)[0].strip().lower()
    if content_type != "application/json":
        raise ApiError(UNSUPPORTED_MEDIA_TYPE.code)
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise ApiError(INVALID_JSON.code) from exc
    if operation.body is None:
        if parsed is None or parsed == {}:
            return {}
        if isinstance(parsed, dict):
            # 指名道姓地说出多出来的字段，和带请求体的接口一致
            raise ApiError(VALIDATION_FAILED.code, "这个接口不接受请求体", _issues(
                [Issue(f"body.{name}", "unknown_field", "这个接口不接受请求体") for name in parsed]))
        raise ApiError(VALIDATION_FAILED.code, "这个接口不接受请求体")
    return _check(operation.body, parsed)


def _check(spec: Field | OneOf, value: Any) -> Any:
    cleaned, issues = validate(spec, value, "body")
    if issues:
        raise ApiError(VALIDATION_FAILED.code, "请求体校验失败", _issues(issues))
    return cleaned


def _enter_workspace(request: V1Request, workspace_id: str) -> contextvars.Token[str | None]:
    """Make ``workspace_id`` the workspace of this request and return the token that undoes it.

    The workspace is resolved once here; handlers read it through ``workspace_context.current_workspace()``.

    Raises:
        ApiError: ``WORKSPACE_NOT_FOUND`` when no workspace has this id, ``INTERNAL_ERROR`` when the
            registry itself cannot be read.
    """
    try:
        token = workspace_context.set_current(workspace_id)
    except workspace_context.WorkspaceNotFound as exc:
        raise ApiError(WORKSPACE_NOT_FOUND.code, f"工作空间 {workspace_id!r} 不存在") from exc
    except workspace_context.WorkspaceContextError as exc:
        logger.exception("[v1] 解析工作空间失败")
        raise ApiError(INTERNAL_ERROR.code) from exc
    request.workspace_id = workspace_context.current_workspace().workspace_id
    return token


def _release(request: V1Request, store: idempotency.IdempotencyStore, storage: str, digest: str) -> None:
    """Give up the ``in_progress`` claim of ``storage`` so that the same key can be used again."""
    try:
        store.release(storage, digest)
    except Exception:
        logger.exception("[v1] 幂等记录无法释放：%s %s request_id=%s", request.method, request.path, request.request_id)


def _record(request: V1Request, store: idempotency.IdempotencyStore, storage: str, digest: str, status: int,
            body: dict[str, Any]) -> None:
    """Store the final response of a claimed key.

    This runs after the operation is over, so a store that cannot take the result does not change the
    answer: the caller still gets it. The claim is given up instead, so a retry with the same key runs
    the operation again rather than seeing ``in_progress`` until the claim goes stale.
    """
    try:
        store.finish(storage, digest, status, body)
    except Exception:
        logger.exception("[v1] 幂等记录写入失败，这个键不会被重放：%s %s request_id=%s",
                         request.method, request.path, request.request_id)
        _release(request, store, storage, digest)


def _idempotent(request: V1Request, operation: Operation) -> V1Response:
    key = idempotency.validate_key(request.header("idempotency-key"))
    digest = idempotency.request_digest({
        "operation": operation.operation_id, "path": request.path_params, "query": request.params, "body": request.body,
    })
    storage = idempotency.storage_key(
        request.principal.principal_id, request.workspace_id, operation.operation_id, key,
    )
    store = get_store()
    try:
        claimed = store.begin(storage, digest, time.time())
        record = None if claimed else store.get(storage)
    except Exception:
        # 读不了或登记不了记录时不执行写操作：没有记录，重试就可能把写操作再做一遍
        logger.exception("[v1] 幂等记录不可用：%s %s request_id=%s", request.method, request.path, request.request_id)
        raise ApiError(IDEMPOTENCY_STORE_UNAVAILABLE.code) from None
    if not claimed:
        if record is None or record.digest != digest:
            raise ApiError(idempotency.IDEMPOTENCY_CONFLICT.code, details={"field": "Idempotency-Key"})
        if record.state != "done" or record.body is None:
            raise ApiError(idempotency.IDEMPOTENCY_IN_PROGRESS.code)
        replay = dict(record.body)
        replay["request_id"], replay["trace_id"] = request.request_id, request.trace_id
        return V1Response(record.status, replay, {"Idempotency-Replayed": "true"})
    try:
        response = _success(request, operation, operation.handler(request))
    except ApiError as error:
        # 可以重试的失败不记成结果：调用方带着同一把键重试时应当重新执行
        if error.can_retry:
            _release(request, store, storage, digest)
        else:
            _record(request, store, storage, digest, error.status, error_response(request, error).body)
        raise
    except Exception:
        _release(request, store, storage, digest)
        raise
    _record(request, store, storage, digest, response.status, response.body)
    return response


_STORE: idempotency.IdempotencyStore | None = None


def get_store() -> idempotency.IdempotencyStore:
    """Return the idempotency record store, creating the default file store on first use."""
    global _STORE
    if _STORE is None:
        from ...engine.common.paths import get_user_workspace_dir

        _STORE = idempotency.FileIdempotencyStore(get_user_workspace_dir() / "run" / "edke-idempotency")
    return _STORE


def set_store(store: idempotency.IdempotencyStore | None) -> None:
    """Replace the idempotency record store (``None`` restores the default file store)."""
    global _STORE
    _STORE = store
