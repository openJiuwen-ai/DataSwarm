# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Knowledge engine serves the embedded business SPA shell and its built assets."""
from __future__ import annotations

import threading
import urllib.error
import urllib.request

import pytest

from dataswarm.knowledge.service import __main__ as service


@pytest.fixture
def engine_url():
    server = service.create_server("127.0.0.1", 0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    service.install_handler(server)
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()
    thread.join(timeout=5)


@pytest.fixture
def frontend_dist(tmp_path, monkeypatch):
    dist = tmp_path / "dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text("<!doctype html><title>DataSwarm</title>", encoding="utf-8")
    (dist / "assets" / "app.js").write_text("console.log('ok')", encoding="utf-8")
    (dist / "assets" / "app.css").write_text("body{}", encoding="utf-8")
    monkeypatch.setenv("DATASWARM_FRONTEND_DIST", str(dist))
    return dist


def _request(url: str, method: str = "GET") -> tuple[int, object, str]:
    request = urllib.request.Request(url, method=method)
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            return response.status, response.headers, response.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.headers, exc.read().decode("utf-8")


def test_embed_serves_spa_shell(engine_url, frontend_dist):
    status, headers, body = _request(f"{engine_url}/embed?page=glossary&workspace_id=default-ws&embed=1")
    assert status == 200
    assert headers.get("Content-Type") == "text/html; charset=utf-8"
    assert "DataSwarm" in body


def test_embed_serves_static_assets_with_mime(engine_url, frontend_dist):
    status, headers, body = _request(f"{engine_url}/assets/app.js")
    assert status == 200 and body == "console.log('ok')"
    assert "javascript" in headers.get("Content-Type", "")
    status, headers, body = _request(f"{engine_url}/assets/app.css")
    assert status == 200 and body == "body{}"
    assert headers.get("Content-Type", "").startswith("text/css")


def test_spa_routes_fall_back_to_index(engine_url, frontend_dist):
    for path in ("/dataagent/knowledge/review", "/data-management/tables", "/dataagent/semantic-browser?view=graph",
                 "/dataagent/releases?release=rel_x"):
        status, headers, body = _request(f"{engine_url}{path}")
        assert status == 200, path
        assert headers.get("Content-Type") == "text/html; charset=utf-8"
        assert "DataSwarm" in body


def test_analysis_trace_is_not_a_standalone_page(engine_url, frontend_dist):
    status, _, _ = _request(f"{engine_url}/dataagent/analysis-trace")
    assert status == 404


def test_embed_rejects_traversal_and_missing_assets(engine_url, frontend_dist):
    status, _, _ = _request(f"{engine_url}/assets/../index.html")
    assert status == 404
    status, _, _ = _request(f"{engine_url}/assets/missing.js")
    assert status == 404


def test_embed_returns_503_when_dist_missing(engine_url, tmp_path, monkeypatch):
    monkeypatch.setenv("DATASWARM_FRONTEND_DIST", str(tmp_path / "missing-dist"))
    status, _, body = _request(f"{engine_url}/embed")
    assert status == 503
    assert "frontend_dist_missing" in body


def test_api_routes_are_not_shadowed_by_frontend(engine_url, frontend_dist):
    status, _, _ = _request(f"{engine_url}/api/unknown")
    assert status == 404
    status, _, _ = _request(f"{engine_url}/healthz")
    assert status == 200
