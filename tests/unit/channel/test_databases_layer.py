# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""databases 模块分层单测。

测试覆盖：
- service 层：list_databases / list_tables / get_table_detail / preview_table（走 BusinessDataDao）
              search_tables / schema_gap_analysis（走 db_connector）
- controller 层：各路由。请求带 source_id，controller 先把数据源解析成连接串，再交给 service
"""

from __future__ import annotations

import pytest

from dataswarm.knowledge.engine.databases import controller as ctrl
from dataswarm.knowledge.engine.databases import service as svc
from tests.unit.channel._dataagent_test_helpers import make_handler


# --------------------------------------------------------------------------
# Fake DAO + Fake db_connector
# --------------------------------------------------------------------------
class _FakeDao:
    def __init__(self):
        self.databases = []
        self.tables_result = []
        self.table_detail = {}
        self.preview_result = {}

    def list_databases(self):
        return self.databases

    def list_tables(self, db_ref):
        return self.tables_result

    def get_table_detail(self, db_ref, table_name):
        return self.table_detail

    def preview_table(self, db_ref, table_name, limit=10, offset=0):
        return self.preview_result


class _FakeConnector:
    def __init__(self):
        self.tables_payload = {"tables": ["ods_x", "dwd_y"]}
        self.query_payload = [{"table_name": "ods_x"}]

    def tables(self, db_ref):
        return self.tables_payload

    def query(self, db_ref, sql, params=None, limit=None):
        self.last_sql = sql
        self.last_params = params
        # 返回 db_connector.query 的真实 shape（dict 含 rows），service 会取 .get("rows")
        return {
            "row_count": 1,
            "truncated": False,
            "columns": ["table_name"],
            "rows": self.query_payload,
            "elapsed_ms": 0,
            "db": {},
        }


# --------------------------------------------------------------------------
# service 层 — BusinessDataDao 路径
# --------------------------------------------------------------------------
@pytest.fixture
def patch_dao(monkeypatch):
    """替换 get_dao 工厂。service 现按 db_ref 选 DAO（get_dao(db_ref=...)），
    替身 lambda 必须接住该形参，否则 TypeError 被 service 吞成空结果。"""
    dao = _FakeDao()
    monkeypatch.setattr(svc, "get_dao", lambda dao_type=None, db_ref=None: dao)
    return dao


def test_list_databases(patch_dao):
    patch_dao.databases = [{"name": "olist"}, {"name": "other"}]
    assert svc.list_databases("doris://h/d") == [{"name": "olist"}, {"name": "other"}]


def test_list_databases_requires_a_source(patch_dao):
    # 读取业务库必须指定数据源；没有连接串时直接拒绝，不去连接默认的库
    with pytest.raises(ValueError, match="source_id is required"):
        svc.list_databases()


def test_list_tables(patch_dao):
    patch_dao.tables_result = [{"table_name": "t1"}]
    assert svc.list_tables("doris://h/d") == [{"table_name": "t1"}]


def test_get_table_detail(patch_dao):
    patch_dao.table_detail = {"ddl": "CREATE TABLE t"}
    assert svc.get_table_detail("doris://h/d", "t1") == {"ddl": "CREATE TABLE t"}


def test_preview_table_default_limit(patch_dao):
    patch_dao.preview_result = {"columns": [], "rows": []}
    svc.preview_table("doris://h/d", "t1")
    # 默认 limit=10 由 service 签名决定，无 DAO 调用记录就只断言不抛


def test_infer_layer():
    # 分层推断已收口到 common.dw_layer（databases/service 不再持有本地副本，
    # business_data 各实现同源 import——见 dw_layer.py 模块头说明）
    from dataswarm.knowledge.engine.access.dw_layer import infer_layer

    assert infer_layer("dwd_orders") == "DWD"
    assert infer_layer("dws_orders_daily") == "DWS"
    assert infer_layer("ads_kpi") == "ADS"
    assert infer_layer("ods_raw") == "ODS"
    assert infer_layer("unknown") == "OTHER"


# --------------------------------------------------------------------------
# service 层 — db_ref URI → DAO 纯库名归一化
# --------------------------------------------------------------------------
def test_dao_db_name_strips_uri():
    """db_ref URI 解析出库名，纯库名原样返回（skill/dwcli 旧路径传 db_ref 场景）。

    极简形态 doris://dbname 依赖 config 段或 DORIS_HOST 环境变量兜底，测试
    环境两者皆无——用完整形态覆盖剥库名路径（行为等价且不依赖环境）。
    """
    assert svc._dao_db_name("doris://host:9030/data_swarm") == "data_swarm"
    assert svc._dao_db_name("doris://host:9030/db") == "db"
    assert svc._dao_db_name("olist_1") == "olist_1"
    # sqlite 只有 path 字段，返回原值保持 DAO 现有行为
    assert svc._dao_db_name("sqlite:///D:/x/olist.db") == "sqlite:///D:/x/olist.db"


def test_list_tables_uri_normalized_to_db_name(monkeypatch):
    """Doris DAO 必须收到纯库名而非 URI——URI 当库名会在 INFORMATION_SCHEMA
    匹配不到任何表（连接错误还被吞成空清单），巡检误判系统表缺失。"""
    seen = {}

    class _SpyDao:
        def list_tables(self, db_name):
            seen["db_name"] = db_name
            return [{"name": "dw_tasks"}]

    monkeypatch.setattr(svc, "get_dao", lambda dao_type=None, db_ref=None: _SpyDao())
    assert svc.list_tables("doris://host:9030/data_swarm") == [{"name": "dw_tasks"}]
    assert seen["db_name"] == "data_swarm"


# --------------------------------------------------------------------------
# service 层 — db_connector 路径（search / schema-gap）
# --------------------------------------------------------------------------
@pytest.fixture
def patch_connector(monkeypatch):
    conn = _FakeConnector()
    monkeypatch.setattr(svc, "db_connector", conn)
    return conn


def test_search_tables_doris(patch_connector):
    patch_connector.query_payload = [{"table_name": "ods_x"}]
    out = svc.search_tables("doris://h/d", "%ods%", top_k=5)
    assert out["ok"] is True
    assert out["results"] == [{"table_name": "ods_x"}]
    assert "INFORMATION_SCHEMA" in patch_connector.last_sql


def test_search_tables_sqlite(patch_connector):
    patch_connector.query_payload = [{"table_name": "ods_x"}]
    out = svc.search_tables("sqlite:///test.db", "%ods%")
    assert out["ok"] is True
    assert "sqlite_master" in patch_connector.last_sql


def test_search_tables_error(patch_connector, monkeypatch):
    def boom(db_ref, sql, params=None, limit=None):
        raise RuntimeError("conn failed")

    monkeypatch.setattr(patch_connector, "query", boom)
    out = svc.search_tables("doris://h/d", "%x%")
    assert out["ok"] is False
    assert out["error"] == "conn failed"


def test_schema_gap_analysis(patch_connector):
    patch_connector.tables_payload = {"tables": ["ods_a", "dwd_b", "dws_c"]}
    out = svc.schema_gap_analysis("doris://h/d", "olist", "ODS,DWD,DWS,ADS")
    assert out["ok"] is True
    assert out["total_tables"] == 3
    assert out["gap"]["ODS"] == {"count": 1, "tables": ["ods_a"], "missing": False}
    assert out["gap"]["DWS"] == {"count": 1, "tables": ["dws_c"], "missing": False}
    assert out["gap"]["ADS"] == {"count": 0, "tables": [], "missing": True}


def test_schema_gap_analysis_error(patch_connector, monkeypatch):
    def boom(db_ref):
        raise RuntimeError("conn failed")

    monkeypatch.setattr(patch_connector, "tables", boom)
    out = svc.schema_gap_analysis("doris://h/d", "olist", "ODS,DWD,DWS,ADS")
    assert out["ok"] is False
    assert out["error"] == "conn failed"


# --------------------------------------------------------------------------
# controller 层
# --------------------------------------------------------------------------
class _ResolvedSource:
    """数据源解析的结果：数据源 orders 对应连接串 doris://h/d。"""

    def __init__(self, db_ref: str = "doris://h/d", source_id: str = "orders", workspace_id: str = "ws1"):
        self.row = {"db_ref": db_ref, "source_id": source_id}
        self.workspace_id = workspace_id


