# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""/v1 的实例级设置接口：图谱、向量和知识抽取配置。使用测试进程的临时数据目录。"""

from __future__ import annotations

import pytest

from dataswarm.knowledge.service.v1 import openapi, registry
from dataswarm.knowledge.service.v1.domains import settings  # noqa: F401  注册接口
from tests.unit_tests.knowledge_engine.v1.edke_helpers import call, data_of

PORT = 30003
LOCAL = {"client_address": "127.0.0.1", "local_port": PORT}
SANDBOX = {"Host": f"127.0.0.1:{PORT}", "Origin": "null"}


def _local(method: str, path: str, body=None, headers=None, **overrides):
    options = {**LOCAL, **overrides}
    return call(method, path, body, {**SANDBOX, **(headers or {})}, **options)


@pytest.fixture(scope="module")
def loaded():
    return registry.load()


def test_settings_requests_need_a_trusted_page_origin(loaded):
    status, payload = call("GET", "/v1/settings/graph", client_address="127.0.0.1", local_port=PORT)
    assert status == 403 and payload["error"]["code"] == "ACCESS_DENIED" and "Host" not in payload["error"]["message"]

    status, _payload = _local("GET", "/v1/settings/graph", headers={"Origin": "https://evil.example"})
    assert status == 403

    status, _payload = _local("GET", "/v1/settings/graph", headers={"Origin": "null", "Host": f"evil.example:{PORT}"})
    assert status == 403

    # 同名请求头出现两次：HTTP 层把它们拼在一起，这里必须被拒绝
    status, _payload = _local("GET", "/v1/settings/graph",
                              headers={"Host": f"127.0.0.1:{PORT}, 127.0.0.1:{PORT}"})
    assert status == 403

    status, _payload = _local("GET", "/v1/settings/graph", client_address="10.0.0.9")
    assert status == 403


def test_configured_https_public_url_is_accepted_only_same_origin(loaded, monkeypatch):
    monkeypatch.setenv("DATASWARM_ENGINE_PUBLIC_URL", "https://ke.example.com")
    accepted = call("GET", "/v1/settings/graph", headers={"Host": "ke.example.com", "Origin": "null"},
                    client_address="10.0.0.9", local_port=PORT)
    assert accepted[0] == 200
    rejected = call("GET", "/v1/settings/graph", headers={"Host": "ke.example.com", "Origin": "https://evil.example"},
                    client_address="10.0.0.9", local_port=PORT)
    assert rejected[0] == 403
    monkeypatch.delenv("DATASWARM_ENGINE_PUBLIC_URL")


def test_graph_settings_read_replace_and_test(loaded):
    status, payload = _local("GET", "/v1/settings/graph")
    assert status == 200
    current = data_of(payload)
    assert set(current) == {"enabled", "uri", "username", "database", "password_set", "revision"}
    assert current["enabled"] is False and current["password_set"] is False

    status, payload = _local("PUT", "/v1/settings/graph", {"revision": current["revision"], "enabled": False,
                                                           "uri": "bolt://graph.example:7687", "username": "neo"})
    assert status == 200
    saved = data_of(payload)
    assert saved["uri"] == "bolt://graph.example:7687" and saved["revision"] == current["revision"] + 1
    assert "password" not in saved

    status, payload = _local("PUT", "/v1/settings/graph", {"revision": current["revision"], "enabled": False})
    assert status == 409 and payload["error"]["code"] == "CONFIG_REVISION_CONFLICT"

    status, payload = _local("PUT", "/v1/settings/graph", {"revision": saved["revision"], "enabled": False,
                                                           "extra": 1})
    assert status == 422 and payload["error"]["details"]["fields"][0]["name"] == "body.extra"

    status, payload = _local("PUT", "/v1/settings/graph", {"revision": saved["revision"], "enabled": False,
                                                           "uri": "x" * (17 * 1024)})
    assert status == 413 and payload["error"]["code"] == "PAYLOAD_TOO_LARGE"

    # 测试连接总要真正探测图谱；测试环境里连不上，所以是「连接失败」的可重试说明，并且不带回提交的密码
    status, payload = _local("POST", "/v1/settings/graph:test", {"revision": saved["revision"], "enabled": False,
                                                                 "uri": "bolt://graph.example:7687", "username": "neo",
                                                                 "password": "secret-pass-1"})
    assert status == 422 and payload["error"]["code"] == "CONFIG_CONNECTION_FAILED"
    assert "secret-pass-1" not in str(payload)
    status, _payload = _local("GET", "/v1/settings/graph")
    assert data_of(_payload)["revision"] == saved["revision"]  # 测试连接不保存

    status, _payload = _local("PATCH", "/v1/settings/graph", {"enabled": True})
    assert status == 405


