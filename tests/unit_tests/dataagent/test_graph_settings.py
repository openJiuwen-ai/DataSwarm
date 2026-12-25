# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Exercise the real V2 catalog, the ``/v1`` settings boundary of the service and versioned graph adapters."""

import threading
from pathlib import Path
from zipfile import ZipFile

import httpx
import pytest

from dataswarm.knowledge.engine.common.settings_store import Conflict
from dataswarm.knowledge.engine.semantic import graph_config, semantica
from dataswarm.knowledge.service import __main__ as engine

EXTENSIONS = Path(__file__).resolve().parents[3] / "dataswarm/extension"
#: 设置页调用的 /v1 接口：读取和保存是同一个地址（GET / PUT），连接测试是它的 :test 命令
API = "/v1/settings/graph"
EMBED_API = "/v1/settings/embedding"
TESTED = ":test"


def data(response) -> dict:
    """Return ``data`` of a ``/v1`` success envelope; an error envelope fails here with its full text."""
    payload = response.json()
    assert "error" not in payload, payload
    return payload["data"]


def stale_draft(api, **updates) -> dict:
    """A connection-test body that is valid for ``api`` and based on a revision that no longer exists."""
    fields = {"uri": "bolt://localhost:7687"} if api == API else {"base_url": "https://example.invalid/v1"}
    return {"revision": 99, "enabled": False, **fields, **updates}


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("JIUWENSWARM_DATA_DIR", str(tmp_path))
    for key in ("GRAPH_ENABLED", "URI", "PASSWORD", "DATABASE", "USERNAME"):
        monkeypatch.delenv("SEMANTICA_" + key, raising=False)
    monkeypatch.delenv("DATASWARM_ENGINE_PUBLIC_URL", raising=False)
    return tmp_path


@pytest.fixture
def service(isolated):
    server = engine.create_server("127.0.0.1", 0)
    engine.install_handler(server)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{server.server_port}", trust_env=False) as client:
            yield client
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest.mark.asyncio
@pytest.mark.parametrize("domain, api", [("graph", API), ("embedding", EMBED_API)])
async def test_settings_zip_publishes_plugin_page_in_real_application_slot(domain, api, isolated, monkeypatch):
    from openjiuwen.core.events import ExtensionEventBus
    from openjiuwen.core.extension.registry import Registry

    from jiuwenswarm.extensions_v2.webui.contributions import WebUICatalogService
    from jiuwenswarm.extensions_v2.webui.models import RenderTarget, UiActionInput
    from jiuwenswarm.extensions_v2.webui.runtime import WebUIRuntime
    from jiuwenswarm.extensions_v2.webui.transport import RenderTransport

    tmp_path = isolated
    package = f"dataswarm.{domain}.settings"
    source = EXTENSIONS / f"{domain}_settings"
    monkeypatch.setenv("DATASWARM_ENGINE_URL", "https://example.invalid/knowledge/")
    frames = []

    class Push:
        async def send_push(self, message):
            frames.append(message)
            return True

    bus = ExtensionEventBus()
    registry = Registry()
    catalog = WebUICatalogService(lambda: registry.runtime.active_packages())
    runtime = WebUIRuntime(bus=bus, transport=RenderTransport(push=Push()), catalog=catalog)
    await registry.init(bus, host_event_types=runtime.register_event_types, host_handlers=runtime.register_handlers)
    archive = tmp_path / "settings.zip"
    with ZipFile(archive, "w") as zipped:
        for path in (source / "entry.py", source / "manifest.json", *(source / "assets").iterdir()):
            zipped.write(path, path.relative_to(source))
    await registry.open_install_dir(tmp_path / "plugins", report_path=tmp_path / "report.yaml", domain="agentserver")
    await registry.load_installed()
    try:
        (report,) = await registry.install(archive)
        assert report.status == "SUCCESS", report.error
        payload = catalog.current().settings_payload()
        assert not payload["errors"]
        menu, section, item = payload["items"]
        assert section["location"]["menu"] == package + "::" + menu["id"]
        assert item["location"]["section"] == package + "::" + section["id"]
        target = RenderTarget("", "application.settings", package, item["instance_key"], item["scope"])

        async def render(connection):
            result = await runtime.dispatch(UiActionInput("ui.ready", target), connection_id=connection)
            assert result.accepted
            frame = frames.pop()
            assert frame["metadata"] == {"ws_id": connection}
            assert frame["payload"]["event_type"] == "webui.render"
            node = frame["payload"]["root"]
            assert node["component"] == "Button" and node["props"]["target"] == "_blank", node
            href = node["props"]["href"]
            assert href.startswith("/extension-assets/_agent/") and href.endswith("/index.html")
            return href.split("/")[3:5]

        route, resource = await render("browser")
        for _ in range(33):
            assert await render("browser") == [route, resource]
        html, mime = await runtime.resources.read(resource, "index.html", route=route)
        assert mime.startswith("text/html")
        assert f'content="https://example.invalid/knowledge{api}"' in html.decode()
        assert b'id="token"' not in html and b'id="retry"' in html
        for name in ("settings.css", "settings.js"):
            data, _ = await runtime.resources.read(resource, name, route=route)
            assert name.encode() in html and data == (source / "assets" / name).read_bytes()
        other_route, other_resource = await render("other")
        assert other_resource != resource
        with pytest.raises(FileNotFoundError):
            await runtime.resources.read(resource, "index.html", route=other_route)
        await runtime.drop_connection("browser")
        with pytest.raises(FileNotFoundError):
            await runtime.resources.read(resource, "index.html", route=route)
        monkeypatch.setenv("DATASWARM_ENGINE_PUBLIC_URL", "https://other.invalid")
        new_route, new_resource = await render("other")
        updated, _ = await runtime.resources.read(new_resource, "index.html", route=new_route)
        assert f'content="https://other.invalid{api}"' in updated.decode()
        with pytest.raises(FileNotFoundError):
            await runtime.resources.read(other_resource, "index.html", route=other_route)
        await registry.uninstall(package)
        assert not catalog.current().settings_payload()["items"]
        with pytest.raises(FileNotFoundError):
            await runtime.resources.read(new_resource, "index.html", route=new_route)
    finally:
        await registry.begin_shutdown()
        await registry.close()
        await runtime.resources.shutdown()


