# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""/v1 接口的一次请求和一次响应。

路由只认这里的 :class:`V1Request` 和 :class:`V1Response`：HTTP 层把浏览器的请求翻译成
``V1Request``，进程内的调用方直接构造 ``V1Request``，两者走同一段分发逻辑，所以得到同一个结果。
"""

from __future__ import annotations

import re
import secrets
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from typing import Any

_TRACE_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


@dataclass(frozen=True)
class Principal:
    """调用方的身份。个人版本机调用由本机身份适配器给出，持有全部能力。

    企业环境的身份来自验签后的 ExecutionGrant，由后续阶段接入；届时这里会增加工作负载标识、
    授权代次和资源范围，接口层的检查顺序不变。

    Attributes:
        principal_id: 主体的标识。
        kind: ``local`` 表示个人版本机用户。
        capabilities: 这个主体持有的能力；``*`` 表示全部。
    """

    principal_id: str
    kind: str = "local"
    capabilities: frozenset[str] = frozenset({"*"})

    def allows(self, capability: str | None) -> bool:
        """Return whether the principal holds ``capability`` (``None`` means the operation needs none)."""
        return capability is None or "*" in self.capabilities or capability in self.capabilities


LOCAL_PRINCIPAL = Principal("local-user")


def new_request_id() -> str:
    """Return a fresh request id."""
    return "req_" + secrets.token_hex(8)


def new_trace_id() -> str:
    """Return a fresh trace id."""
    return "tr_" + secrets.token_hex(8)


def trace_id_from_headers(headers: Mapping[str, str]) -> str:
    """Pick the trace id a caller passed in, or return a new one.

    A W3C ``traceparent`` header wins over ``X-Trace-Id``. Values with unexpected characters are
    ignored so that log lines and responses cannot be polluted through the header.
    """
    parent = headers.get("traceparent", "")
    parts = parent.split("-")
    if len(parts) == 4 and _TRACE_ID.match(parts[1]):
        return parts[1]
    supplied = headers.get("x-trace-id", "")
    return supplied if _TRACE_ID.match(supplied) else new_trace_id()


@dataclass
class V1Request:
    """一次 ``/v1`` 请求。路由在匹配到接口之后补全后面的字段，处理函数只读后面的字段。

    Attributes:
        method: HTTP 方法，大写。
        path: 请求的路径，不含查询串。
        query: 查询参数，同名参数出现多次时按顺序保留。
        headers: 请求头，名字统一成小写。
        raw_body: 请求体的原始字节；没有请求体时是空字节串。
        principal: 调用方身份。
        request_id: 这次请求的编号，原样出现在响应里。
        trace_id: 链路编号，原样出现在响应里。
        client_address: 调用方的网络地址；只接受本机调用的接口用它判断是不是回环地址。
        local_port: 服务端的监听端口；实例设置接口用它核对 Host 请求头，进程内调用时为 0。
        operation: 匹配到的接口。
        path_params: 路径里的参数，已经解码。
        params: 查询参数和路径参数，按声明校验并填好缺省值。
        body: 请求体，按声明校验并填好缺省值。
        workspace_id: 路径里的工作空间；不属于某个工作空间的接口为空。
        release_id: ``release="required"`` 的接口在通过解析与 pin 核验后填入的权威语义版本；
            其余接口为空字符串。处理函数只读这个值，不自行解析 active。
        pager: 列表接口的分页器。
        response_status: 处理函数给这一次响应指定的成功状态码；``None`` 表示用接口声明的那个。
            接口有时同步完成、有时转后台时用它区分，例如 200 和 202。
    """

    method: str
    path: str
    query: Mapping[str, list[str]] = field(default_factory=dict)
    headers: Mapping[str, str] = field(default_factory=dict)
    raw_body: bytes = b""
    principal: Principal = LOCAL_PRINCIPAL
    request_id: str = field(default_factory=new_request_id)
    trace_id: str = field(default_factory=new_trace_id)
    client_address: str = ""
    local_port: int = 0
    operation: Any = None
    path_params: dict[str, str] = field(default_factory=dict)
    params: dict[str, Any] = field(default_factory=dict)
    body: Any = field(default_factory=dict)
    workspace_id: str = ""
    release_id: str = ""
    pager: Any = None
    response_status: int | None = None

    def header(self, name: str) -> str:
        """Return a request header (case-insensitive), or ``""`` when it is absent."""
        return self.headers.get(name.lower(), "")


@dataclass
class EventStream:
    """一次 SSE 流式响应：迭代给出 ``(事件名, JSON 数据)`` 帧，``None`` 表示心跳。

    由 HTTP 传输层写出；进程内传输不承载流式响应。
    """

    frames: Iterator[tuple[str, dict[str, Any]] | None]

    def close(self) -> None:
        """Stop the producer so its ``finally`` releases subscriptions."""
        close = getattr(self.frames, "close", None)
        if close is not None:
            close()


@dataclass
class V1Response:
    """一次 ``/v1`` 响应：HTTP 状态、JSON 对象和额外的响应头。

    ``stream`` 非空时表示 SSE 流式响应（``streaming=True`` 的接口），此时不使用 JSON 信封。
    """

    status: int
    body: dict[str, Any]
    headers: dict[str, str] = field(default_factory=dict)
    stream: EventStream | None = None
