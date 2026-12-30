# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""把业务层抛出的异常翻译成 ``/v1`` 的稳定错误。

业务层的异常带着自己的类型和错误码（工作空间上下文、连接器、指标……）。接口层不把它们
原样写进响应，而是在这里统一翻译：每种异常对应一个已登记的稳定错误码和 HTTP 状态，
说明文字经过脱敏。翻译不了的异常原样继续抛出，由路由记日志并返回 500。
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

from ...engine.access.connectors import errors as connector
from ...engine.common import workspace_context
from ...engine.storage.object_store import ObjectStoreError
from .errors import ACCESS_DENIED, OBJECT_STORAGE_UNAVAILABLE, WORKSPACE_NOT_FOUND, ApiError, define, lookup

WORKSPACE_CONTEXT_REQUIRED = define("WORKSPACE_CONTEXT_REQUIRED", 400, "需要先选定工作空间")
WORKSPACE_CONTEXT_ERROR = define("WORKSPACE_CONTEXT_ERROR", 400, "工作空间上下文无效")
WORKSPACE_BUSINESS_NOT_BOUND = define("WORKSPACE_BUSINESS_NOT_BOUND", 400, "这个工作空间还没有绑定业务数据库")
DB_REF_NOT_ALLOWED = define("DB_REF_NOT_ALLOWED", 400, "连接引用不属于这个工作空间")

SOURCE_DISABLED = define("SOURCE_DISABLED", 403, "数据源已经停用")
QUERY_VALIDATION_FAILED = define("QUERY_VALIDATION_FAILED", 422, "SQL 没有通过只读校验")
CAPABILITY_UNSUPPORTED = define("CAPABILITY_UNSUPPORTED", 422, "数据源不支持这项能力")
FILE_ACCESS_DENIED = define("FILE_ACCESS_DENIED", 400, "不能访问这个文件路径")
CONNECTOR_DEPENDENCY_MISSING = define(
    "CONNECTOR_DEPENDENCY_MISSING", 500, "服务端缺少访问这个数据源所需的驱动"
)
CONNECTOR_ERROR = define("CONNECTOR_ERROR", 400, "数据源返回了错误")

_WORKSPACE_CODES = {
    "WORKSPACE_CONTEXT_REQUIRED": WORKSPACE_CONTEXT_REQUIRED,
    "WORKSPACE_CONTEXT_ERROR": WORKSPACE_CONTEXT_ERROR,
    "WORKSPACE_BUSINESS_NOT_BOUND": WORKSPACE_BUSINESS_NOT_BOUND,
    "DB_REF_NOT_ALLOWED": DB_REF_NOT_ALLOWED,
    "WORKSPACE_NOT_FOUND": WORKSPACE_NOT_FOUND,
}
_CONNECTOR_CODES = {
    connector.SourceNotFoundError: ("SOURCE_NOT_FOUND", None),
    connector.SourceDisabledError: ("SOURCE_DISABLED", None),
    connector.CredentialUnavailableError: ("CREDENTIAL_UNAVAILABLE", None),
    connector.QueryValidationError: ("QUERY_VALIDATION_FAILED", None),
    connector.CapabilityUnsupportedError: ("CAPABILITY_UNSUPPORTED", None),
    connector.FileAccessError: ("FILE_ACCESS_DENIED", None),
    connector.ConnectorDependencyError: ("CONNECTOR_DEPENDENCY_MISSING", None),
    connector.ConnectorError: ("CONNECTOR_ERROR", None),
}


def translate(exc: BaseException) -> ApiError | None:
    """Translate a business exception into an :class:`ApiError`.

    Args:
        exc: The exception raised by a business module.

    Returns:
        The matching error, or ``None`` when the exception is not a known business failure
        (it is then a defect and must be logged as an internal error).
    """
    if isinstance(exc, ApiError):
        return exc
    if isinstance(exc, PermissionError):
        return ApiError(ACCESS_DENIED.code, str(exc))
    if isinstance(exc, ObjectStoreError):
        return ApiError(OBJECT_STORAGE_UNAVAILABLE.code, str(exc), retryable=True)
    if isinstance(exc, workspace_context.WorkspaceContextRequired):
        return ApiError(WORKSPACE_CONTEXT_REQUIRED.code, str(exc), {"workspaces": list(exc.workspace_ids)})
    if isinstance(exc, workspace_context.WorkspaceContextError):
        code = str(getattr(exc, "code", "") or "")
        if code in _WORKSPACE_CODES:
            return ApiError(code, str(exc))
        return ApiError(WORKSPACE_CONTEXT_ERROR.code, str(exc))
    for kind, (code, _unused) in _CONNECTOR_CODES.items():
        if isinstance(exc, kind):  # 按从具体到一般的顺序匹配
            return ApiError(code, str(exc))
    return None


@contextmanager
def translated() -> Iterator[None]:
    """Run a block, translating business exceptions raised inside it.

    Yields:
        Nothing; usage is ``with translated(): call_service()``.
    """
    try:
        yield
    except Exception as exc:
        error = translate(exc)
        if error is None:
            raise
        raise error from exc


def run(function: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """Call ``function`` and translate the business exceptions it raises."""
    with translated():
        return function(*args, **kwargs)


def check(result: dict[str, Any], *, default: str = "BAD_REQUEST") -> dict[str, Any]:
    """Return ``result`` when it reports success; otherwise raise its business failure.

    Many business functions report a failure inside their result (``{"ok": False, "error": ...}``)
    instead of raising. This turns such a result into an :class:`ApiError`.

    Args:
        result: A business result that carries ``ok``.
        default: The error code to use when the result names none.

    A business ``error_code`` that is not a registered code does not become the error of the response:
    the response uses ``default`` and carries the business code in ``details.business_code``.

    Returns:
        ``result`` when ``ok`` is not ``False``.

    Raises:
        ApiError: When ``ok`` is ``False``.
    """
    if result.get("ok") is not False:
        return result
    payload = {key: item for key, item in result.items() if key not in {"ok", "error", "error_code"}}
    code = str(result.get("error_code") or "")
    if code and lookup(code) is None:
        payload["business_code"] = code
        code = ""
    raise ApiError(code or default, str(result.get("error") or ""), payload)