def draft(**updates):
    return {
        "enabled": True,
        "username": "graph",
        "uri": "bolt://localhost:7687",
        "database": "neo4j",
        "password": "test-password",
        "revision": 0,
        **updates,
    }


@pytest.mark.parametrize("api, page", [(API, "/settings/knowledge-graph/"), (EMBED_API, "/settings/embedding/")])
def test_settings_json_only_sandbox_cors_and_host_checks(service, isolated, api, page):
    for asset in ("", "index.html", "settings.js", "settings.css"):
        assert service.get(page + asset).status_code == 404
    service.headers["Origin"] = "null"
    res = service.get(api)
    assert res.status_code == 200 and data(res)["revision"] == 0
    assert res.headers["access-control-allow-origin"] == "null"
    assert "access-control-allow-credentials" not in res.headers
    assert res.headers["cache-control"] == "no-store" and res.headers["vary"] == "Origin"
    assert not list((isolated / "config").glob("*-settings.token"))
    json_headers = {"Access-Control-Request-Headers": "Content-Type"}
    # 设置本身：GET 读取、PUT 保存；连接测试是一个只接受 POST 的命令。别的请求头和方法都不放行
    for path, methods, write in ((api, ("GET", "PUT"), service.put), (api + TESTED, ("POST",), service.post)):
        for method in methods:
            res = service.options(path, headers={**json_headers, "Access-Control-Request-Method": method})
            assert res.status_code == 204 and res.headers["access-control-allow-origin"] == "null"
            assert res.headers["access-control-allow-headers"] == "Content-Type"
            assert set(res.headers["access-control-allow-methods"].split(", ")) == set(methods)
        for invalid in (
            {"Access-Control-Request-Headers": "Content-Type, X-Other"},
            {"Access-Control-Request-Method": "DELETE"},
            {"Origin": "https://other.example"},
            {"Host": "other.example"},
        ):
            assert service.options(path, headers={**json_headers, "Access-Control-Request-Method": methods[0],
                                                   **invalid}).status_code == 403
        for invalid in ({"Origin": "https://other.example"}, {"Host": "other.example"}):
            # 来源不受信任时先拒绝（403），不给它看参数校验的结果
            res = write(path, headers=invalid, json={})
            assert res.status_code == 403 and "access-control-allow-origin" not in res.headers
        assert write(path, content="{}").status_code == 415
        assert write(path, json={"value": "x" * 16384}).status_code == 413
        res = write(path, json=stale_draft(api))
        assert res.status_code == 409 and res.headers["access-control-allow-origin"] == "null"
        assert res.json()["error"]["code"] == "CONFIG_REVISION_CONFLICT"
    assert service.get(api + TESTED).status_code == 405
    assert service.options(api + TESTED, headers={**json_headers, "Access-Control-Request-Method": "GET"}).status_code == 403
    assert service.options(api, headers={**json_headers, "Access-Control-Request-Method": "POST"}).status_code == 403
    assert service.post(api, json={"enabled": False, "revision": 0}).status_code == 405
    assert data(service.put(api, json={"enabled": False, "revision": 0}))["revision"] == 1


