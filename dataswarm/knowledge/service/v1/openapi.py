# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""由接口登记生成 OpenAPI 文档。

文档不是手写的：每个接口的地址、参数、请求体、响应、能力、认证方式和幂等要求都来自
:class:`router.Operation` 的声明。仓库里的 OpenAPI 文件由这里导出，契约测试会核对它和真实
登记的接口一致，所以文档不会和实现各说各话。
"""

from __future__ import annotations

import json
from typing import Any

from .errors import (
    ACCESS_DENIED,
    AUTHENTICATION_FAILED,
    BAD_REQUEST,
    IDEMPOTENCY_CONFLICT,
    IDEMPOTENCY_IN_PROGRESS,
    IDEMPOTENCY_KEY_REQUIRED,
    INTERNAL_ERROR,
    INVALID_JSON,
    METHOD_NOT_ALLOWED,
    NOT_FOUND,
    PAYLOAD_TOO_LARGE,
    RELEASE_BINDING_UNAVAILABLE,
    RELEASE_NOT_FOUND,
    RELEASE_REQUIRED,
    RELEASE_REQUIRED_STRICT,
    UNSUPPORTED_MEDIA_TYPE,
    VALIDATION_FAILED,
    WORKSPACE_NOT_FOUND,
    lookup,
)
from .router import DEFAULT_MAX_BODY_BYTES, Operation, Router
from .schema import Field, OneOf, components, to_schema

API_TITLE = "DataSwarm EDKE /v1 API"
API_VERSION = "1.0.0"

DESCRIPTION = """数据知识引擎（EDKE）的正式接口。个人版本机和企业远程部署暴露同一套路由、字段和错误语义；
传输方式、身份来源和存储形态因部署而不同。

共性约定：

- 资源路径用复数 kebab-case，非 CRUD 的命令写成 `:action`；JSON 字段一律 snake_case。
- 成功响应统一为 `{request_id, trace_id, data}`；`data` 回显实际生效的 `workspace_id`。
- 失败响应统一为 `{request_id, trace_id, error: {code, message, retryable, details}}`；
  业务语义由稳定的 `error.code` 表达，不要依赖 `message` 的文字。
- 列表接口使用游标分页：请求带 `page_size`、`page_token`，响应带 `items`、`next_page_token`
  （为空表示最后一页）。
- 写入 JSON 里出现本接口没有声明的字段时返回 `422 VALIDATION_FAILED`；查询参数同理。
- 有副作用的 `POST` 必须带 `Idempotency-Key`：同键同请求返回原结果，同键不同请求返回
  `409 IDEMPOTENCY_CONFLICT`。

