# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Authenticated local transport to the host-only analysis session operations; never falls back to
executing engine code.

The ledger, the budget and the report state belong to the knowledge service process. Calls whose
outcome is unknown (connection lost, read timeout) are never replayed.

The session rail calls every operation with the same set of arguments (session, workspace, current
analysis and effort always travel together). Only calling context is handled here: the session and
the workspace go into the address, and host fields that the action never reads are left out.
Everything else is sent as given, so the knowledge service validates it against the interface.
"""

from __future__ import annotations

import http.client
import json
import os
import threading
from typing import Any
from urllib.parse import ParseResult, quote, urlparse

from ..service.internal_auth import get_struct_change_token

TOKEN_HEADER = "X-Jiuwen-Struct-Change-Token"
_SESSION_PATH = "/v1/workspaces/{workspace_id}/analysis-sessions/{session_id}"
_PRODUCT_SESSION_PATH = "/v1/workspaces/{workspace_id}/sessions/{session_id}"
_CURRENT_WORKSPACE_PATH = "/v1/workspaces:current?include_sources=false"
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_TIMEOUT_SECONDS = 1800

#: Calling context of every call: the session and the workspace travel in the address
_CONTEXT_FIELDS = frozenset({"session_id", "workspace_id"})
#: Host fields the rail sends with every ``invoke``; only some actions read them
_HOST_FIELDS = frozenset({"analysis_effort", "initial_usage", "skill_loaded", "skill_available", "source_text", "plugin"})
#: The host fields each action reads
_INVOKE_FIELDS: dict[str, frozenset[str]] = {
    "start": frozenset({"analysis_effort", "initial_usage", "skill_loaded", "skill_available", "source_text"}),
    "submit-plan": frozenset({"plugin"}),
    "dispatch": frozenset({"plugin"}),
    "fetch-step": frozenset({"plugin"}),
    "fetch-run": frozenset({"plugin"}),
}


def _target() -> ParseResult:
    """Return the loopback address of the knowledge service.

    Returns:
        The parsed address taken from ``DATASWARM_ENGINE_URL``.

    Raises:
        ValueError: When the configured address is not a loopback HTTP address.
    """
    target = urlparse(os.environ.get("DATASWARM_ENGINE_URL", "http://127.0.0.1:30003"))
    if target.scheme != "http" or target.hostname not in _LOOPBACK_HOSTS:
        raise ValueError("knowledge service must be configured as a loopback HTTP address")
    return target


def _body(operation: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """Build the request body out of the rail's arguments.

    An empty ``analysis_id`` means "the host holds no analysis" and is not sent; ``None`` is not sent
    either, because an absent member and a ``null`` mean the same to the service.

    Args:
        operation: The host operation.
        arguments: The arguments the rail passed.

    Returns:
        The members of the request body.
    """
    if operation == "invoke":
        ignored = _HOST_FIELDS - _INVOKE_FIELDS.get(str(arguments.get("action") or ""), frozenset())
    else:
        ignored = _HOST_FIELDS
    body: dict[str, Any] = {}
    for key, value in arguments.items():
        if key in _CONTEXT_FIELDS or key in ignored or value is None:
            continue
        if key == "analysis_id" and not str(value):
            continue
        if key == "forked_from" and not str(value):
            continue
        body[key] = value
    return body


class _ProtocolError(Exception):
    """携带 ``/v1`` 错误协议字段的失败异常基类（S17）。

    Attributes:
        status: HTTP 状态码。
        code: 稳定错误码；不要依赖 ``message`` 的文字来判断是哪种失败。
        retryable: 原样重试是否有意义。
        details: 调用方可见的补充信息，例如校验失败的字段。
    """

    def __init__(self, status: int, code: str, message: str, *, retryable: bool, details: dict[str, Any]) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.retryable = retryable
        self.details = details


class KnowledgeServiceRejected(_ProtocolError, ValueError):
    """引擎按契约拒绝了调用（4xx；继承 ``ValueError`` 保持既有捕获语义）。"""


class KnowledgeServiceFailed(_ProtocolError, RuntimeError):
    """知识服务处理失败（5xx；继承 ``RuntimeError`` 保持既有捕获语义）。"""


def _failure(status: int, payload: Any) -> _ProtocolError:
    """Return the exception for a failed response: a rejected call is a ``ValueError``.

    消息以稳定错误码开头，异常对象带 ``code`` / ``retryable`` / ``details`` 属性：
    宿主分支按稳定码和 retryable 判断，不解析说明文字（``/v1`` 契约，见 S17）。
    """
    error = payload.get("error") if isinstance(payload, dict) else None
    code, retryable, details = "", False, {}
    message = "knowledge service request failed"
    if isinstance(error, dict):
        code = str(error.get("code") or "")
        message = str(error.get("message") or code or "knowledge service request failed")
        retryable = error.get("retryable") is True
        if isinstance(error.get("details"), dict):
            details = error["details"]
    text = f"{code}: {message}" if code and message != code else message
    fields = details.get("fields") if isinstance(details, dict) else None
    if isinstance(fields, list):
        # 字段明细拼进消息（最多 5 条）：rail 把 str(exc) 写进工具结果，模型
        # 靠它修下一次请求，明细丢在属性里就没人看了。
        rendered = "; ".join(
            f"{item.get('name')}: {item.get('reason')}: {item.get('message')}"
            for item in fields[:5] if isinstance(item, dict)
        )
        if rendered:
            text = f"{text} | {rendered}"
    kind = KnowledgeServiceRejected if 400 <= status < 500 else KnowledgeServiceFailed
    return kind(status, code, text, retryable=retryable, details=details)


class AnalysisClient:
    """Call the execution owner, with no automatic retry of unknown outcomes."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._default_workspace: str | None = None

    def call(self, operation: str, **arguments: Any) -> dict:
        """Call one host-only analysis operation of a chat session.

        Args:
            operation: The host operation: ``begin``, ``invoke``, ``view``, ``worker-step`` and the
                budget and delivery operations of the formal ``/v1`` interface.
            **arguments: ``session_id`` is required. ``workspace_id`` is used when the session
                carries one, and ``analysis_id`` is sent while the host holds an analysis. The other
                arguments form the request body of the operation.

        Returns:
            The ``data`` of the success envelope.

        Raises:
            KnowledgeServiceRejected (a ``ValueError``): The call was rejected (validation, ownership,
                budget or authentication), or the knowledge service is not configured as a loopback
                HTTP address.
            KnowledgeServiceFailed (a ``RuntimeError``): The knowledge service failed.
        """
        session_id = str(arguments.get("session_id") or "").strip()
        if not session_id:
            raise ValueError("session_id is required")
        target = _target()
        workspace_id = self._workspace(target, str(arguments.get("workspace_id") or "").strip())
        path = _SESSION_PATH.format(
            workspace_id=quote(workspace_id, safe=""), session_id=quote(session_id, safe=""),
        ) + ":" + quote(str(operation or ""), safe="")
        return self._request(target, "POST", path, _body(operation, arguments))

    def session_release(self, session_id: str, workspace_id: str = "") -> str:
        """Return the Release pinned by a product session (empty when unknown/unbound).

        Used by the host shell-environment patch to inject ``DATASWARM_RELEASE_ID`` for
        skills and ``dwcli`` invocations of the same session. Failures degrade to an
        empty string for the caller's explicit environment to win.
        """
        sid = str(session_id or "").strip()
        if not sid:
            return ""
        try:
            target = _target()
            workspace = self._workspace(target, str(workspace_id or "").strip())
            path = _PRODUCT_SESSION_PATH.format(
                workspace_id=quote(workspace, safe=""), session_id=quote(sid, safe=""),
            )
            data = self._request(target, "GET", path)
        except (ValueError, RuntimeError, OSError):
            return ""
        return str(data.get("release_id") or "") if isinstance(data, dict) else ""

    def _workspace(self, target: ParseResult, workspace_id: str) -> str:
        """Return the workspace of the call.

        A session that carries no workspace uses the workspace currently in effect in the knowledge
        service, the same default the service applied on its own before. It is resolved once per
        client, so the calls of one chat session stay in the workspace they started in.

        Args:
            target: The address of the knowledge service.
            workspace_id: The workspace the session carries; empty when it carries none.

        Returns:
            The workspace id for the address of the call.

        Raises:
            ValueError: The knowledge service could not name a current workspace.
        """
        if workspace_id:
            return workspace_id
        with self._lock:
            if self._default_workspace is None:
                current = self._request(target, "GET", _CURRENT_WORKSPACE_PATH)
                self._default_workspace = str(current.get("workspace_id") or "")
            return self._default_workspace

    @staticmethod
    def _request(target: ParseResult, method: str, path: str, body: dict[str, Any] | None = None) -> Any:
        """Send one request and return the ``data`` of its success envelope.

        Args:
            target: The address of the knowledge service.
            method: HTTP method.
            path: Path of the operation.
            body: JSON request body; ``None`` sends no body.

        Returns:
            The ``data`` of the success envelope.

        Raises:
            KnowledgeServiceRejected (a ``ValueError``): The service rejected the call with a client error.
            KnowledgeServiceFailed (a ``RuntimeError``): The service failed.
        """
        connection = http.client.HTTPConnection(target.hostname or "", target.port or 30003, timeout=_TIMEOUT_SECONDS)
        try:
            connection.request(
                method, path,
                body=None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8"),
                headers={"Content-Type": "application/json", TOKEN_HEADER: get_struct_change_token()},
            )
            response = connection.getresponse()
            raw = response.read()
            payload = json.loads(raw) if raw else {}
            if not 200 <= response.status < 300:
                raise _failure(response.status, payload)
            return payload.get("data", payload) if isinstance(payload, dict) else payload
        finally:
            connection.close()