def test_draft_validation_atomic_save_and_no_password_echo(service, isolated, monkeypatch):
    service.headers["Origin"] = "null"
    calls = []
    monkeypatch.setattr(graph_config, "_probe", calls.append)
    before = data(service.get(API))
    assert before["revision"] == 0 and not before["enabled"]
    result = service.post(API + TESTED, json=draft())
    assert result.status_code == 200 and data(service.get(API)) == before
    saved = service.put(API, json=draft())
    assert saved.status_code == 200 and data(saved)["revision"] == 1
    assert len(calls) == 2
    assert data(saved)["password_set"] and "test-password" not in saved.text
    assert data(service.get(API)) == data(saved)
    assert service.put(API, json=draft()).status_code == 409
    assert service.put(API, json={"enabled": True, "revision": 1}).status_code == 200
    assert calls[-1].password == "test-password"
    document = (isolated / "config/graph.json").read_text(encoding="utf-8")
    assert "test-password" not in document and "encrypted_password" in document
    assert (isolated / "config/graph.key").exists()
    for changes in [
        {"uri": "bolt://different:7687"},
        {"username": "other"},
        {"database": "other"},
        {"uri": "bolt://u:p@localhost"},
        {"uri": "file:///bad"},
        {"password": ""},
        {"enabled": "false"},
        {"revision": True},
        {"extra": 1},
    ]:
        res = service.post(API + TESTED, json={"enabled": True, "revision": 2, **changes})
        # 类型和多余字段由接口层拒绝（422），取值是否合法由引擎判断（400）；都不回显密码
        assert res.status_code in {400, 409, 422} and "test-password" not in res.text
    assert len(calls) == 3
    stopped = service.put(API, json={"revision": 2, "enabled": False, "clear_password": True})
    assert not data(stopped)["password_set"] and not graph_config.load().enabled
    assert not graph_config.load().password and len(calls) == 3


def test_failed_probe_does_not_change_current_graph(service, isolated, monkeypatch):
    import neo4j

    def fail(*args, **kwargs):
        raise RuntimeError("test-password")

    service.headers["Origin"] = "null"
    monkeypatch.setattr(neo4j.GraphDatabase, "driver", fail)
    for path, write in ((API, service.put), (API + TESTED, service.post)):
        res = write(path, json=draft())
        assert res.status_code == 422 and "test-password" not in res.text
        assert res.json()["error"]["code"] == "CONFIG_CONNECTION_FAILED"
    assert graph_config.load().revision == 0