@pytest.fixture
def patch_source(monkeypatch):
    """把数据源解析换成固定的结果：orders 是已登记的数据源，其他都算作未登记。"""
    from dataswarm.knowledge.engine.access.connectors.errors import QueryValidationError, SourceNotFoundError

    def resolve(source_id="", db_ref="", workspace_id=None):
        if not source_id:
            raise QueryValidationError("source_id is required for business access")
        if source_id != "orders":
            raise SourceNotFoundError("source not found")
        return _ResolvedSource()

    monkeypatch.setattr(ctrl, "resolve_source", resolve)


class _SvcSpy:
    def __init__(self):
        self.calls = []
        self.databases_result = [{"name": "olist"}]
        self.tables_result = [{"table_name": "t1"}]
        self.detail_result = {"ddl": "x"}
        self.preview_result = {"rows": []}
        self.search_result = {"ok": True, "results": [{"table_name": "x"}]}
        self.gap_result = {"ok": True, "gap": {}}

    def list_databases(self, db_ref=None):
        self.calls.append(("list_databases", db_ref))
        return self.databases_result

    def list_tables(self, db_ref):
        self.calls.append(("list_tables", db_ref))
        return self.tables_result

    def get_table_detail(self, db_ref, table_name):
        self.calls.append(("get_table_detail", db_ref, table_name))
        return self.detail_result

    def preview_table(self, db_ref, table_name, limit=10, offset=0):
        self.calls.append(("preview_table", db_ref, table_name, limit, offset))
        return self.preview_result

    def search_tables(self, db_ref, q, top_k=10):
        self.calls.append(("search_tables", db_ref, q, top_k))
        return self.search_result

    def schema_gap_analysis(self, db_ref, business="", layers="ODS,DWD,DWS,ADS"):
        self.calls.append(("schema_gap", db_ref, business, layers))
        return self.gap_result


