# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Datasource identity isolation without opening a database or remote service."""
from __future__ import annotations

from pathlib import Path

import pytest

from dataswarm.knowledge.engine.access import db_connector as dbc
from dataswarm.knowledge.engine.common import workspace_context as wc
from dataswarm.knowledge.engine.databases import service as svc
from dataswarm.knowledge.service.v1.domains import data_sources  # noqa: F401 —— 导入即登记接口
from tests.unit_tests.knowledge_engine.v1.edke_helpers import call


@pytest.fixture(autouse=True)
def no_connection_defaults(monkeypatch):
    monkeypatch.setattr(dbc, "_read_config_section", lambda _: {})
    monkeypatch.setattr(dbc, "_lookup_source_credentials", lambda *a, **k: {})


DIFFERENT_TARGETS = [
    ("redis://same.invalid:6379/0", "redis://same.invalid:6379/9"),
    ("ddl://0000000000000000", "ddl://1111111111111111"),
    ("mongodb://same.invalid:27017/a", "mongodb://same.invalid:27017/b"),
    ("hbase://first.invalid:9090", "hbase://second.invalid:9090"),
]


def workspace(monkeypatch, ref):
    from dataswarm.knowledge.engine.datasource import store as ds_store

    context = wc.WorkspaceContext("bound", "Bound source", ref, "sqlite://isolated-metadata.db")
    monkeypatch.setattr(wc, "resolve", lambda *a, **k: context)
    monkeypatch.setattr(wc, "selected_workspace_id", lambda: None)
    monkeypatch.setattr(ds_store, "list_sources_readonly", lambda workspace_id=None: [
        {"source_id": "src", "workspace_id": "bound", "source_type": "redis", "enabled": True,
         "db_ref": ref, "config": {}}])
    return context


@pytest.mark.parametrize("bound,requested", DIFFERENT_TARGETS)
def test_different_targets_do_not_pass_workspace_binding(monkeypatch, bound, requested):
    workspace(monkeypatch, bound)
    assert wc.normalize_db_ref(bound) != wc.normalize_db_ref(requested)
    with pytest.raises(wc.WorkspaceRefNotAllowed):
        wc.validate_ref_in_workspace("bound", "business", requested)


@pytest.mark.parametrize("bound,requested", [
    ("redis://HOST.invalid:6379/0", "redis://host.invalid/00"),
    ("ddl://0123456789abcdef", "ddl://0123456789abcdef"),
    ("mongodb://HOST.invalid:27017/orders", "mongodb://host.invalid/orders"),
    ("hbase://HOST.invalid:9090", "hbase://host.invalid"),
    ("mysql://HOST.invalid:3306/orders", "mysql://host.invalid/orders"),
    ("doris://HOST.invalid:9030/orders", "doris://host.invalid/orders"),
    ("postgresql://HOST.invalid:5432/orders", "postgresql://host.invalid/orders"),
    ("sqlserver://HOST.invalid:1433/orders", "sqlserver://host.invalid/orders"),
])
def test_equivalent_identity_returns_the_saved_ref(monkeypatch, bound, requested):
    workspace(monkeypatch, bound)
    assert wc.normalize_db_ref(bound) == wc.normalize_db_ref(requested)
    assert wc.validate_ref_in_workspace("bound", "business", requested) == bound


def test_sqlite_and_file_source_canonicalization_is_preserved(tmp_path):
    relative = Path("identity-fixture.db")
    assert wc.normalize_db_ref(f"sqlite://{relative}") == wc.normalize_db_ref(
        f"sqlite://{relative.resolve()}"
    )
    source = tmp_path / "orders.csv"
    ref = dbc.build_file_source_ref("csv", str(source), "orders")
    equivalent = dbc.build_file_source_ref("csv", str(tmp_path / "." / "orders.csv"), "orders")
    other_table = dbc.build_file_source_ref("csv", str(source), "payments")
    assert wc.normalize_db_ref(ref) == wc.normalize_db_ref(equivalent)
    assert wc.normalize_db_ref(ref) != wc.normalize_db_ref(other_table)


@pytest.mark.parametrize("ref", [
    "redis://host.invalid/0",
    "mongodb://host.invalid/orders",
    "mysql://host.invalid/orders",
])
def test_normalized_identity_excludes_connection_secrets(monkeypatch, ref):
    secret = "identity-secret-sentinel"
    monkeypatch.setattr(dbc, "_read_config_section", lambda _: {
        "user": secret, "password": secret, "access_key_id": secret,
        "access_key_secret": secret,
    })
    normalized = wc.normalize_db_ref(ref)
    assert secret not in normalized
    assert not any(key in normalized for key in ("password", "access_key"))


TABLES = "/v1/workspaces/bound/data-sources/src/catalog/tables"
ROUTES = [
    (TABLES, "list_tables"),
    (f"{TABLES}/orders", "get_table_detail"),
    (f"{TABLES}/orders/page", "preview_table"),
]


@pytest.mark.parametrize("bound,requested", DIFFERENT_TARGETS[:5])
@pytest.mark.parametrize("path,operation", ROUTES)
def test_route_rejects_unbound_identity_before_data_io(monkeypatch, bound, requested, path, operation):
    """连接串不是选源通道：请求里自带 db_ref 的在参数校验时就被拒绝（旧接口是 400 bad_request）。"""
    workspace(monkeypatch, bound)
    monkeypatch.setattr(svc, operation, lambda *a, **k: pytest.fail("unbound datasource I/O"))
    status, payload = call("GET", f"{path}?db_ref={requested}")
    assert status == 422 and payload["error"]["code"] == "VALIDATION_FAILED"
    assert payload["error"]["details"]["fields"][0]["name"] == "db_ref"


@pytest.mark.parametrize("path,operation", ROUTES)
def test_route_passes_validated_saved_ref_to_data_io(monkeypatch, path, operation):
    # 调用方只给数据源编号，不再传连接串的等价写法；交给数据访问的是登记时保存的那个连接串
    bound = "redis://HOST.invalid:6379/0"
    workspace(monkeypatch, bound)
    called = []

    def service(ref, *args):
        called.append(ref)
        return [] if operation == "list_tables" else {}
    monkeypatch.setattr(svc, operation, service)
    status, _payload = call("GET", path)
    assert status == 200
    assert called == [bound]
