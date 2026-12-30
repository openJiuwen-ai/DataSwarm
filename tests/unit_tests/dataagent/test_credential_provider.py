# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""G6 凭据提供器：本地元库 Provider、外部 secret 引用、版本轮换与连接池排空。"""
from __future__ import annotations

import pytest

from dataswarm.knowledge.engine.access import db_connector as dbc
from dataswarm.knowledge.engine.access.connectors import errors as connector_errors
from dataswarm.knowledge.engine.access.connectors import sqlalchemy_connector as sa
from dataswarm.knowledge.engine.access.connectors.base import SourceDefinition
from dataswarm.knowledge.engine.access.connectors.manager import ConnectorManager
from dataswarm.knowledge.engine.common import workspace_context as wc
from dataswarm.knowledge.engine.datasource import credentials, service, store
from dataswarm.knowledge.service.v1 import mapping
from dataswarm.knowledge.service.v1.errors import lookup


@pytest.fixture
def meta_env(monkeypatch, tmp_path):
    """One workspace with a temporary SQLite metadata DB and isolated datasource table."""
    meta_db = tmp_path / "meta.db"
    meta_ref = f"sqlite://{meta_db.as_posix()}"

    class _Ctx:
        workspace_id = "ws_a"
        name = "A"
        business_db_ref = ""
        metadata_db_ref = meta_ref

    ctx = _Ctx()
    monkeypatch.setattr(wc, "resolve", lambda wid=None: ctx)
    monkeypatch.setattr(wc, "current_workspace", lambda: ctx)
    monkeypatch.setattr(wc, "selected_workspace_id", lambda: req if (req := getattr(ctx, "selected", "ws_a")) else "")
    monkeypatch.setattr(wc, "list_workspaces", lambda: [ctx])
    monkeypatch.setenv("JIUWENSWARM_DATASOURCE_DB", meta_ref)
    monkeypatch.setattr(store, "_initialized_refs", set())
    monkeypatch.setattr(service, "_trigger_binding_collection", lambda *args, **kwargs: {"status": "ok"})
    monkeypatch.setattr(service, "_trigger_schema_derivation", lambda *args, **kwargs: {"status": "ok"})
    monkeypatch.setattr(dbc, "_SOURCE_CREDS_CACHE", {})
    return meta_db


def _insert_mysql(source_id: str = "orders", *, password: str = "old-pw", credential_ref: str = "") -> dict:
    config = {"host": "db.invalid", "port": 3306, "database": "biz", "user": "analyst"}
    if password:
        config["password"] = password
    store.insert_source(
        source_id, "mysql", source_id, config, "mysql://db.invalid:3306/biz",
        workspace_id="ws_a", credential_ref=credential_ref,
    )
    return store.get_source(source_id, workspace_id="ws_a")


def test_local_provider_reads_metadata_credentials_and_version(meta_env):
    _insert_mysql()
    provider = credentials.LocalCredentialProvider()
    cred = provider.get_credential("ws_a", "orders")
    assert cred.workspace_id == "ws_a" and cred.source_id == "orders"
    assert cred.credential_ref == "" and cred.version == "1"
    assert dict(cred.values) == {"password": "old-pw"}
    assert provider.credential_version("ws_a", "orders") == "1"
    row = store.get_source("orders", workspace_id="ws_a")
    assert credentials.resolve_source_credential(row).values == {"password": "old-pw"}


def test_secret_rotation_advances_credential_version_only(meta_env):
    old = _insert_mysql()
    store.update_source_row(
        "orders", "mysql", "orders",
        {"host": "db.invalid", "port": 3306, "database": "biz", "user": "analyst", "password": "new-pw"},
        "mysql://db.invalid:3306/biz", workspace_id="ws_a", description="",
    )
    row = store.get_source("orders", workspace_id="ws_a")
    assert row["credential_version"] == int(old["credential_version"]) + 1
    assert row["credential_version"] == 2
    assert row["config_version"] == old["config_version"]
    assert row["binding_generation"] == old["binding_generation"]
    cred = credentials.LocalCredentialProvider().get_credential("ws_a", "orders")
    assert cred.version == "2" and dict(cred.values) == {"password": "new-pw"}