@pytest.fixture
def patch_svc(monkeypatch):
    spy = _SvcSpy()
    monkeypatch.setattr(ctrl, "svc", spy)
    return spy


def test_ctrl_get_databases_of_a_source(patch_svc, patch_source):
    h, resp = make_handler("/api/dataagent/databases?source_id=orders")
    ctrl.handle_get(h, h.parsed)
    assert patch_svc.calls == [("list_databases", "doris://h/d")]
    assert resp.status == 200
    assert resp.payload == {"databases": [{"name": "olist"}], "workspace_id": "ws1", "source_id": "orders"}


def test_ctrl_get_databases_lists_registered_sources_without_source_id(patch_svc, monkeypatch):
    """不带 source_id 时列出当前工作空间里登记的数据源，提示调用方选一个再查它的库。"""
    from dataswarm.knowledge.engine.common import workspace_context
    from dataswarm.knowledge.engine.datasource import store as ds_store

    context = workspace_context.WorkspaceContext("ws1", "ws1", "", "")
    monkeypatch.setattr(workspace_context, "current_workspace", lambda: context)
    monkeypatch.setattr(ds_store, "list_sources_readonly", lambda workspace_id=None: [
        {"source_id": "orders", "source_type": "sqlite", "workspace_id": "ws1"},
        {"source_id": "other-ws", "source_type": "mysql", "workspace_id": "ws2"},
    ])
    h, resp = make_handler("/api/dataagent/databases")
    ctrl.handle_get(h, h.parsed)
    assert resp.status == 200
    assert resp.payload["databases"] == []
    assert resp.payload["sources"] == [{"source_id": "orders", "type": "sqlite"}]
    assert resp.payload["workspace_id"] == "ws1"
    assert "source_id=" in resp.payload["hint"]
    assert patch_svc.calls == []


def test_ctrl_get_databases_list_error(patch_svc, patch_source, monkeypatch):
    def boom(db_ref=None):
        raise RuntimeError("doris down")

    monkeypatch.setattr(patch_svc, "list_databases", boom)
    h, resp = make_handler("/api/dataagent/databases?source_id=orders")
    ctrl.handle_get(h, h.parsed)
    assert resp.status == 500
    assert resp.payload["error"] == "doris_unavailable"


def test_ctrl_get_databases_unknown_source(patch_svc, patch_source):
    h, resp = make_handler("/api/dataagent/databases?source_id=nosuch")
    ctrl.handle_get(h, h.parsed)
    assert resp.status == 400
    assert resp.payload["error"] == "source_not_found"
    assert patch_svc.calls == []


def test_ctrl_get_tables(patch_svc, patch_source):
    h, resp = make_handler("/api/dataagent/databases/olist/tables?source_id=orders")
    ctrl.handle_get(h, h.parsed)
    assert patch_svc.calls == [("list_tables", "doris://h/d")]
    assert resp.payload == {"tables": [{"table_name": "t1"}]}


