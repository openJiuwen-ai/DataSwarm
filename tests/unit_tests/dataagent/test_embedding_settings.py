# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Knowledge-service embedding admin routes with a deterministic local provider."""

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from dataswarm.knowledge.engine.metrics import embedding
from tests.unit_tests.dataagent.test_graph_settings import TESTED, data, isolated, service  # noqa: F401

EMBED_API = "/v1/settings/embedding"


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


def test_embedding_api_and_probe(service, provider, isolated, monkeypatch):  # noqa: F811
    base, calls = provider
    service.headers["Origin"] = "null"
    assert service.get(EMBED_API, headers={"Origin": "https://unrelated.invalid"}).status_code == 403
    before = data(service.get(EMBED_API))
    params = {
        "enabled": True,
        "base_url": base + "/embeddings",
        "model": "sample",
        "api_key": "private-secret",
        "revision": 0,
    }
    assert data(service.post(EMBED_API + TESTED, json=params)) == {"ok": True, "dims": 3, "model": "sample"}
    assert data(service.get(EMBED_API)) == before
    assert calls == [
        ("/v1/embeddings", "Bearer private-secret", {"input": ["ping"], "model": "sample", "encoding_format": "float"})
    ]
    for invalid in ["empty", "error"]:
        result = service.put(EMBED_API, json={**params, "model": invalid})
        assert result.status_code == 422 and "private-secret" not in result.text
        assert data(service.get(EMBED_API)) == before
    result = service.put(EMBED_API, json=params)
    assert result.status_code == 200 and data(result)["api_key_set"]
    assert "private-secret" not in result.text
    assert "private-secret" not in (isolated / "config/embedding.json").read_text(encoding="utf8")
    assert service.put(EMBED_API, json=params).status_code == 409
    monkeypatch.setenv("EMBED_MODEL", "old-model")
    assert embedding.embed_settings()["model"] == "sample"
    # 连接测试和保存收同一张表单：没填的字段沿用已保存的值，换了地址却没重新给密钥由引擎拒绝
    changed = service.post(EMBED_API + TESTED, json={"revision": 1, "enabled": True, "base_url": "https://different.invalid"})
    assert changed.status_code == 400 and changed.json()["error"]["code"] == "BAD_REQUEST"
    assert service.put(EMBED_API, json={"revision": 1, "enabled": False, "clear_api_key": True}).status_code == 200
    assert embedding.embed_settings() == {"api_key": "", "base_url": "", "model": ""}
    assert not data(service.get(EMBED_API))["api_key_set"]


@pytest.mark.asyncio
async def test_embedding_plugin_declaration_and_missing_connection(monkeypatch):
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
    assert entry._api_url() == "https://example.invalid/knowledge" + EMBED_API
    event = SimpleNamespace(event_input=UiActionInput("ui.ready", target))
    await entry.create_extension().ready(event, ops, AsyncMock(return_value=SimpleNamespace(accepted=True)))
    request = ops.ui.render.await_args.args[0]
    assert validate_request(request).ok
    assert request.root.component == "Text" and "href" not in request.root.props


def test_embedding_cache_tracks_endpoint_not_credential(isolated, monkeypatch):  # noqa: F811
    from unittest.mock import AsyncMock

    from dataswarm.knowledge.engine.metrics import embedding_config

    monkeypatch.setattr(embedding_config, "_probe", AsyncMock(return_value=3))

    def save(url, revision):
        embedding_config.apply(
            {
                "revision": revision,
                "base_url": url,
                "model": "same",
                "api_key": "new-key-" + str(revision),
                "enabled": True,
            },
            test_only=False,
        )
        return embedding._cache_model()

    first = save("https://one.invalid/v1", 0)
    assert first == save("https://one.invalid/v1/embeddings", 1)
    assert first != save("https://two.invalid/v1", 2)
    assert "new-key" not in first and "one.invalid" not in first
    assert embedding.emb_model() == "same"