def test_local_provider_refuses_external_credential_ref(meta_env):
    _insert_mysql(credential_ref="secret://workspace/orders")
    provider = credentials.LocalCredentialProvider()
    with pytest.raises(connector_errors.CredentialUnavailableError):
        provider.get_credential("ws_a", "orders", "secret://workspace/orders")
    row = store.get_source("orders", workspace_id="ws_a")
    with pytest.raises(connector_errors.CredentialUnavailableError):
        credentials.resolve_source_credential(row)


class _FakeProvider(credentials.CredentialProvider):
    def __init__(self, values, version="v1", error=None):
        self.values = values
        self.version = version
        self.error = error
        self.calls: list[tuple[str, str, str]] = []

    def get_credential(self, workspace_id: str, source_id: str, credential_ref: str = "") -> credentials.SourceCredential:
        self.calls.append((workspace_id, source_id, credential_ref))
        if self.error is not None:
            raise self.error
        return credentials.SourceCredential(workspace_id, source_id, credential_ref, self.version, self.values)

    def credential_version(self, workspace_id: str, source_id: str, credential_ref: str = "") -> str:
        return self.version


def test_external_provider_resolves_by_credential_ref_and_fails_closed():
    provider = _FakeProvider({"password": "from-secret"}, version="v7")
    row = {
        "source_id": "orders", "workspace_id": "ws_a", "source_type": "mysql", "enabled": True,
        "config_version": 1, "config": {"host": "h", "port": 3306, "database": "d", "user": "u"},
        "credential_ref": "secret://orders", "credential_version": 1,
    }
    with credentials.use_credential_provider(provider):
        source = ConnectorManager(lambda sid: row).source("orders")
    assert source.credential_ref == "secret://orders" and source.credential_version == "v7"
    assert source.config["password"] == "from-secret"
    assert provider.calls == [("ws_a", "orders", "secret://orders")]

    failing = _FakeProvider({}, error=connector_errors.CredentialUnavailableError("secret manager unavailable"))
    with credentials.use_credential_provider(failing), pytest.raises(connector_errors.CredentialUnavailableError):
        ConnectorManager(lambda sid: row).source("orders")


def test_credential_unavailable_maps_to_retryable_503_error():
    error = mapping.translate(connector_errors.CredentialUnavailableError("secret manager unavailable"))
    assert error is not None and error.code == "CREDENTIAL_UNAVAILABLE"
    registered = lookup("CREDENTIAL_UNAVAILABLE")
    assert registered.status == 503 and registered.retryable is True


def test_credential_rotation_rebuilds_pool_and_drains_old_engine(monkeypatch):
    engines = []

    class _FakeEngine:
        def __init__(self, url):
            self.url = url
            self.disposed = 0

        def dispose(self):
            self.disposed += 1

    def _create_engine(url, **kwargs):
        engine = _FakeEngine(url)
        engines.append(engine)
        return engine

    monkeypatch.setattr(sa, "create_engine", _create_engine)
    sa.clear_engine_cache()
    source_v1 = SourceDefinition(
        "orders", "mysql", "orders", "sqlalchemy",
        {"host": "h", "port": 3306, "database": "d", "user": "u", "password": "old"},
        credential_version="1",
    )
    source_v2 = SourceDefinition(
        "orders", "mysql", "orders", "sqlalchemy",
        {"host": "h", "port": 3306, "database": "d", "user": "u", "password": "new"},
        credential_version="2",
    )
    first = sa.SQLAlchemyConnector(source_v1)._engine()
    assert first is engines[0] and first.url.password == "old"
    second = sa.SQLAlchemyConnector(source_v2)._engine()
    assert second is engines[1] and second.url.password == "new"
    assert first.disposed == 1
    assert list(sa._ENGINE_CACHE.values()) == [second]
    sa.clear_engine_cache()


