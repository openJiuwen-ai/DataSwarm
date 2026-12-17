# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Knowledge-service embedding admin routes with a deterministic local provider."""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from dataswarm.knowledge.engine.metrics import embedding
from dataswarm.knowledge.service.graph_settings import API, EMBED_API, EMBED_PAGE
from tests.unit_tests.dataagent.test_graph_settings import isolated, service  # noqa: F401


@pytest.fixture
def provider():
    calls = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            calls.append((self.path, self.headers.get("Authorization"), payload))
            result = {"data": [{"index": 0, "embedding": [0.1, 0.2, 0.3]}]}
            if payload["model"] == "empty":
                result = {"data": []}
            data = json.dumps(result).encode()
            if payload["model"] == "error":
                data = b"private-secret"
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=http.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{http.server_port}/v1", calls
    finally:
        http.shutdown()
        http.server_close()
        thread.join(timeout=5)


def test_embedding_page_and_probe(service, provider, isolated, monkeypatch):  # noqa: F811
    base, calls = provider
    monkeypatch.delenv("DATASWARM_EMBEDDING_ADMIN_TOKEN", raising=False)
    assert "向量模型设置" in service.get(EMBED_PAGE).text
    assert service.get(EMBED_PAGE + "settings.js").status_code == 200
    assert service.get(EMBED_API).status_code == 403
    token = (isolated / "config/embedding-settings.token").read_text(encoding="utf8")
    service.headers["Authorization"] = "Bearer " + token
    assert service.get(API).status_code == 403
    assert service.get(EMBED_API, headers={"Origin": "https://unrelated.invalid"}).status_code == 403
    before = service.get(EMBED_API).json()
    params = {"enabled": True, "base_url": base + "/embeddings", "model": "sample",
              "api_key": "private-secret", "revision": 0}
    assert service.post(EMBED_API + "/test", json=params).json() == {"ok": True, "dims": 3, "model": "sample"}
    assert service.get(EMBED_API).json() == before
    assert calls == [("/v1/embeddings", "Bearer private-secret",
                      {"input": ["ping"], "model": "sample", "encoding_format": "float"})]
    for invalid in ["empty", "error"]:
        result = service.post(EMBED_API, json={**params, "model": invalid})
        assert result.status_code == 422 and "private-secret" not in result.text
        assert service.get(EMBED_API).json() == before
    result = service.post(EMBED_API, json=params)
    assert result.status_code == 200 and result.json()["api_key_set"]
    assert "private-secret" not in result.text
    assert "private-secret" not in (isolated / "config/embedding.json").read_text(encoding="utf8")
    assert service.post(EMBED_API, json=params).status_code == 409
    monkeypatch.setenv("EMBED_MODEL", "old-model")
    assert embedding.embed_settings()["model"] == "sample"
    assert service.post(EMBED_API + "/test", json={"revision": 1, "enabled": True,
                                                 "base_url": "https://different.invalid"}).status_code == 400
    assert service.post(EMBED_API, json={"revision": 1, "enabled": False, "clear_api_key": True}).status_code == 200
    assert embedding.embed_settings() == {"api_key": "", "base_url": "", "model": ""}
    assert not service.get(EMBED_API).json()["api_key_set"]


@pytest.mark.asyncio
async def test_embedding_plugin_declaration_and_application_render(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from dataswarm.extension.embedding_settings import entry
    from jiuwenswarm.extensions_v2.webui.contributions import load_package_ui
    from jiuwenswarm.extensions_v2.webui.models import RenderTarget, UiActionInput
    from jiuwenswarm.extensions_v2.webui.schema import validate_request

    record = SimpleNamespace(root=Path(entry.__file__).parent, package_id=entry.PACKAGE)
    menu, section, item = load_package_ui(record)
    assert section.settings["location"]["menu"] == entry.PACKAGE + "::" + menu.id
    assert item.settings["location"]["section"] == entry.PACKAGE + "::" + section.id
    target = RenderTarget("", item.slot, entry.PACKAGE, item.settings["instance_key"], "application", "browser")
    ops = SimpleNamespace(ui=SimpleNamespace(render=AsyncMock()))
    monkeypatch.setenv("DATASWARM_ENGINE_PUBLIC_URL", "https://example.invalid/knowledge")
    event = SimpleNamespace(event_input=UiActionInput("ui.ready", target))
    await entry.create_extension().ready(event, ops, AsyncMock(return_value=SimpleNamespace(accepted=True)))
    request = ops.ui.render.await_args.args[0]
    assert validate_request(request).ok
    assert request.root.props["href"] == "https://example.invalid/knowledge/settings/embedding/"


def test_embedding_cache_tracks_endpoint_not_credential(isolated, monkeypatch):  # noqa: F811
    from unittest.mock import AsyncMock

    from dataswarm.knowledge.engine.metrics import embedding_config

    monkeypatch.setattr(embedding_config, "_probe", AsyncMock(return_value=3))
    def save(url, revision):
        embedding_config.apply({"revision": revision, "base_url": url, "model": "same",
                                "api_key": "new-key-" + str(revision), "enabled": True}, test_only=False)
        return embedding._cache_model()

    first = save("https://one.invalid/v1", 0)
    assert first == save("https://one.invalid/v1/embeddings", 1)
    assert first != save("https://two.invalid/v1", 2)
    assert "new-key" not in first and "one.invalid" not in first
    assert embedding.emb_model() == "same"
