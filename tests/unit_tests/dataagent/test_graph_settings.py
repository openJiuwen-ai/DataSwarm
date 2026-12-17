# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Exercise the real V2 catalog, service HTTP boundary and versioned graph adapters."""
import json
import threading
from pathlib import Path
from zipfile import ZipFile

import httpx
import pytest

from dataswarm.knowledge.engine.common.settings_store import Conflict
from dataswarm.knowledge.engine.semantic import graph_config, semantica
from dataswarm.knowledge.service import __main__ as engine
from dataswarm.knowledge.service.graph_settings import API, PAGE

PACKAGE = "dataswarm.graph.settings"
SOURCE = Path(__file__).resolve().parents[3] / "dataswarm/extension/graph_settings"


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("JIUWENSWARM_DATA_DIR", str(tmp_path))
    for key in ("GRAPH_ENABLED", "URI", "PASSWORD", "DATABASE", "USERNAME"):
        monkeypatch.delenv("SEMANTICA_" + key, raising=False)
    monkeypatch.delenv("DATASWARM_ENGINE_PUBLIC_URL", raising=False)
    monkeypatch.delenv("DATASWARM_GRAPH_ADMIN_TOKEN", raising=False)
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
async def test_graph_settings_zip_renders_authorized_route_in_real_application_slot(service, tmp_path, monkeypatch):
    from openjiuwen.core.events import ExtensionEventBus
    from openjiuwen.core.extension.registry import Registry

    from jiuwenswarm.extensions_v2.webui.contributions import WebUICatalogService
    from jiuwenswarm.extensions_v2.webui.models import RenderTarget, UiActionInput
    from jiuwenswarm.extensions_v2.webui.runtime import WebUIRuntime
    from jiuwenswarm.extensions_v2.webui.transport import RenderTransport

    monkeypatch.setenv("DATASWARM_ENGINE_URL", str(service.base_url))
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
        for path in SOURCE.iterdir():
            if path.is_file():
                zipped.write(path, path.name)
    await registry.open_install_dir(tmp_path / "plugins", report_path=tmp_path / "report.yaml", domain="agentserver")
    await registry.load_installed()
    try:
        report, = await registry.install(archive)
        assert report.status == "SUCCESS", report.error
        payload = catalog.current().settings_payload()
        assert not payload["errors"]
        menu, section, item = payload["items"]
        assert section["location"]["menu"] == PACKAGE + "::" + menu["id"]
        assert item["location"]["section"] == PACKAGE + "::" + section["id"]
        target = RenderTarget("", "application.settings", PACKAGE, item["instance_key"], item["scope"])
        result = await runtime.dispatch(UiActionInput("ui.ready", target), connection_id="browser")
        assert result.accepted
        frame, = frames
        assert frame["metadata"] == {"ws_id": "browser"}
        assert frame["payload"]["event_type"] == "webui.render", frame
        assert str(service.base_url).rstrip("/") + PAGE in json.dumps(frame)
        assert "password" not in json.dumps(frame)
        page = service.get(PAGE)
        assert page.status_code == 200 and "图谱管理令牌" in page.text
        for asset in ("settings.css", "settings.js"):
            assert service.get(PAGE + asset).status_code == 200
        await registry.uninstall(PACKAGE)
        assert not catalog.current().settings_payload()["items"]
    finally:
        await registry.begin_shutdown()
        await registry.close()


def authorize(client, root):
    assert client.get(PAGE).status_code == 200
    secret = (root / "config/graph-settings.token").read_text(encoding="utf8")
    client.headers["Authorization"] = "Bearer " + secret
    return secret


def draft(**updates):
    return {"enabled": True, "username": "graph", "uri": "bolt://localhost:7687",
            "database": "neo4j", "password": "test-password", "revision": 0, **updates}


def test_rejects_cross_origin_and_missing_admin_token(service, isolated):
    for method, path in [("GET", API), ("POST", API), ("POST", API + "/test")]:
        assert service.request(method, path).status_code == 403
    token = authorize(service, isolated)
    assert token not in service.get(PAGE).text
    assert service.get(API).status_code == 200
    for method in ("OPTIONS", "POST", "GET"):
        res = service.request(method, API, headers={"Origin": "https://other.example"})
        assert res.status_code == 403 and "access-control-allow-origin" not in res.headers
    assert service.get(API, headers={"Host": "other.example"}).status_code == 403
    assert service.get(API, headers={"Authorization": "Bearer invalid"}).status_code == 403
    assert service.get(PAGE + "graph.json").status_code == 404