def test_ctrl_get_table_detail(patch_svc, patch_source):
    h, resp = make_handler("/api/dataagent/databases/olist/tables/t1?source_id=orders")
    ctrl.handle_get(h, h.parsed)
    assert patch_svc.calls == [("get_table_detail", "doris://h/d", "t1")]


def test_ctrl_get_preview(patch_svc, patch_source):
    h, resp = make_handler("/api/dataagent/databases/olist/tables/t1/preview?source_id=orders&limit=20")
    ctrl.handle_get(h, h.parsed)
    assert patch_svc.calls == [("preview_table", "doris://h/d", "t1", 20, 0)]


def test_ctrl_get_preview_default_limit(patch_svc, patch_source):
    h, resp = make_handler("/api/dataagent/databases/olist/tables/t1/preview?source_id=orders")
    ctrl.handle_get(h, h.parsed)
    assert patch_svc.calls[0][3] == 10


def test_ctrl_get_search(patch_svc, patch_source):
    h, resp = make_handler("/api/dataagent/databases/search?source_id=orders&q=ods&top_k=5")
    ctrl.handle_get(h, h.parsed)
    assert patch_svc.calls == [("search_tables", "doris://h/d", "ods", 5)]
    assert resp.status == 200


def test_ctrl_get_schema_gap(patch_svc, patch_source):
    h, resp = make_handler(
        "/api/dataagent/databases/schema-gap?source_id=orders&business=olist&layers=ODS,DWD")
    ctrl.handle_get(h, h.parsed)
    assert patch_svc.calls == [("schema_gap", "doris://h/d", "olist", "ODS,DWD")]
    assert resp.status == 200


def test_ctrl_get_search_default_top_k(patch_svc, patch_source):
    h, resp = make_handler("/api/dataagent/databases/search?source_id=orders&q=foo")
    ctrl.handle_get(h, h.parsed)
    assert patch_svc.calls[0][3] == 10


def test_ctrl_routes_require_a_source(patch_svc):
    """不带 source_id 的请求一律 400，并且不会去连数据库。"""
    for path in ("/api/dataagent/databases/olist/tables",
                 "/api/dataagent/databases/olist/tables/t1",
                 "/api/dataagent/databases/olist/tables/t1/preview",
                 "/api/dataagent/databases/search?q=foo",
                 "/api/dataagent/databases/schema-gap"):
        h, resp = make_handler(path)
        ctrl.handle_get(h, h.parsed)
        assert resp.status == 400, path
        assert resp.payload["error"] == "bad_request", path
    assert patch_svc.calls == []


def test_ctrl_get_missing_table_returns_404(patch_svc, patch_source, monkeypatch):
    from dataswarm.knowledge.engine.access.business_data.base import TableNotFoundError

    def missing(db_ref):
        raise TableNotFoundError("table t9 not found")

    monkeypatch.setattr(patch_svc, "list_tables", missing)
    h, resp = make_handler("/api/dataagent/databases/olist/tables?source_id=orders")
    ctrl.handle_get(h, h.parsed)
    assert resp.status == 404
    assert resp.payload["error"] == "not_found"


def test_ctrl_get_unknown_route_returns_404(patch_svc, patch_source):
    h, resp = make_handler("/api/dataagent/databases/unknown?source_id=orders")
    ctrl.handle_get(h, h.parsed)
    assert resp.status == 404


# --------------------------------------------------------------------------
# controller 路径段 URL 解码（文件源的表名可以含中文）
# --------------------------------------------------------------------------
def test_ctrl_split_unquotes_percent_encoded_segments():
    parts = ctrl._split("/api/dataagent/databases/%E8%AE%A2%E5%8D%95%E8%A1%A8.xlsx/tables")
    assert parts == ["", "订单表.xlsx", "tables"]


def test_ctrl_get_table_detail_decodes_encoded_table_name(patch_svc, patch_source):
    """前端 encodeURIComponent(中文表名) 的完整路由：解码后把表名传给 service。"""
    from urllib.parse import quote

    table = quote("订单表", safe="")
    h, resp = make_handler(f"/api/dataagent/databases/olist/tables/{table}?source_id=orders")
    ctrl.handle_get(h, h.parsed)
    assert resp.status == 200
    assert patch_svc.calls == [("get_table_detail", "doris://h/d", "订单表")]