认证方式：个人版本机调用不携带凭据（监听地址必须只对可信网络开放）；企业环境使用
`Authorization: Bearer <ExecutionGrant>`，在后续阶段启用。标注 `instance` 的接口只接受
带实例令牌的本机调用。
"""


def _name(operation: Operation, suffix: str) -> str:
    return operation.operation_id[0].upper() + operation.operation_id[1:] + suffix


def _reference(operation: Operation, spec: Field | OneOf, suffix: str, schemas: dict[str, Any]) -> dict[str, Any]:
    name = _name(operation, suffix)
    schemas[name] = to_schema(spec, prefix=name)
    schemas.update(components(spec, name))
    return {"$ref": f"#/components/schemas/{name}"}


def _parameters(operation: Operation) -> list[dict[str, Any]]:
    parameters: list[dict[str, Any]] = []
    for name in operation.path_params:
        described = "EDKE 工作空间编号" if name == "workspace_id" else f"资源编号 `{name}`"
        parameters.append({
            "name": name, "in": "path", "required": True, "description": described,
            "schema": {"type": "string", "minLength": 1, "maxLength": 256},
        })
    for name, spec in sorted(operation.query.items()):
        # 类型按声明写：查询参数在地址里是文本，服务端按声明的类型解析（整数、布尔），解析不了按 422 拒绝
        parameters.append({
            "name": name, "in": "query", "required": spec.required,
            "description": spec.description or name, "schema": to_schema(spec),
        })
    return parameters


def _error_codes(operation: Operation) -> dict[int, list[str]]:
    """Return the error codes this operation can return, grouped by HTTP status.

    The codes every operation of one shape can return are derived here from the declaration, so the
    document cannot forget them: ``ACCESS_DENIED`` when a capability is required, ``WORKSPACE_NOT_FOUND``
    for workspace-scoped paths, the body errors for methods that take a body, the idempotency errors for
    side-effecting ``POST``, and ``AUTHENTICATION_FAILED`` for host-only operations.
    """
    codes = {code.code: code for code in (BAD_REQUEST, VALIDATION_FAILED, NOT_FOUND, METHOD_NOT_ALLOWED,
                                           INTERNAL_ERROR)}
    if operation.capability is not None:
        codes[ACCESS_DENIED.code] = ACCESS_DENIED
    if operation.scope == "workspace":
        codes[WORKSPACE_NOT_FOUND.code] = WORKSPACE_NOT_FOUND
    if operation.method in {"POST", "PUT", "PATCH"}:
        body_codes = [PAYLOAD_TOO_LARGE, UNSUPPORTED_MEDIA_TYPE]
        if not operation.binary_media_type:
            body_codes.append(INVALID_JSON)
        for code in body_codes:
            codes[code.code] = code
    if operation.method == "POST" and operation.side_effects:
        for code in (IDEMPOTENCY_KEY_REQUIRED, IDEMPOTENCY_CONFLICT, IDEMPOTENCY_IN_PROGRESS):
            codes[code.code] = code
    if operation.security == "instance":
        codes[AUTHENTICATION_FAILED.code] = AUTHENTICATION_FAILED
    if operation.release in {"required", "optional"}:
        required = RELEASE_REQUIRED if operation.release == "required" else RELEASE_REQUIRED_STRICT
        for code in (RELEASE_NOT_FOUND, RELEASE_BINDING_UNAVAILABLE, required):
            codes[code.code] = code
    for name in operation.errors:
        registered = lookup(name)
        if registered is None:
            raise ValueError(f"{operation.operation_id} lists an unregistered error code: {name}")
        codes[name] = registered
    grouped: dict[int, list[str]] = {}
    for code in codes.values():
        grouped.setdefault(code.status, []).append(code.code)
    return {status: sorted(names) for status, names in sorted(grouped.items())}


def _operation_object(operation: Operation, schemas: dict[str, Any]) -> dict[str, Any]:
    description = operation.description or operation.summary
    if operation.legacy:
        description += "\n\n取代的旧地址：\n" + "\n".join(f"- `{route}`" for route in operation.legacy)
    body_limit = DEFAULT_MAX_BODY_BYTES if operation.max_body_bytes is None else operation.max_body_bytes
    object_: dict[str, Any] = {
        "operationId": operation.operation_id,
        "summary": operation.summary,
        "description": description,
        "tags": list(operation.tags),
        "parameters": _parameters(operation),
        "responses": {},
        "x-capability": operation.capability or "none",
        "x-scope": operation.scope,
        "x-release": operation.release or "none",
        "x-idempotency": "required" if operation.method == "POST" and operation.side_effects else "none",
        "x-max-body-bytes": body_limit,
        "x-legacy-routes": list(operation.legacy),
    }
    if operation.binary_media_type:
        object_["requestBody"] = {
            "required": True,
            "content": {operation.binary_media_type: {"schema": {"type": "string", "format": "binary"}}},
        }
    elif operation.body is not None:
        object_["requestBody"] = {
            "required": True,
            "content": {"application/json": {"schema": _reference(operation, operation.body, "Request", schemas)}},
        }
    if operation.streaming:
        object_["responses"][str(operation.success_status)] = {
            "description": "Server-Sent Events 流：event 为事件名，data 为 JSON 对象；`data` 的公共字段见接口说明",
            "content": {"text/event-stream": {"schema": {"type": "string"}}},
        }
    else:
        success_schema = _reference(operation, operation.response, "Data", schemas)
        envelope = {
            "type": "object",
            "required": ["request_id", "trace_id", "data"],
            "properties": {
                "request_id": {"type": "string", "description": "这次请求的编号，排查问题时提供给维护者"},
                "trace_id": {"type": "string", "description": "链路编号"},
                "data": success_schema,
            },
        }
        object_["responses"][str(operation.success_status)] = {"description": "成功", "content": {"application/json": {"schema": envelope}}}
        for status in operation.also_returns:
            object_["responses"][str(status)] = {
                "description": "成功：处理函数在这一次响应里改用的状态码（见接口说明）",
                "content": {"application/json": {"schema": envelope}},
            }
    for status, names in _error_codes(operation).items():
        object_["responses"][str(status)] = {
            "description": "、".join(names),
            "$ref": "#/components/responses/Error",
        }
    object_["security"] = (
        [{"instanceToken": []}] if operation.security == "instance" else [{"executionGrant": []}, {}]
    )
    return object_


def _error_schemas() -> dict[str, Any]:
    error_object: dict[str, Any] = {
        "type": "object",
        "required": ["code", "message", "retryable"],
        "properties": {
            "code": {"type": "string", "description": "稳定错误码"},
            "message": {"type": "string", "description": "给调用方看的说明，已脱敏"},
            "retryable": {"type": "boolean", "description": "原样重试是否有意义"},
            "details": {"type": "object", "additionalProperties": True,
                        "description": "调用方可见的补充信息，例如校验失败的字段"},
        },
    }
    issue = {
        "type": "object",
        "required": ["name", "reason", "message"],
        "properties": {
            "name": {"type": "string", "description": "字段或参数的位置，例如 `body.limit`、`page_token`"},
            "reason": {"type": "string", "enum": [
                "unknown_field", "unknown_parameter", "missing", "type", "enum", "range", "length",
                "pattern", "null", "repeated",
            ]},
            "message": {"type": "string"},
        },
    }
    return {"Error": error_object, "ValidationIssue": issue}


def build_document(router: Router) -> dict[str, Any]:
    """Build the OpenAPI 3.1 document of every registered operation.

    Args:
        router: The router whose operations should be documented.

    Returns:
        The document as a plain dictionary.
    """
    schemas = _error_schemas()
    paths: dict[str, Any] = {}
    for operation in router.operations():
        paths.setdefault(operation.path, {})[operation.method.lower()] = _operation_object(operation, schemas)
    grouped: dict[int, list[str]] = {}
    for status, names in _ALL_CODES_BY_STATUS().items():
        grouped.setdefault(status, []).extend(names)
    schemas["ErrorEnvelope"] = {
        "type": "object",
        "required": ["request_id", "trace_id", "error"],
        "properties": {
            "request_id": {"type": "string"},
            "trace_id": {"type": "string"},
            "error": {"$ref": "#/components/schemas/Error"},
        },
        "x-error-codes": {
            str(status): [{"code": name, "retryable": entry.retryable, "message": entry.message}
                          for name in sorted(names) for entry in (lookup(name),) if entry is not None]
            for status, names in sorted(grouped.items())
        },
    }
    tags = sorted({tag for operation in router.operations() for tag in operation.tags})
    return {
        "openapi": "3.1.0",
        "info": {"title": API_TITLE, "version": API_VERSION, "description": DESCRIPTION},
        "servers": [{"url": "/", "description": "知识引擎的监听地址"}],
        "paths": paths,
        "components": {
            "schemas": dict(sorted(schemas.items())),
            "responses": {"Error": {
                "description": "失败；稳定错误码见 ErrorEnvelope 的 x-error-codes",
                "content": {"application/json": {"schema": {"$ref": "#/components/schemas/ErrorEnvelope"}}},
            }},
            "securitySchemes": {
                "executionGrant": {
                    "type": "http", "scheme": "bearer", "bearerFormat": "ExecutionGrant",
                    "description": "企业环境的短期签名执行授权；个人版本机调用不需要。",
                },
                "instanceToken": {
                    "type": "apiKey", "in": "header", "name": "X-Jiuwen-Struct-Change-Token",
                    "description": "实例内部令牌；只接受来自本机回环地址的调用。",
                },
            },
        },
        "tags": [{"name": tag, "description": f"{tag} 相关的接口"} for tag in tags],
    }


def _ALL_CODES_BY_STATUS() -> dict[int, list[str]]:
    from .errors import all_codes

    grouped: dict[int, list[str]] = {}
    for code in all_codes().values():
        grouped.setdefault(code.status, []).append(code.code)
    return grouped


def legacy_mapping(router: Router) -> list[dict[str, str]]:
    """Return the table of old routes and the ``/v1`` operation that replaces each of them."""
    rows = []
    for operation in router.operations():
        for route in operation.legacy:
            method, _, path = route.partition(" ")
            rows.append({
                "legacy_method": method, "legacy_path": path, "method": operation.method,
                "path": operation.path, "operation_id": operation.operation_id, "summary": operation.summary,
            })
    return sorted(rows, key=lambda row: (row["legacy_path"], row["legacy_method"]))


def dump(document: dict[str, Any]) -> str:
    """Serialize a document in a stable, reviewable form."""
    return json.dumps(document, ensure_ascii=False, indent=2, sort_keys=False) + "\n"
