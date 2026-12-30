# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""/v1 接口的稳定错误码和错误对象。

每个错误码固定对应一个 HTTP 状态和「能否重试」；业务语义由 ``code`` 表达，调用方不要依赖
``message`` 的文字。这里登记的都是通用错误码，各业务域更具体的错误码在各自的域模块里登记
（见 :func:`define`）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class ErrorCode:
    """一个稳定错误码：名称、HTTP 状态、是否可重试和默认说明。"""

    code: str
    status: int
    retryable: bool
    message: str


_REGISTRY: dict[str, ErrorCode] = {}


def define(code: str, status: int, message: str, *, retryable: bool = False) -> ErrorCode:
    """登记一个错误码。同一个码可以被多个业务域重复登记，状态和「能否重试」必须一致。

    Args:
        code: 稳定错误码，大写加下划线。
        status: 对应的 HTTP 状态。
        message: 默认说明；抛错时可以换一个更具体的说明。
        retryable: 调用方原样重试是否有意义。

    Returns:
        登记后的错误码。

    Raises:
        ValueError: 这个码已经用不同的状态或不同的「能否重试」登记过。
    """
    entry = ErrorCode(code, status, retryable, message)
    previous = _REGISTRY.get(code)
    if previous is None:
        _REGISTRY[code] = entry
        return entry
    # 说明文字可以各域不同（先登记的为准）；状态和「能否重试」决定调用方的行为，必须一致
    if (previous.status, previous.retryable) != (entry.status, entry.retryable):
        raise ValueError(
            f"error code {code} is already defined with status {previous.status}/{previous.retryable}, "
            f"not {status}/{retryable}"
        )
    return previous


def lookup(code: str) -> ErrorCode | None:
    """Return the registered definition of ``code``, or ``None`` when it is not registered."""
    return _REGISTRY.get(code)


def all_codes() -> dict[str, ErrorCode]:
    """Return every registered error code, keyed by code."""
    return dict(_REGISTRY)


# ---------------------------------------------------------------------------
# 通用错误码（设计 02 §1.2、§8）
# ---------------------------------------------------------------------------

BAD_REQUEST = define("BAD_REQUEST", 400, "请求格式错误")
IDEMPOTENCY_KEY_REQUIRED = define("IDEMPOTENCY_KEY_REQUIRED", 400, "这个接口有副作用，必须在 Idempotency-Key 请求头里带幂等键")
INVALID_PAGE_TOKEN = define("INVALID_PAGE_TOKEN", 400, "page_token 无效，请从第一页重新读取")
INVALID_CONTENT_LENGTH = define("INVALID_CONTENT_LENGTH", 400, "Content-Length 请求头不是合法的长度")
INVALID_JSON = define("INVALID_JSON", 400, "请求体不是合法的 JSON")

AUTHENTICATION_FAILED = define("AUTHENTICATION_FAILED", 401, "未认证")
GRANT_INVALID = define("GRANT_INVALID", 401, "执行授权无效或已过期")

ACCESS_DENIED = define("ACCESS_DENIED", 403, "没有权限执行这个操作")

NOT_FOUND = define("NOT_FOUND", 404, "资源不存在或不在可见范围内")
WORKSPACE_NOT_FOUND = define("WORKSPACE_NOT_FOUND", 404, "工作空间不存在或不在可见范围内")
SOURCE_NOT_FOUND = define("SOURCE_NOT_FOUND", 404, "数据源不存在或不属于这个工作空间")
RELEASE_NOT_FOUND = define("RELEASE_NOT_FOUND", 404, "Release 不存在或不属于这个工作空间")
SESSION_NOT_FOUND = define("SESSION_NOT_FOUND", 404, "会话不存在或不在可见范围内")

METHOD_NOT_ALLOWED = define("METHOD_NOT_ALLOWED", 405, "这个地址不支持该请求方法")

REQUEST_TIMEOUT = define("REQUEST_TIMEOUT", 408, "请求超时", retryable=True)