def test_create_source_credential_ref_stores_only_reference(meta_env, monkeypatch):
    monkeypatch.setattr(service, "_probe_blocked", lambda adapter, config: None)
    provider = _FakeProvider({"password": "from-secret"}, version="v3")
    with credentials.use_credential_provider(provider):
        result = service.create_source({
            "source_id": "orders", "type": "mysql", "host": "db.invalid", "port": 3306,
            "database": "biz", "user": "analyst", "credential_ref": "secret://orders",
            "description": "", "workspace_id": "ws_a",
        })
    assert result["ok"] is True, result
    row = store.get_source("orders", workspace_id="ws_a")
    assert row["credential_ref"] == "secret://orders"
    assert "password" not in row["config"] and "credential_ref" not in row["config"]
    assert row["credential_version"] == 1
    listed = service.list_datasources("ws_a")["datasources"][0]
    assert listed["credential_ref"] == "secret://orders" and listed["credential_version"] == 1
    assert "from-secret" not in repr(listed)


def test_credential_ref_registration_fails_closed_without_external_provider(meta_env, monkeypatch):
    monkeypatch.setattr(service, "_probe_blocked", lambda adapter, config: None)
    result = service.create_source({
        "source_id": "orders", "type": "mysql", "host": "db.invalid", "port": 3306,
        "database": "biz", "user": "analyst", "credential_ref": "secret://orders",
        "workspace_id": "ws_a",
    })
    assert result["ok"] is False and result["error_code"] == "CREDENTIAL_UNAVAILABLE"
    assert store.get_source("orders", workspace_id="ws_a") is None


def test_source_access_resolves_external_credentials_without_stale_fallback(meta_env):
    from dataswarm.knowledge.engine.datasource import access

    _insert_mysql(credential_ref="secret://orders", password="")
    with pytest.raises(connector_errors.CredentialUnavailableError):
        access.resolve_source("orders", workspace_id="ws_a")
    provider = _FakeProvider({"password": "from-secret"}, version="v9")
    with credentials.use_credential_provider(provider):
        resolved = access.resolve_source("orders", workspace_id="ws_a")
        source = resolved.manager().source("orders")
        assert resolved.public_context()["credential_version"] == "v9"
    assert source.config["password"] == "from-secret"
    assert provider.calls[-1] == ("ws_a", "orders", "secret://orders")


def test_service_update_rotates_credential_version_through_provider(meta_env, monkeypatch):
    monkeypatch.setattr(service, "_probe_blocked", lambda adapter, config: None)
    _insert_mysql(password="old-pw")
    result = service.update_source({
        "source_id": "orders", "workspace_id": "ws_a", "type": "mysql",
        "host": "db.invalid", "port": 3306, "database": "biz", "user": "analyst",
        "password": "new-pw", "description": "",
    })
    assert result["ok"] is True, result
    row = store.get_source("orders", workspace_id="ws_a")
    assert row["credential_version"] == 2 and row["config"]["password"] == "new-pw"
    assert credentials.LocalCredentialProvider().get_credential("ws_a", "orders").version == "2"


def test_connector_errors_redact_provider_secret_values(meta_env):
    from dataswarm.knowledge.engine.datasource import access

    _insert_mysql(credential_ref="secret://orders", password="")
    resolved = access.ResolvedSource("ws_a", store.get_source("orders", workspace_id="ws_a"))
    provider = _FakeProvider({"password": "super-secret-value"})
    with credentials.use_credential_provider(provider):
        detail = access._redacted_detail(
            RuntimeError("login failed for secret super-secret-value at mysql://u:super-secret-value@host/db"),
            resolved,
        )
    assert "super-secret-value" not in detail
    assert "secret" in detail  # non-secret words remain readable


def test_create_source_credential_ref_conflicts_with_inline_secret(meta_env, monkeypatch):
    monkeypatch.setattr(service, "_probe_blocked", lambda adapter, config: None)
    result = service.create_source({
        "source_id": "orders", "type": "mysql", "host": "db.invalid", "port": 3306,
        "database": "biz", "user": "analyst", "password": "inline", "credential_ref": "secret://orders",
        "workspace_id": "ws_a",
    })
    assert result["ok"] is False and result["error_code"] == "CREDENTIAL_REF_CONFLICT"
    assert store.get_source("orders", workspace_id="ws_a") is None