def test_embedding_settings_shape(loaded):
    status, payload = _local("GET", "/v1/settings/embedding")
    assert status == 200
    assert set(data_of(payload)) == {"enabled", "base_url", "model", "api_key_set", "revision"}
    status, payload = _local("PUT", "/v1/settings/embedding", {"revision": 0, "enabled": False, "api_key_set": True})
    assert status == 422 and payload["error"]["details"]["fields"][0]["name"] == "body.api_key_set"


def test_knowledge_extraction_settings_round_trip(loaded):
    status, payload = call("GET", "/v1/settings/knowledge-extraction")
    assert status == 200
    assert set(data_of(payload)) == {"configured", "env_override", "config"}
    before = data_of(payload)["configured"]

    status, payload = call("PUT", "/v1/settings/knowledge-extraction",
                           {"model_name": "m", "api_key": "k" * 8, "api_base": "https://llm.example/v1"})
    assert status == 200
    saved = data_of(payload)
    assert saved["configured"] is True and saved["config"]["client_provider"] == "OpenAI"

    status, payload = call("PUT", "/v1/settings/knowledge-extraction", {"model_name": "m"})
    assert status == 422

    status, payload = call("DELETE", "/v1/settings/knowledge-extraction")
    assert status == 200 and data_of(payload)["configured"] is False
    assert before in (True, False)


def test_knowledge_extraction_settings_connection_test(loaded, monkeypatch):
    from dataswarm.knowledge.engine.knowledge import extraction_llm

    calls = []

    def fake_complete(self, system_prompt, user_prompt, *, temperature=0.0):
        calls.append((self.model, self.protocol, self.disable_thinking))
        return '{"ok": true}'

    monkeypatch.setattr(extraction_llm.ExtractionLLMProvider, "complete", fake_complete)
    body = {"model_name": "m", "api_key": "k" * 8, "api_base": "https://llm.example/v1", "enable_thinking": True}
    status, payload = call("POST", "/v1/settings/knowledge-extraction:test", body)
    assert status == 200 and data_of(payload) == {"ok": True, "model": "m", "protocol": "openai"}
    assert calls == [("m", "openai", False)]

    status, payload = call("POST", "/v1/settings/knowledge-extraction:test",
                           {**body, "client_provider": "Anthropic", "enable_thinking": False})
    assert status == 200 and data_of(payload)["protocol"] == "anthropic"
    assert calls[-1][:2] == ("m", "anthropic")

    status, payload = call("POST", "/v1/settings/knowledge-extraction:test", {"model_name": "m"})
    assert status == 422

    def failing_complete(self, system_prompt, user_prompt, *, temperature=0.0):
        raise extraction_llm.ExtractionLLMError("extraction request failed: ConnectError, status=None")

    monkeypatch.setattr(extraction_llm.ExtractionLLMProvider, "complete", failing_complete)
    status, payload = call("POST", "/v1/settings/knowledge-extraction:test", body)
    assert status == 422 and payload["error"]["code"] == "CONFIG_CONNECTION_FAILED"


def test_settings_operations_are_documented(loaded):
    document = openapi.build_document(registry.ROUTER)
    assert {path for path in document["paths"] if path.startswith("/v1/settings")} == {
        "/v1/settings/graph", "/v1/settings/graph:test", "/v1/settings/embedding",
        "/v1/settings/embedding:test", "/v1/settings/knowledge-extraction",
        "/v1/settings/knowledge-extraction:test",
    }
    graph = document["paths"]["/v1/settings/graph"]["put"]
    assert graph["x-capability"] == "settings:manage" and graph["x-max-body-bytes"] == 16384
    assert document["components"]["schemas"]["ReplaceGraphSettingsRequest"]["additionalProperties"] is False
