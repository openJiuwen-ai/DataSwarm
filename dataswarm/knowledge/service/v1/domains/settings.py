# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""/v1 的实例级设置接口：图谱、向量和知识抽取模型的配置。

这三项配置属于整个引擎实例，不属于任何一个工作空间。

图谱和向量的设置页是宿主里沙箱隔离的页面，请求的 ``Origin`` 是 ``null``，所以这两组接口不走普通的
跨域策略，而是自己核对请求，通过之后才读写配置：

- 只接受来自本机回环地址、``Host`` 是本机地址的请求；配置了 ``DATASWARM_ENGINE_PUBLIC_URL``
  （HTTPS）时，也接受 ``Host`` 与之一致的请求；
- ``Origin`` 只能缺省、为 ``null``，或者与 ``Host`` 同源；
- 同名请求头只能出现一次。

响应和日志里都不出现密码、密钥。
"""

from __future__ import annotations

import ipaddress
import os
from typing import Any
from urllib.parse import urlsplit

from ....engine.common import settings_store
from ....engine.knowledge import extraction_llm
from ....engine.metrics import embedding_config
from ....engine.semantic import graph_config
from ..errors import ACCESS_DENIED, BAD_REQUEST, INTERNAL_ERROR, ApiError, define
from ..request import V1Request
from ..router import route
from ..schema import Any_, Bool, Int, Obj, Str

TAG = "settings"
CAP_SETTINGS = "settings:manage"

CONFIG_REVISION_CONFLICT = define("CONFIG_REVISION_CONFLICT", 409, "配置已更新，请重新读取后再操作")
CONFIG_CONNECTION_FAILED = define("CONFIG_CONNECTION_FAILED", 422, "无法连接要测试的服务")
#: 图谱和向量设置的请求体上限，与旧实现一致
MAX_SETTINGS_BODY_BYTES = 16384

_DENIED = "请从本机或已配置的知识服务 HTTPS 地址访问"
_UNREADABLE = "知识服务无法读写配置，请检查数据目录权限及文件格式"


def is_settings_path(path: str) -> bool:
    """Return whether ``path`` belongs to the instance settings API."""
    return path == "/v1/settings" or path.startswith("/v1/settings/")


def is_sandboxed_path(path: str) -> bool:
    """Return whether ``path`` serves the sandboxed graph or embedding settings page.

    These two pages send ``Origin: null`` and are kept outside the general cross-origin policy.
    """
    return path.rstrip("/") in {
        "/v1/settings/graph", "/v1/settings/graph:test", "/v1/settings/embedding", "/v1/settings/embedding:test",
    }


def origin_allowed(host: str, origin: str, client_address: str, local_port: int) -> bool:
    """Return whether a request for the sandboxed settings pages comes from a trusted page.

    Args:
        host: The ``Host`` header; several ``Host`` headers arrive joined with a comma and are rejected.
        origin: The ``Origin`` header, or ``""`` when absent.
        client_address: The caller's network address.
        local_port: The port the engine listens on.

    Returns:
        True only for a loopback caller whose ``Host`` names this machine, or for the configured HTTPS
        public address, and only when ``Origin`` is absent, ``null`` or same-origin.
    """
    if not host or ", " in host or ", " in origin:
        return False
    host = host.lower()
    try:
        public = urlsplit(os.getenv("DATASWARM_ENGINE_PUBLIC_URL", ""))
    except ValueError:
        return False
    if public.scheme == "https" and host == public.netloc.lower():
        return origin in ("", "null", f"https://{host}")
    local = {f"{name}:{local_port}" for name in ("127.0.0.1", "localhost", "[::1]")}
    try:
        loopback = ipaddress.ip_address(client_address.strip("[]")).is_loopback
    except ValueError:
        loopback = False
    return loopback and host in local and origin in ("", "null", f"http://{host}")


def request_allowed(req: V1Request) -> bool:
    """Return whether a settings request comes from a page this engine trusts."""
    return origin_allowed(req.header("host"), req.header("origin"), req.client_address, req.local_port)


def _require_allowed(req: V1Request) -> None:
    """The guard of the sandboxed settings operations: refuse requests from pages this engine does not trust."""
    if not request_allowed(req):
        raise ApiError(ACCESS_DENIED.code, _DENIED)


def _load(req: V1Request, load: Any) -> dict:
    try:
        return dict(load().public())
    except ValueError as exc:
        raise ApiError(BAD_REQUEST.code, str(exc)) from exc
    except (OSError, UnicodeError) as exc:
        raise ApiError(INTERNAL_ERROR.code, _UNREADABLE) from exc


def _apply(req: V1Request, apply_config: Any, *, test_only: bool) -> dict:
    try:
        return dict(apply_config(dict(req.body), test_only=test_only))
    except settings_store.Conflict as exc:
        raise ApiError(CONFIG_REVISION_CONFLICT.code, str(exc)) from exc
    except settings_store.ConnectionFailed as exc:
        raise ApiError(CONFIG_CONNECTION_FAILED.code, str(exc)) from exc
    except ValueError as exc:
        raise ApiError(BAD_REQUEST.code, str(exc)) from exc
    except (OSError, UnicodeError) as exc:
        raise ApiError(INTERNAL_ERROR.code, _UNREADABLE) from exc


_PUBLIC_GRAPH = Obj(
    {"enabled": Bool(), "uri": Str(), "username": Str(), "database": Str(), "password_set": Bool(), "revision": Int()},
    additional=False,
)
_PUBLIC_EMBEDDING = Obj(
    {"enabled": Bool(), "base_url": Str(), "model": Str(), "api_key_set": Bool(), "revision": Int()},
    additional=False,
)
_TESTED = Obj(
    {"ok": Bool(), "revision": Int(), "dims": Int(description="向量服务的测试返回的维数"), "model": Str()},
    additional=True, description="连接测试的结果",
)

#: 保存和连接测试收的是同一张表单：没填的字段沿用已保存的值，所以密码、密钥都不是必填，
#: 设置页用已保存的凭据测试连接时不会把它们再发一遍。字段是否齐全由引擎在连接前判断。
_GRAPH_BODY = Obj({
    "revision": Int(required=True, description="最近一次读取到的 revision；与当前值不一致时返回 409"),
    "enabled": Bool(required=True, description="是否把语义图投影到这个图谱"),
    "uri": Str(max_length=1024, description="bolt 或 neo4j 地址，不含账号、密码和参数"),
    "database": Str(max_length=256, description="数据库名，缺省 neo4j"),
    "username": Str(max_length=256),
    "password": Str(max_length=4096, description="新密码；不传表示沿用已保存的密码"),
    "clear_password": Bool(default=False, description="明确选择清除已保存的密码"),
}, additional=False)
_EMBEDDING_BODY = Obj({
    "revision": Int(required=True, description="最近一次读取到的 revision；与当前值不一致时返回 409"),
    "enabled": Bool(required=True),
    "base_url": Str(max_length=2048, description="HTTP 或 HTTPS 服务地址，不含凭据和查询参数"),
    "model": Str(max_length=256),
    "api_key": Str(max_length=4096, description="新密钥；不传表示沿用已保存的密钥"),
    "clear_api_key": Bool(default=False, description="明确选择清除已保存的密钥"),
}, additional=False)

_COMMON: dict[str, Any] = {
    "tags": (TAG,), "capability": CAP_SETTINGS, "max_body_bytes": MAX_SETTINGS_BODY_BYTES,
    # 先核对请求来自哪个页面，再解析请求体：未受信任的调用方拿不到参数校验的结果
    "guard": _require_allowed,
    "errors": ("CONFIG_REVISION_CONFLICT", "CONFIG_CONNECTION_FAILED"),
    "description": "沙箱里的设置页发来的请求：只接受本机回环地址或已配置的 HTTPS 地址，Origin 为 null 或同源。",
}


@route(
    "GET", "/v1/settings/graph", operation_id="getGraphSettings", summary="读取图谱服务配置（不返回密码）",
    response=_PUBLIC_GRAPH, legacy=("GET /api/dataagent/semantic/graph-config",), **_COMMON,
)
def read_graph(req: V1Request) -> dict:
    return _load(req, graph_config.load)


@route(
    "PUT", "/v1/settings/graph", operation_id="replaceGraphSettings", summary="替换图谱服务配置",
    body=_GRAPH_BODY, response=_PUBLIC_GRAPH, legacy=("POST /api/dataagent/semantic/graph-config",), **_COMMON,
)
def replace_graph(req: V1Request) -> dict:
    return _apply(req, graph_config.apply, test_only=False)


@route(
    "POST", "/v1/settings/graph:test", operation_id="testGraphSettings",
    summary="用提交的图谱服务配置做一次连接测试，不保存",
    body=_GRAPH_BODY, response=_TESTED, legacy=("POST /api/dataagent/semantic/graph-config/test",), **_COMMON,
)
def test_graph(req: V1Request) -> dict:
    return _apply(req, graph_config.apply, test_only=True)


@route(
    "GET", "/v1/settings/embedding", operation_id="getEmbeddingSettings",
    summary="读取向量服务配置（不返回密钥）", response=_PUBLIC_EMBEDDING,
    legacy=("GET /api/dataagent/metrics/embedding-config",), **_COMMON,
)
def read_embedding(req: V1Request) -> dict:
    return _load(req, embedding_config.load)


@route(
    "PUT", "/v1/settings/embedding", operation_id="replaceEmbeddingSettings", summary="替换向量服务配置",
    body=_EMBEDDING_BODY, response=_PUBLIC_EMBEDDING, legacy=("POST /api/dataagent/metrics/embedding-config",),
    **_COMMON,
)
def replace_embedding(req: V1Request) -> dict:
    return _apply(req, embedding_config.apply, test_only=False)


@route(
    "POST", "/v1/settings/embedding:test", operation_id="testEmbeddingSettings",
    summary="用提交的向量服务配置做一次连接测试，不保存",
    body=_EMBEDDING_BODY, response=_TESTED, legacy=("POST /api/dataagent/metrics/embedding-config/test",),
    **_COMMON,
)
def test_embedding(req: V1Request) -> dict:
    return _apply(req, embedding_config.apply, test_only=True)


_EXTRACTION = Obj({
    "configured": Bool(description="是否已经配置了专用通道"),
    "env_override": Bool(description="环境变量是否配置了专用通道（优先于这里的配置）"),
    "config": Obj({
        "model_name": Str(), "api_key": Str(), "api_base": Str(), "client_provider": Str(), "enable_thinking": Bool(),
    }, additional=False),
}, additional=False)


@route(
    "GET", "/v1/settings/knowledge-extraction", operation_id="getKnowledgeExtractionSettings",
    summary="读取知识抽取专用的模型配置", tags=(TAG,), capability=CAP_SETTINGS, response=_EXTRACTION,
    legacy=("GET /api/dataagent/knowledge/extraction-config",),
)
def read_extraction(req: V1Request) -> dict:
    return extraction_llm.read_extraction_config()


_EXTRACTION_CHANNEL_BODY = Obj({
    "model_name": Str(required=True, min_length=1, max_length=256),
    "api_key": Str(required=True, min_length=1, max_length=4096),
    "api_base": Str(required=True, min_length=1, max_length=2048),
    "client_provider": Str(default="OpenAI", max_length=64),
    "enable_thinking": Any_(description="思考开关：布尔，或 1/true/yes/on/enabled 这类文本"),
}, additional=False)
_EXTRACTION_TESTED = Obj({"ok": Bool(), "model": Str(), "protocol": Str()}, additional=False)


@route(
    "PUT", "/v1/settings/knowledge-extraction", operation_id="replaceKnowledgeExtractionSettings",
    summary="保存知识抽取专用的模型配置", tags=(TAG,), capability=CAP_SETTINGS,
    body=_EXTRACTION_CHANNEL_BODY,
    response=_EXTRACTION, legacy=("POST /api/dataagent/knowledge/extraction-config",),
)
def save_extraction(req: V1Request) -> dict:
    try:
        return extraction_llm.save_extraction_config(dict(req.body))
    except ValueError as exc:
        raise ApiError(BAD_REQUEST.code, str(exc)) from exc


@route(
    "POST", "/v1/settings/knowledge-extraction:test", operation_id="testKnowledgeExtractionSettings",
    summary="用提交的模型配置做一次连接测试，不保存", tags=(TAG,), capability=CAP_SETTINGS,
    body=_EXTRACTION_CHANNEL_BODY, response=_EXTRACTION_TESTED,
)
def test_extraction(req: V1Request) -> dict:
    try:
        return extraction_llm.test_extraction_connection(dict(req.body))
    except ValueError as exc:
        raise ApiError(BAD_REQUEST.code, str(exc)) from exc
    except extraction_llm.ExtractionLLMError as exc:
        raise ApiError(CONFIG_CONNECTION_FAILED.code, str(exc)) from exc


@route(
    "DELETE", "/v1/settings/knowledge-extraction", operation_id="clearKnowledgeExtractionSettings",
    summary="清除知识抽取专用的模型配置，回落到对话主模型", tags=(TAG,), capability=CAP_SETTINGS,
    response=_EXTRACTION, legacy=("DELETE /api/dataagent/knowledge/extraction-config",),
)
def clear_extraction(req: V1Request) -> dict:
    return extraction_llm.clear_extraction_config()