def test_draft_validation_atomic_save_and_no_password_echo(service, isolated, monkeypatch):
    authorize(service, isolated)
    calls = []
    monkeypatch.setattr(graph_config, "_probe", calls.append)
    before = service.get(API).json()
    assert before["revision"] == 0 and not before["enabled"]
    result = service.post(API + "/test", json=draft())
    assert result.status_code == 200 and service.get(API).json() == before
    saved = service.post(API, json=draft())
    assert saved.status_code == 200 and saved.json()["revision"] == 1
    assert len(calls) == 2
    assert saved.json()["password_set"] and "test-password" not in saved.text
    assert service.get(API).json() == saved.json()
    assert service.post(API, json=draft()).status_code == 409
    assert service.post(API, json={"enabled": True, "revision": 1}).status_code == 200
    assert calls[-1].password == "test-password"
    document = (isolated / "config/graph.json").read_text(encoding="utf-8")
    assert "test-password" not in document and "encrypted_password" in document
    assert (isolated / "config/graph.key").exists()
    for changes in [{"uri": "bolt://different:7687"}, {"username": "other"}, {"database": "other"},
                    {"uri": "bolt://u:p@localhost"}, {"uri": "file:///bad"}, {"password": ""},
                    {"enabled": "false"}, {"revision": True}, {"extra": 1}]:
        res = service.post(API + "/test", json={"enabled": True, "revision": 2, **changes})
        assert res.status_code in {400, 409} and "test-password" not in res.text
    assert len(calls) == 3
    stopped = service.post(API, json={"revision": 2, "enabled": False, "clear_password": True})
    assert not stopped.json()["password_set"] and not graph_config.load().enabled
    assert not graph_config.load().password and len(calls) == 3


def test_failed_probe_does_not_change_current_graph(service, isolated, monkeypatch):
    import neo4j

    def fail(*args, **kwargs):
        raise RuntimeError("test-password")

    authorize(service, isolated)
    monkeypatch.setattr(neo4j.GraphDatabase, "driver", fail)
    for path in (API, API + "/test"):
        res = service.post(path, json=draft())
        assert res.status_code == 422 and "test-password" not in res.text
    assert graph_config.load().revision == 0


def test_legacy_import_and_glossary_refresh(isolated, monkeypatch):
    from dataswarm.knowledge.engine.glossary import sync

    for key, value in {"GRAPH_ENABLED": "yes", "URI": "bolt://localhost", "USERNAME": "user",
                       "PASSWORD": "old", "DATABASE": "graph"}.items():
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

    authorize(service, isolated)
    driver = MagicMock()
    session = driver.__enter__.return_value.session
    factory = MagicMock(return_value=driver)
    monkeypatch.setattr(neo4j.GraphDatabase, "driver", factory)
    response = service.post(API, json=draft())
    assert response.status_code == 200
    session.assert_called_once_with(database="neo4j", default_access_mode=neo4j.READ_ACCESS)
    session.return_value.__enter__.return_value.run.assert_called_once_with("RETURN 1 AS ok")
    factory.side_effect = OSError("test-password")
    failed = service.post(API, json=draft(revision=1, password="new-password"))
    assert failed.status_code == 422 and "password" not in failed.text
    assert service.get(API).json() == response.json()
    assert graph_config.load().password == "test-password"
    with pytest.raises(ValueError, match="不能清除"):
        graph_config.apply({"revision": 1, "enabled": True, "clear_password": True}, test_only=False)


def test_admin_auth_and_public_url_are_separate_from_graph_secrets(service, monkeypatch, isolated):
    from dataswarm.extension.graph_settings.entry import _settings_url

    monkeypatch.setenv("DATASWARM_GRAPH_ADMIN_TOKEN", "private-admin")
    monkeypatch.setenv("DATASWARM_ENGINE_PUBLIC_URL", "https://data.example.test/tools")
    assert _settings_url() == "https://data.example.test/tools" + PAGE
    headers = {"Host": "data.example.test", "Origin": "https://data.example.test",
               "Authorization": "Bearer private-admin"}
    res = service.get(API, headers=headers)
    assert res.status_code == 200 and "private-admin" not in res.text
    assert not (isolated / "config/graph-settings.token").exists()
    monkeypatch.setenv("DATASWARM_ENGINE_PUBLIC_URL", "http://user:password@other.test")
    with pytest.raises(ValueError):
        _settings_url()


def test_failed_decryption_does_not_reactivate_legacy_credentials(isolated, monkeypatch):
    monkeypatch.setenv("SEMANTICA_PASSWORD", "legacy")
    graph_config.apply(draft(enabled=False), test_only=False)
    (isolated / "config/graph.key").rename(isolated / "config/old.key")
    with pytest.raises(ValueError, match="密钥"):
        graph_config.load()