def test_legacy_import_and_glossary_refresh(isolated, monkeypatch):
    from dataswarm.knowledge.engine.glossary import sync

    for key, value in {
        "GRAPH_ENABLED": "yes",
        "URI": "bolt://localhost",
        "USERNAME": "user",
        "PASSWORD": "old",
        "DATABASE": "graph",
    }.items():
        monkeypatch.setenv("SEMANTICA_" + key, value)
    graph_config.migrate()
    monkeypatch.setenv("SEMANTICA_PASSWORD", "ignored")
    monkeypatch.setattr(semantica, "GraphBuilderSemanticaAdapter", lambda **kwargs: kwargs)
    monkeypatch.setattr(sync, "_graph_adapter", None)
    monkeypatch.setattr(sync, "_graph_revision", None)
    old = sync._get_graph_adapter()
    assert old["password"] == "old"
    monkeypatch.setattr(graph_config, "_probe", lambda _: None)
    graph_config.apply({"enabled": True, "revision": 1, "password": "replacement"}, test_only=False)
    assert sync._get_graph_adapter()["password"] == "replacement" and old["password"] == "old"
    graph_config.apply({"enabled": False, "revision": 2, "clear_password": True}, test_only=False)
    graph_config.migrate()
    assert not semantica.graph_projection_enabled()
    assert not graph_config.load().password
    with pytest.raises(ValueError, match="disabled"):
        sync._get_graph_adapter()


def test_concurrent_save_rechecks_revision_after_probe(isolated, monkeypatch):
    def save_during_probe(_config):
        graph_config.apply({"revision": 0, "enabled": False, "database": "newer"}, test_only=False)

    monkeypatch.setattr(graph_config, "_probe", save_during_probe)
    with pytest.raises(Conflict):
        graph_config.apply(draft(), test_only=False)
    assert graph_config.load().database == "newer"
    assert not graph_config.load().password


def test_read_only_probe_and_save_failure_keep_last_working_config(service, isolated, monkeypatch):
    from unittest.mock import MagicMock

    import neo4j

    service.headers["Origin"] = "null"
    driver = MagicMock()
    session = driver.__enter__.return_value.session
    factory = MagicMock(return_value=driver)
    monkeypatch.setattr(neo4j.GraphDatabase, "driver", factory)
    response = service.put(API, json=draft())
    assert response.status_code == 200
    session.assert_called_once_with(database="neo4j", default_access_mode=neo4j.READ_ACCESS)
    session.return_value.__enter__.return_value.run.assert_called_once_with("RETURN 1 AS ok")
    factory.side_effect = OSError("test-password")
    failed = service.put(API, json=draft(revision=1, password="new-password"))
    assert failed.status_code == 422 and "password" not in failed.text
    assert data(service.get(API)) == data(response)
    assert graph_config.load().password == "test-password"
    with pytest.raises(ValueError, match="不能清除"):
        graph_config.apply({"revision": 1, "enabled": True, "clear_password": True}, test_only=False)


def test_settings_address_precedence_and_public_host(service, monkeypatch):
    from dataswarm.extension.graph_settings.entry import _api_url

    monkeypatch.delenv("DATASWARM_ENGINE_URL", raising=False)
    monkeypatch.delenv("DATASWARM_ENGINE_PORT", raising=False)
    assert _api_url() == "http://127.0.0.1:30003" + API
    monkeypatch.setenv("DATASWARM_ENGINE_PORT", "35000")
    assert _api_url() == "http://127.0.0.1:35000" + API
    monkeypatch.setenv("DATASWARM_ENGINE_URL", "http://localhost:4567")
    assert _api_url() == "http://localhost:4567" + API
    monkeypatch.setenv("DATASWARM_ENGINE_PUBLIC_URL", "https://data.example.test/tools")
    assert _api_url() == "https://data.example.test/tools" + API
    for origin in ("null", "https://data.example.test"):
        assert data(service.get(API, headers={"Host": "data.example.test", "Origin": origin}))["revision"] == 0
    for invalid in (
        "https://user:password@other.test",
        "http://other.test",
        "https://host:65536",
        "https://host?q=1",
        "https://host#x",
        "https://host/foo\\bar",
        "https://host/\n",
    ):
        monkeypatch.setenv("DATASWARM_ENGINE_PUBLIC_URL", invalid)
        with pytest.raises(ValueError):
            _api_url()


def test_failed_decryption_does_not_reactivate_legacy_credentials(isolated, monkeypatch):
    monkeypatch.setenv("SEMANTICA_PASSWORD", "legacy")
    graph_config.apply(draft(enabled=False), test_only=False)
    (isolated / "config/graph.key").rename(isolated / "config/old.key")
    with pytest.raises(ValueError, match="密钥"):
        graph_config.load()