IDEMPOTENCY_CONFLICT = define("IDEMPOTENCY_CONFLICT", 409, "同一个幂等键已经用于另一个不同的请求")
IDEMPOTENCY_IN_PROGRESS = define("IDEMPOTENCY_IN_PROGRESS", 409, "同一个幂等键的请求还在处理中", retryable=True)
SESSION_CLOSED = define("SESSION_CLOSED", 409, "会话已经关闭")
SESSION_RELEASE_UNBOUND = define("SESSION_RELEASE_UNBOUND", 409, "会话未固定语义版本，不能消费知识")
RELEASE_BINDING_MISMATCH = define("RELEASE_BINDING_MISMATCH", 409, "请求的语义版本与会话固定版本不一致")
RELEASE_REQUIRED = define("RELEASE_REQUIRED", 400, "知识消费请求必须显式携带 release_id")
RELEASE_REQUIRED_STRICT = define(
    "RELEASE_REQUIRED_STRICT", 403,
    "本实例已开启 DATASWARM_REQUIRE_RELEASE：无版本的活读消费被禁止，请求必须携带 release_id",
)
GENERATION_MISMATCH = define("GENERATION_MISMATCH", 409, "资源已经被别人更新，请重新读取后再提交")
RESOURCE_ID_CONFLICT = define("RESOURCE_ID_CONFLICT", 409, "这个编号已经被占用，不能静默替换")
RELEASE_BINDING_UNAVAILABLE = define("RELEASE_BINDING_UNAVAILABLE", 409, "Release 当前无法绑定目标 Workspace 的物理环境")
TASK_NOT_FOUND = define("TASK_NOT_FOUND", 404, "任务不存在或不在可见范围内")
ARTIFACT_NOT_FOUND = define("ARTIFACT_NOT_FOUND", 404, "制品不存在或不在可见范围内")
TASK_NOT_FINALIZABLE = define("TASK_NOT_FINALIZABLE", 409, "任务当前的状态不允许完成提交")
TASK_CONFLICT = define("TASK_CONFLICT", 409, "任务状态冲突")

PAYLOAD_TOO_LARGE = define("PAYLOAD_TOO_LARGE", 413, "请求体过大")

UNSUPPORTED_MEDIA_TYPE = define("UNSUPPORTED_MEDIA_TYPE", 415, "请求体必须使用 JSON")

VALIDATION_FAILED = define("VALIDATION_FAILED", 422, "请求字段校验失败")

RATE_LIMITED = define("RATE_LIMITED", 429, "请求过于频繁，请稍后重试", retryable=True)

INTERNAL_ERROR = define("INTERNAL_ERROR", 500, "处理请求时出错，详情见引擎日志")

SOURCE_UNAVAILABLE = define("SOURCE_UNAVAILABLE", 503, "数据源暂时不可达，可以重试", retryable=True)
CREDENTIAL_UNAVAILABLE = define("CREDENTIAL_UNAVAILABLE", 503, "凭据暂时不可用，可以重试", retryable=True)
GRAPH_UNAVAILABLE = define("GRAPH_UNAVAILABLE", 503, "图服务不可用，可以重试", retryable=True)
OBJECT_STORAGE_UNAVAILABLE = define(
    "OBJECT_STORAGE_UNAVAILABLE", 503, "对象存储不可用，可以重试", retryable=True
)
METADATA_UNAVAILABLE = define("METADATA_UNAVAILABLE", 503, "元数据库不可用，可以重试", retryable=True)
IDEMPOTENCY_STORE_UNAVAILABLE = define(
    "IDEMPOTENCY_STORE_UNAVAILABLE", 503, "暂时无法保存幂等记录，可以重试", retryable=True
)
SERVICE_UNAVAILABLE = define("SERVICE_UNAVAILABLE", 503, "服务暂时不可用，可以重试", retryable=True)
UPSTREAM_TIMEOUT = define("UPSTREAM_TIMEOUT", 504, "上游或执行超时，可以重试", retryable=True)

ARTIFACT_EXPIRED = define("ARTIFACT_EXPIRED", 410, "制品已过期，需要重新生成或导出")


@dataclass
class ApiError(Exception):
    """一个接口按契约拒绝或失败时抛出的错误，由路由统一写成错误 envelope。

    Attributes:
        code: 稳定错误码，必须已经登记。
        message: 给调用方看的说明，必须脱敏。
        details: 调用方可见的补充信息；不能放 SQL 参数、凭据、内部堆栈。
        headers: 随错误响应一起返回的请求头。
    """

    code: str
    message: str = ""
    details: dict[str, Any] = field(default_factory=dict)
    headers: dict[str, str] = field(default_factory=dict)
    retryable: bool | None = None

    def __post_init__(self) -> None:
        super().__init__(self.message or self.code)
        if lookup(self.code) is None:
            raise ValueError(f"unregistered error code: {self.code}")

    @property
    def status(self) -> int:
        """这个错误对应的 HTTP 状态。"""
        entry = lookup(self.code)
        assert entry is not None
        return entry.status

    @property
    def can_retry(self) -> bool:
        """原样重试是否有意义。"""
        entry = lookup(self.code)
        assert entry is not None
        return entry.retryable if self.retryable is None else self.retryable


def fail(code: str, message: str = "", **details: Any) -> ApiError:
    """Raise :class:`ApiError` with ``code``; keyword arguments become ``details``.

    Args:
        code: A registered error code.
        message: Caller-facing explanation; defaults to the code's registered message.
        **details: Caller-visible supplementary information.

    Raises:
        ApiError: Always.
    """
    raise ApiError(code, message, dict(details))
