# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""数据知识引擎的进程入口。

启动方式（通常由 ``scripts/dev/start-knowledge-engine.sh`` 代劳，不直接运行）::

    python -m dataswarm.knowledge.service [--host 127.0.0.1] [--port 30003]

引擎默认只监听本机地址。页面直接请求引擎（不经过 web 进程转发），命令行也可以直接连过来。

浏览器也可以直接访问引擎，条件有两个：

1. 引擎监听的地址浏览器能访问到。默认的地址只有本机的浏览器能访问；要让其他机器上的浏览器访问，
   用环境变量 ``DATASWARM_ENGINE_HOST`` 改成其他地址（例如 ``0.0.0.0``），并在部署时开放端口。
2. 页面所在的来源允许跨域访问。默认所有来源都允许；需要限制时，用环境变量
   ``DATASWARM_ENGINE_CORS_ORIGINS`` 指定允许的来源，多个用逗号分隔。

引擎的接口目前没有登录校验。把监听地址改成对外的地址之前，要先确认只有可信的网络能访问到这个端口。

启动顺序：

1. 先绑定端口。绑定之后到达的请求会排队等待，不会因为连不上而得到 502。
2. 初始化引擎自己的日志，读取引擎自己的配置文件。
3. 加载各个业务模块，组装请求处理器。
4. 执行启动任务（校验工作空间、建表、启动后台定时循环），然后开始处理请求。
"""

from __future__ import annotations

import argparse
import ipaddress
import logging
import os
import signal
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 30003
PID_FILE = "run/knowledge-engine.pid"
# 允许直接访问引擎的页面来源：默认不限制
DEFAULT_CORS_ORIGINS = ("*",)
logger = logging.getLogger("dataswarm.knowledge")
_cors_origins: frozenset[str] = frozenset(DEFAULT_CORS_ORIGINS)


def is_loopback(address: str) -> bool:
    """Return whether ``address`` is a loopback address (this machine only).

    Args:
        address: An IPv4 or IPv6 address, as found in a request's client address.
    """
    try:
        return ipaddress.ip_address(address.strip("[]")).is_loopback
    except ValueError:
        return False


def default_host() -> str:
    """Return the address the engine binds when ``--host`` is not given.

    ``DATASWARM_ENGINE_HOST`` selects another address, for example ``0.0.0.0`` so that
    browsers on other machines can reach the engine.
    """
    return os.environ.get("DATASWARM_ENGINE_HOST", "").strip() or DEFAULT_HOST


def health_check_allowed(client_address: str, bound_address: str) -> bool:
    """Return whether a client may call ``/healthz``.

    Args:
        client_address: Address of the client making the request.
        bound_address: Address the engine is bound to.
    """
    return is_loopback(client_address) or not is_loopback(bound_address)


def configure_cors_origins(origins: str) -> None:
    """Set the page origins that may call the engine directly from a browser.

    Args:
        origins: Comma-separated origins (``scheme://host:port``). ``*`` allows every origin and
            is the default.
    """
    global _cors_origins
    _cors_origins = frozenset(_normalize_origin(item) for item in origins.split(",") if item.strip())


def cors_allow_origin(origin: str | None) -> str:
    """Return the ``Access-Control-Allow-Origin`` value for ``origin``, or ``""`` when it is not allowed.

    Args:
        origin: Value of the request's ``Origin`` header, if any.
    """
    if not origin:
        return ""
    if "*" in _cors_origins:
        return "*"
    return origin if _normalize_origin(origin) in _cors_origins else ""


def _normalize_origin(origin: str) -> str:
    return origin.strip().rstrip("/").lower()


class _EngineServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 64


class _NotReadyHandler(BaseHTTPRequestHandler):
    """Answer requests that arrive before the engine's handlers are installed."""

    def _answer(self) -> None:
        body = b'{"error": "starting", "detail": "engine is starting"}'
        self.send_response(503)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = do_POST = do_DELETE = do_PUT = do_PATCH = do_OPTIONS = _answer  # type: ignore[assignment]

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return


def build_handler() -> type[BaseHTTPRequestHandler]:
    """Load the data-domain modules and assemble the request handler.

    The modules are heavy, so they are imported here rather than at module import time.
    """
    from . import dispatch, graph_settings
    from .handler_base import EngineRequestHandler
    from ..engine.governance.http import InspectionHandlerMixin

    class EngineHandler(InspectionHandlerMixin, EngineRequestHandler):
        """HTTP handler of the data knowledge engine."""

        server_version = "DataSwarmKnowledgeEngine/1.0"

        def _healthz(self) -> None:
            server_address = self.server.server_address
            bound_address = server_address[0] if isinstance(server_address, tuple) else ""
            if not health_check_allowed(self.client_address[0], bound_address):
                self._write_json(403, {"error": "forbidden", "detail": "health check is local only"})
                return
            self._write_json(200, {"ok": True, "service": "dataswarm-knowledge"})

        def _route(self, method: str) -> None:
            """Handle one request. An unexpected failure in a controller becomes a JSON 500."""
            try:
                self._dispatch(method)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                # 客户端在收到响应之前断开了，没有地方可以再写响应
                self.close_connection = True
            except Exception:
                logger.exception("[engine] 处理请求时出错：%s %s", method, self.path.split("?", 1)[0])
                if not getattr(self, "_response_started", False):
                    self._write_json(500, {"error": "internal_error", "detail": "处理请求时出错，详情见引擎日志"})

        def _dispatch(self, method: str) -> None:
            parsed = urlparse(self.path)
            path = parsed.path
            if graph_settings.is_route(path):
                graph_settings.handle(self, path, method)
            elif path == "/healthz":
                self._healthz()
            elif path == "/internal/analysis/session" and method == "POST":
                from .analysis_session import handle_http

                handle_http(self)
            elif path.startswith("/api/inspection"):
                if method == "GET":
                    self._handle_inspection_api_get(parsed)
                elif method == "POST":
                    self._handle_inspection_api_post(parsed)
                else:
                    self._write_json(405, {"error": "method_not_allowed"})
            elif dispatch.is_route(path):
                if method == "GET":
                    dispatch.handle_get(self, parsed)
                elif method == "POST":
                    dispatch.handle_post(self, parsed)
                elif method == "DELETE":
                    dispatch.handle_delete(self, parsed)
                else:
                    self._write_json(405, {"error": "method_not_allowed"})
            else:
                self._write_json(404, {"error": "not_found"})

        def send_response(self, code: int, message: str | None = None) -> None:
            # 记下响应已经开始：之后如果出错，不能再写第二份响应
            self._response_started = True
            super().send_response(code, message)

        def do_GET(self) -> None:  # noqa: N802
            self._route("GET")

        def do_POST(self) -> None:  # noqa: N802
            self._route("POST")

        def do_DELETE(self) -> None:  # noqa: N802
            self._route("DELETE")

        def do_OPTIONS(self) -> None:  # noqa: N802
            # 浏览器跨域访问前会先发一个预检请求，询问哪些方法和请求头可以用
            if graph_settings.is_route(urlparse(self.path).path):
                self._write_json(403, {"detail": "配置接口只允许同源访问"})
                return
            if not cors_allow_origin(self.headers.get("Origin")):
                self._write_json(403, {"error": "forbidden", "detail": "origin is not allowed"})
                return
            self.send_response(204)
            self.send_header("Access-Control-Allow-Methods", "GET, POST, DELETE, OPTIONS")
            requested_headers = self.headers.get("Access-Control-Request-Headers")
            self.send_header("Access-Control-Allow-Headers", requested_headers or "Content-Type, Authorization")
            self.send_header("Access-Control-Max-Age", "600")
            self.end_headers()

        def end_headers(self) -> None:
            # 页面直接访问引擎属于跨域请求：来源在名单里时带上允许跨域的响应头，
            # 不在名单里时不带，浏览器会拦下页面对响应的读取
            headers = getattr(self, "headers", None)
            if graph_settings.is_route(urlparse(getattr(self, "path", "")).path):
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                super().end_headers()
                return
            allowed = cors_allow_origin(headers.get("Origin")) if headers else ""
            if allowed:
                self.send_header("Access-Control-Allow-Origin", allowed)
                self.send_header("Vary", "Origin")
            super().end_headers()

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            logger.info("%s %s", self.command, self.path.split("?", 1)[0])

        def handle_one_request(self) -> None:
            try:
                super().handle_one_request()
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                # 客户端在收到响应之前断开：记录下来即可，处理器线程继续服务下一个请求
                self.close_connection = True

    return EngineHandler


def create_server(host: str, port: int) -> _EngineServer:
    """Create the server and bind it to ``host:port``.

    The data-domain modules are not loaded yet; until :func:`install_handler` is called the
    server answers ``503 starting``.
    """
    return _EngineServer((host, port), _NotReadyHandler)


def install_handler(server: ThreadingHTTPServer) -> None:
    """Load the data-domain modules and start serving requests with the engine's handler."""
    server.RequestHandlerClass = build_handler()


def pid_file_path() -> Path:
    """Return the file that records the engine's process id (used by the stop script)."""
    from ..engine.common.paths import get_user_workspace_dir

    return get_user_workspace_dir() / PID_FILE


def _stop_server(server: ThreadingHTTPServer) -> None:
    # shutdown() must be called from another thread than serve_forever()
    threading.Thread(target=server.shutdown, daemon=True).start()


def run(host: str = DEFAULT_HOST, port: int = DEFAULT_PORT) -> int:
    """Run the engine process until it is stopped.

    Args:
        host: Address to bind. Loopback by default; bind another address to let browsers on
            other machines call the engine directly.
        port: Port to listen on.

    Returns:
        The process exit code.
    """
    from . import bootstrap
    from .logging_setup import setup_logging
    from dataswarm.skill_runtime import ensure_product_skills

    ensure_product_skills()

    configured_origins = os.environ.get("DATASWARM_ENGINE_CORS_ORIGINS", "").strip()
    if configured_origins:
        configure_cors_origins(configured_origins)
    server = create_server(host, port)
    setup_logging()
    pid_file = pid_file_path()
    logger.info("[engine] 正在启动：监听 %s:%s（进程号 %s）", host, port, os.getpid())
    try:
        pid_file.parent.mkdir(parents=True, exist_ok=True)
        pid_file.write_text(f"{os.getpid()}\n", encoding="utf-8")
    except OSError as exc:
        logger.warning("[engine] 进程号文件写入失败，启动脚本将无法停止引擎：%s", exc)
    install_handler(server)
    bootstrap.start()

    def _shutdown(signum: int, _frame: Any) -> None:
        logger.info("[engine] 收到停止信号 %s", signum)
        _stop_server(server)

    for name in ("SIGTERM", "SIGINT"):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), _shutdown)

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        pid_file.unlink(missing_ok=True)
        logger.info("[engine] 已停止")
    return 0


def main(argv: list[str] | None = None) -> int:
    """Parse the command line and run the engine."""
    parser = argparse.ArgumentParser(prog="dataswarm-knowledge", description="数据知识引擎")
    parser.add_argument(
        "--host",
        default=default_host(),
        help="监听地址，默认 %(default)s；可以用环境变量 DATASWARM_ENGINE_HOST 改成其他地址",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("DATASWARM_ENGINE_PORT") or DEFAULT_PORT),
        help="监听端口，默认 %(default)s",
    )
    args = parser.parse_args(argv)
    try:
        return run(args.host, args.port)
    except OSError as exc:
        # 端口被占用等启动失败：写明原因，让启动脚本的日志里能看到
        print(f"[engine] 启动失败：{exc}", file=sys.stderr, flush=True)
        return 1


if __name__ == "__main__":
    sys.exit(main())
