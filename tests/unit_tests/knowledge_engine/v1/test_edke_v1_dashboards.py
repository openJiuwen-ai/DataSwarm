# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""/v1 的看板接口：维度、看板、卡片和从报告导入，走测试进程自己的临时元库。

卡片里的 SQL 在数据源上真实执行：夹具登记一个 sqlite 数据源 ``orders``，库里有一张 ``sales``。时间范围
占位符怎么替换的业务口径由就地迁移的老用例覆盖（``tests/unit/channel/test_dashboard_time_filter.py``）。
这里只锁定 ``/v1`` 自己的契约：envelope、游标分页、幂等、请求体声明、稳定错误码和状态码，
以及技能脚本 ``dashboard`` 和 dwcli 读取的字段。
"""

from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path

import dwcli.main as dwcli
import pytest

from dataswarm.knowledge.engine.access.connectors.errors import SourceNotFoundError
from dataswarm.knowledge.engine.common import workspace_context
from dataswarm.knowledge.engine.dashboard import db as dash_db
from dataswarm.knowledge.engine.datasource import access
from dataswarm.knowledge.service.v1 import registry, retired, router
from dataswarm.knowledge.service.v1.domains import dashboards
from dataswarm.knowledge.service.v1.request import Principal
from tests.unit.channel.conftest import SOURCE_ID, authorize_source
from tests.unit_tests.dataagent.fixtures.knowledge_fixture import WORKSPACE, prepare_metadata_db
from tests.unit_tests.knowledge_engine.v1.edke_helpers import call, call_on, data_of

TEMPLATE = "/v1/workspaces/{workspace_id}"
ROOT = TEMPLATE.replace("{workspace_id}", WORKSPACE)
LEGACY_PREFIX = "/api/dataagent/dashboard"
#: 基线上旧接口的完整清单，每个旧地址写成 ``"METHOD /路径"``
INVENTORY = Path(__file__).with_name("legacy_routes.txt")
CODE = re.compile(r"^[A-Z][A-Z0-9_]*$")
#: 只能看看板的调用方；能改看板但看不到的调用方
READER = Principal("reader", capabilities=frozenset({dashboards.CAP_READ}))
WRITER = Principal("writer", capabilities=frozenset({dashboards.CAP_WRITE}))
#: 按天汇总销售额的卡片 SQL，时间范围由占位符带进去
DAILY_SALES = (
    "SELECT dt, SUM(amount) AS amount FROM sales "
    "WHERE dt BETWEEN {{time_start}} AND {{time_end}} GROUP BY dt ORDER BY dt"
)
DASHBOARDS = f"{ROOT}/dashboards"
DIMENSIONS = f"{ROOT}/dimensions"
AUGUST = {"time_range": {"start": "2026-08-01", "end": "2026-08-31"}}
SEPTEMBER = {"time_range": {"start": "2026-09-01", "end": "2026-09-30"}}
CHART = {"type": "bar", "x": "dt", "y": "amount"}


@pytest.fixture()
def dashboard_env(monkeypatch, tmp_path):
    """临时元库 + 工作空间桩 + 数据源 ``orders``：一个 sqlite 文件，表 ``sales`` 有 8、9 两个月的几行。"""
    prepare_metadata_db(monkeypatch, tmp_path)
    context = workspace_context.current_workspace()
    monkeypatch.setattr(workspace_context, "resolve", lambda workspace_id=None: context)
    monkeypatch.setattr(workspace_context, "set_current", lambda workspace_id=None: None)
    monkeypatch.setattr(workspace_context, "reset", lambda token: None)
    business = tmp_path / "orders.sqlite"
    with sqlite3.connect(business) as conn:
        conn.execute("CREATE TABLE sales (dt TEXT, region TEXT, amount REAL)")
        conn.executemany("INSERT INTO sales VALUES (?, ?, ?)", [
            ("2026-08-01", "华东", 500.0), ("2026-08-15", "华东", 300.0), ("2026-09-01", "华北", 200.0),
        ])
    authorize_source(monkeypatch, f"sqlite://{business}")
    # 共享夹具把「不是 orders」一律当成没给 source_id；数据源登记处的口径是没登记的报找不到
    resolve = access.resolve_source

    def resolve_registered(requested_id: str = "", requested_ref: str = "", workspace_id=None):
        if requested_id and requested_id != SOURCE_ID:
            raise SourceNotFoundError(f"source {requested_id!r} is not registered in this workspace")
        return resolve(requested_id, requested_ref, workspace_id)

    monkeypatch.setattr(access, "resolve_source", resolve_registered)
    return tmp_path


def _took_over_legacy(operation) -> bool:
    return any(route.partition(" ")[2].startswith(LEGACY_PREFIX) for route in operation.legacy)


def _operations() -> list:
    """看板域登记的全部接口：基线清单里看板那一段的旧地址由它们接手。"""
    registry.load()
    return [item for item in registry.ROUTER.operations() if _took_over_legacy(item)]


def _legacy_inventory() -> set[str]:
    lines = INVENTORY.read_text(encoding="utf-8").splitlines()
    return {line.strip() for line in lines if line.strip() and not line.startswith("#")}


def _post(path: str, body: dict | None, key: str) -> tuple[int, dict]:
    """带幂等键调一次有副作用的接口。"""
    return call("POST", path, body, {"Idempotency-Key": key})


def _create_dashboard(name: str, key: str, **fields) -> dict:
    """经 /v1 新建一个空看板（可以带归属人等字段），返回它的 data。"""
    status, payload = _post(DASHBOARDS, {"name": name, **fields}, key)
    assert status == 201, payload
    return data_of(payload)


def _create_card(dashboard_id: str, body: dict, key: str) -> dict:
    """经 /v1 在看板上加一张卡片，返回它的 data。"""
    status, payload = _post(f"{ROOT}/dashboards/{dashboard_id}/cards", body, key)
    assert status == 201, payload
    return data_of(payload)


def _cards_of(dashboard_id: str) -> list[dict]:
    status, payload = call("GET", f"{ROOT}/dashboards/{dashboard_id}/cards")
    assert status == 200, payload
    return data_of(payload)["cards"]


def _get(path: str) -> dict:
    """调一次读取接口，返回它的 data。"""
    status, payload = call("GET", path)
    assert status == 200, payload
    return data_of(payload)


def _row(resource: dict) -> dict:
    """去掉单个资源响应里由路由补上的 ``workspace_id``：列表、详情里嵌着的同一行不带它。"""
    return {key: value for key, value in resource.items() if key not in ("workspace_id", "cards")}


def _issues(payload: dict) -> list[tuple[str, str]]:
    """校验失败的字段位置和原因（说明文字不在断言里）。"""
    return [(field["name"], field["reason"]) for field in payload["error"]["details"]["fields"]]


def _dates(option: dict) -> list:
    """柱状图、折线图配置里横轴的日期。"""
    return option["xAxis"]["data"]


# ---------------------------------------------------------------------------
# 登记表
# ---------------------------------------------------------------------------


def test_every_dashboard_operation_is_registered_with_its_legacy_route():
    operations = _operations()
    assert {f"{item.method} {item.path.removeprefix(TEMPLATE)}" for item in operations} == {
        "GET /dashboards", "POST /dashboards", "POST /dashboards:import-from-report",
        "GET /dashboards/{dashboard_id}", "PATCH /dashboards/{dashboard_id}", "DELETE /dashboards/{dashboard_id}",
        "POST /dashboards/{dashboard_id}:render",
        "GET /dashboards/{dashboard_id}/cards", "POST /dashboards/{dashboard_id}/cards",
        "PATCH /dashboards/{dashboard_id}/cards/{card_id}", "DELETE /dashboards/{dashboard_id}/cards/{card_id}",
        "POST /dashboards/{dashboard_id}/cards:reorder", "POST /dashboards/{dashboard_id}/cards/{card_id}:render",
        "GET /dimensions", "POST /dimensions",
        "GET /dimensions/{dimension_id}", "PATCH /dimensions/{dimension_id}", "DELETE /dimensions/{dimension_id}",
        "GET /dimensions/{dimension_id}/values",
    }
    # 基线清单里看板的旧接口每一条都被接手，写法与清单逐字一致；没有退役的
    taken = {route for item in operations for route in item.legacy}
    inventory = {route for route in _legacy_inventory() if route.partition(" ")[2].startswith(LEGACY_PREFIX)}
    assert taken == inventory and len(inventory) == 19
    assert not taken & set(retired.RETIRED_LEGACY_ROUTES)
    # 看板和维度是游标分页的列表；卡片列表保持旧实现的一次性返回
    assert {item.path.removeprefix(TEMPLATE) for item in operations if item.listed} == {"/dashboards", "/dimensions"}
    assert all(item.page_size == (200, 1000) for item in operations if item.listed)
    # 新建和导入是 201；渲染只是重算卡片上的缓存，不需要幂等键
    assert {item.operation_id for item in operations if item.success_status == 201} == {
        "createDimension", "createDashboard", "createDashboardCard", "importDashboardFromReport",
    }
    assert {item.path.removeprefix(TEMPLATE) for item in operations if item.side_effects} == {
        "/dashboards", "/dashboards:import-from-report", "/dimensions",
        "/dashboards/{dashboard_id}/cards", "/dashboards/{dashboard_id}/cards:reorder",
    }
    assert all(CODE.match(code) for item in operations for code in item.errors), sorted(
        code for item in operations for code in item.errors
    )
    # 按 source_id 解析数据源的接口，把数据源的稳定码和导入的两个码都写进了错误声明
    resolving = [item for item in operations if "SOURCE_NOT_FOUND" in item.errors]
    assert {item.operation_id for item in resolving} == {
        "createDimension", "updateDimension", "createDashboardCard", "updateDashboardCard",
        "importDashboardFromReport",
    }
    assert all("QUERY_VALIDATION_FAILED" in item.errors for item in resolving)
    failed_import = registry.ROUTER.match("POST", f"{ROOT}/dashboards:import-from-report")[0]
    assert {"DASHBOARD_IMPORT_FAILED", "DASHBOARD_SQL_INVALID"} <= set(failed_import.errors)
    for code in (dashboards.DASHBOARD_IMPORT_FAILED, dashboards.DASHBOARD_SQL_INVALID):
        assert (code.status, code.retryable) == (422, False)


def test_dwcli_dashboard_commands_match_the_registration():
    """命令行写死的地址和登记逐字一致；自动翻页并读 items 的两条命令必须是真正的列表接口。"""
    registered = {(item.method, item.path): item for item in _operations()}
    routes = dwcli.ROUTES["dashboard"]
    for action, route in routes.items():
        operation = registered[(route["method"], route["path"])]
        assert operation.listed is bool(route.get("listed")), action
    assert {action for action, route in routes.items() if route.get("listed")} == {"dimensions", "dashboards"}


# ---------------------------------------------------------------------------
# 维度
# ---------------------------------------------------------------------------


def test_dimensions_are_created_listed_read_updated_and_deleted(dashboard_env):
    body = {
        "name": "大区", "label": "销售大区", "description": "取值由人工维护", "dim_type": "region",
        "value_list": ["华东", "华北"],
    }

    status, payload = call("POST", DIMENSIONS, body)
    assert status == 400 and payload["error"]["code"] == "IDEMPOTENCY_KEY_REQUIRED"

    status, payload = _post(DIMENSIONS, body, "dimension-1")
    assert status == 201
    created = data_of(payload)
    # 单个资源不加包装：data 就是维度行
    assert set(created) == {
        "workspace_id", "dimension_id", "name", "label", "description", "dim_type", "value_source", "value_sql",
        "value_list", "datasource_ref", "source_id", "created_at", "updated_at",
    }
    assert created["workspace_id"] == WORKSPACE and created["dimension_id"].startswith("dim_")
    assert created["value_source"] == "manual" and created["source_id"] is None and created["datasource_ref"] is None
    # 以 JSON 文本存储的列按存储列原样返回
    assert created["value_list"] == '["华东", "华北"]'

    status, payload = _post(DIMENSIONS, body, "dimension-1")
    assert status == 201 and data_of(payload) == created
    status, payload = _post(DIMENSIONS, {**body, "name": "另一个"}, "dimension-1")
    assert status == 409 and payload["error"]["code"] == "IDEMPOTENCY_CONFLICT"

    path = f"{DIMENSIONS}/{created['dimension_id']}"
    status, payload = call("GET", path)
    assert status == 200 and data_of(payload) == created
    status, payload = call("GET", f"{path}/values")
    assert status == 200 and data_of(payload) == {"workspace_id": WORKSPACE, "values": ["华东", "华北"]}

    # 只改请求体里带的字段；value_list 传空数组表示清空
    status, payload = call("PATCH", path, {"name": "区域", "value_list": []})
    assert status == 200
    patched = data_of(payload)
    assert patched["name"] == "区域" and patched["value_list"] is None
    assert patched["label"] == "销售大区" and patched["dim_type"] == "region"
    assert patched["description"] == "取值由人工维护"
    status, payload = call("GET", f"{path}/values")
    assert status == 200 and data_of(payload)["values"] == []

    ids = {created["dimension_id"]}
    for index in (2, 3):
        status, payload = _post(DIMENSIONS, {"name": f"维度{index}"}, f"dimension-{index}")
        ids.add(data_of(payload)["dimension_id"])
    status, payload = call("GET", f"{DIMENSIONS}?page_size=2")
    page = data_of(payload)
    assert status == 200 and set(page) == {"workspace_id", "items", "next_page_token", "total"}
    assert page["total"] == 3 and len(page["items"]) == 2 and page["next_page_token"]
    status, payload = call("GET", f"{DIMENSIONS}?page_size=2&page_token={page['next_page_token']}")
    last = data_of(payload)
    assert len(last["items"]) == 1 and last["next_page_token"] == "" and last["total"] == 3
    assert {row["dimension_id"] for row in page["items"] + last["items"]} == ids
    # 旧的页码参数和查询串里的工作空间不再接受
    status, payload = call("GET", f"{DIMENSIONS}?page=1&workspace_id=other")
    assert status == 422 and payload["error"]["code"] == "VALIDATION_FAILED"
    assert _issues(payload) == [("page", "unknown_parameter"), ("workspace_id", "unknown_parameter")]

    status, payload = call("DELETE", path)
    assert status == 200
    assert data_of(payload) == {"workspace_id": WORKSPACE, "dimension_id": created["dimension_id"]}
    status, payload = call("PATCH", path, {"name": "x"})
    assert status == 404 and payload["error"]["code"] == "NOT_FOUND"
    status, payload = call("DELETE", path)
    assert status == 404 and payload["error"]["code"] == "NOT_FOUND"
    status, payload = call("GET", path)
    assert status == 404 and payload["error"]["code"] == "NOT_FOUND"
    # 取值不报 404：维度不存在时就是空列表（旧实现如此）
    status, payload = call("GET", f"{path}/values")
    assert status == 200 and data_of(payload) == {"workspace_id": WORKSPACE, "values": []}


def test_sql_dimension_runs_its_sql_on_the_bound_source(dashboard_env):
    body = {
        "name": "大区", "value_source": "sql", "value_sql": "SELECT DISTINCT region AS v FROM sales ORDER BY 1",
        "source_id": SOURCE_ID,
    }

    status, payload = _post(DIMENSIONS, body, "sql-dimension-1")
    assert status == 201
    created = data_of(payload)
    assert created["dim_type"] == "category" and created["value_list"] is None and created["source_id"] == SOURCE_ID
    status, payload = call("GET", f"{DIMENSIONS}/{created['dimension_id']}/values")
    assert status == 200 and data_of(payload)["values"] == ["华东", "华北"]

    # SQL 维度必须带这个工作空间里登记的数据源：没带是 422，没登记是 404
    status, payload = _post(DIMENSIONS, {**body, "source_id": None}, "sql-dimension-2")
    assert status == 422 and payload["error"]["code"] == "QUERY_VALIDATION_FAILED"
    status, payload = _post(DIMENSIONS, {**body, "source_id": "ghost"}, "sql-dimension-3")
    assert status == 404 and payload["error"]["code"] == "SOURCE_NOT_FOUND"
    path = f"{DIMENSIONS}/{created['dimension_id']}"
    status, payload = call("PATCH", path, {"source_id": "ghost"})
    assert status == 404 and payload["error"]["code"] == "SOURCE_NOT_FOUND"
    status, payload = call("GET", path)
    assert data_of(payload) == created

    # SQL 跑不通不报错：取值是空列表
    status, payload = _post(DIMENSIONS, {**body, "value_sql": "SELECT * FROM no_such_table"}, "sql-dimension-4")
    assert status == 201
    status, payload = call("GET", f"{DIMENSIONS}/{data_of(payload)['dimension_id']}/values")
    assert status == 200 and data_of(payload)["values"] == []


# ---------------------------------------------------------------------------
# 看板
# ---------------------------------------------------------------------------


def test_dashboards_are_created_listed_read_updated_and_deleted(dashboard_env):
    body = {
        "name": "销售看板", "description": "各大区的销售情况", "owner": "张三", "layout_json": {"cols": 3},
        "filter_defaults": {"time_range": {"start": "2026-08-01", "end": "2026-08-31"}},
    }

    status, payload = call("POST", DASHBOARDS, body)
    assert status == 400 and payload["error"]["code"] == "IDEMPOTENCY_KEY_REQUIRED"

    status, payload = _post(DASHBOARDS, body, "dashboard-1")
    assert status == 201
    created = data_of(payload)
    # 单个资源不加包装：data 是看板行，附带它的卡片（新看板没有卡片）
    assert set(created) == set(body) | {
        "workspace_id", "dashboard_id", "cards", "status", "source_type", "source_ref", "created_at", "updated_at",
    }
    assert created["workspace_id"] == WORKSPACE and created["dashboard_id"].startswith("dash_")
    assert created["status"] == "active" and created["owner"] == "张三" and created["cards"] == []
    assert created["source_type"] is None and created["source_ref"] is None
    # 以 JSON 文本存储的列按存储列原样返回
    assert created["layout_json"] == '{"cols": 3}'
    assert created["filter_defaults"] == '{"time_range": {"start": "2026-08-01", "end": "2026-08-31"}}'

    status, payload = _post(DASHBOARDS, body, "dashboard-1")
    assert status == 201 and data_of(payload) == created
    status, payload = _post(DASHBOARDS, {**body, "name": "另一个"}, "dashboard-1")
    assert status == 409 and payload["error"]["code"] == "IDEMPOTENCY_CONFLICT"

    path = f"{DASHBOARDS}/{created['dashboard_id']}"
    status, payload = call("GET", path)
    assert status == 200 and data_of(payload) == created
    # 列表每项是看板行加卡片数量，不带卡片本身
    status, payload = call("GET", DASHBOARDS)
    page = data_of(payload)
    assert status == 200 and set(page) == {"workspace_id", "items", "next_page_token", "total"}
    assert page["total"] == 1 and page["next_page_token"] == ""
    assert page["items"] == [{**_row(created), "cards_count": 0}]

    status, payload = call("PATCH", path, {"name": "销售看板（修订）", "layout_json": {"cols": 4}, "filter_defaults": None})
    assert status == 200
    patched = data_of(payload)
    assert patched["name"] == "销售看板（修订）" and patched["filter_defaults"] is None
    assert patched["layout_json"] == '{"cols": 4}'
    assert patched["owner"] == "张三" and patched["description"] == created["description"]
    assert patched["dashboard_id"] == created["dashboard_id"] and patched["cards"] == []

    status, payload = call("DELETE", path)
    assert status == 200 and data_of(payload) == {"workspace_id": WORKSPACE, "dashboard_id": created["dashboard_id"]}
    status, payload = call("GET", DASHBOARDS)
    assert data_of(payload) == {"workspace_id": WORKSPACE, "items": [], "next_page_token": "", "total": 0}
    status, payload = call("PATCH", path, {"name": "x"})
    assert status == 404 and payload["error"]["code"] == "NOT_FOUND"
    status, payload = call("DELETE", path)
    assert status == 404 and payload["error"]["code"] == "NOT_FOUND"
    status, payload = call("GET", path)
    assert status == 404 and payload["error"]["code"] == "NOT_FOUND"


def test_dashboard_listing_filters_and_pages_with_a_cursor(dashboard_env):
    owned = [_create_dashboard(f"看板{index}", f"dashboard-{index}", owner="张三") for index in (1, 2, 3)]
    archived = _create_dashboard("归档看板", "dashboard-4")
    status, payload = call("PATCH", f"{DASHBOARDS}/{archived['dashboard_id']}", {"status": "archived", "owner": "李四"})
    assert status == 200, payload

    def total(query: str = "") -> int:
        status, payload = call("GET", f"{DASHBOARDS}{query}")
        assert status == 200, payload
        return data_of(payload)["total"]

    # 不传筛选条件就是全部；状态和归属人各自过滤
    assert total() == 4 and total("?status=active") == 3 and total("?status=archived") == 1
    assert total("?owner=王五") == 0 and total("?owner=李四") == 1
    assert total("?status=active&owner=李四") == 0

    status, payload = call("GET", f"{DASHBOARDS}?owner=张三&page_size=2")
    page = data_of(payload)
    assert status == 200 and len(page["items"]) == 2 and page["total"] == 3 and page["next_page_token"]
    # 带着上一页的游标却换了筛选条件：前后两页口径对不上
    status, payload = call("GET", f"{DASHBOARDS}?owner=李四&page_size=2&page_token={page['next_page_token']}")
    assert status == 400 and payload["error"]["code"] == "INVALID_PAGE_TOKEN"
    status, payload = call("GET", f"{DASHBOARDS}?owner=张三&page_size=2&page_token={page['next_page_token']}")
    last = data_of(payload)
    assert status == 200 and len(last["items"]) == 1 and last["next_page_token"] == "" and last["total"] == 3
    assert {row["dashboard_id"] for row in page["items"] + last["items"]} == {row["dashboard_id"] for row in owned}

    status, payload = call("GET", f"{DASHBOARDS}?status=draft&page=1")
    assert status == 422 and _issues(payload) == [("status", "enum"), ("page", "unknown_parameter")]


# ---------------------------------------------------------------------------
# 卡片
# ---------------------------------------------------------------------------


def test_cards_belong_to_their_dashboard(dashboard_env):
    dashboard = _create_dashboard("销售看板", "dashboard-1")
    other = _create_dashboard("另一个看板", "dashboard-2")
    base = f"{DASHBOARDS}/{dashboard['dashboard_id']}"
    body = {
        "title": "日报", "card_type": "chart", "chart_spec": CHART, "sql_query": DAILY_SALES, "source_id": SOURCE_ID,
        "grid_pos": {"row": 0, "col": 0, "w": 6, "h": 4}, "order_index": 1,
    }

    status, payload = call("POST", f"{base}/cards", body)
    assert status == 400 and payload["error"]["code"] == "IDEMPOTENCY_KEY_REQUIRED"

    status, payload = _post(f"{base}/cards", body, "card-1")
    assert status == 201
    created = data_of(payload)
    # 单个资源不加包装：data 就是卡片行
    assert set(created) == {
        "workspace_id", "card_id", "dashboard_id", "metric_id", "title", "card_type", "chart_spec", "echarts_option",
        "sql_query", "datasource_ref", "source_id", "binding_generation", "sparkline_sql", "grid_pos",
        "display_format", "trend_direction", "order_index", "created_at", "updated_at",
    }
    assert created["card_id"].startswith("card_") and created["dashboard_id"] == dashboard["dashboard_id"]
    assert created["source_id"] == SOURCE_ID and created["datasource_ref"] is None
    assert created["binding_generation"] == 1 and created["echarts_option"] is None and created["metric_id"] is None
    # 以 JSON 文本存储的列按存储列原样返回
    assert created["chart_spec"] == '{"type": "bar", "x": "dt", "y": "amount"}'
    assert created["grid_pos"] == '{"row": 0, "col": 0, "w": 6, "h": 4}'

    status, payload = _post(f"{base}/cards", body, "card-1")
    assert status == 201 and data_of(payload) == created

    # 卡片列表不是游标分页：一次给全，按在看板里的顺序；看板详情里是同一份卡片
    first = _create_card(dashboard["dashboard_id"], {"title": "首屏", "order_index": 0}, "card-2")
    status, payload = call("GET", f"{base}/cards")
    assert status == 200 and data_of(payload) == {"workspace_id": WORKSPACE, "cards": [_row(first), _row(created)]}
    status, payload = call("GET", base)
    assert status == 200 and data_of(payload)["cards"] == [_row(first), _row(created)]

    reordered = [created["card_id"], first["card_id"]]
    status, payload = _post(f"{base}/cards:reorder", {"card_ids": reordered}, "reorder-1")
    assert status == 200
    assert data_of(payload) == {
        "workspace_id": WORKSPACE, "dashboard_id": dashboard["dashboard_id"], "card_ids": reordered,
    }
    assert [card["card_id"] for card in _cards_of(dashboard["dashboard_id"])] == reordered
    # 不属于这个看板的卡片编号被忽略，其余的照给出的顺序排
    status, payload = _post(
        f"{base}/cards:reorder", {"card_ids": [first["card_id"], "card_foreign", created["card_id"]]}, "reorder-2"
    )
    assert status == 200
    assert [card["card_id"] for card in _cards_of(dashboard["dashboard_id"])] == [first["card_id"], created["card_id"]]

    card_path = f"{base}/cards/{created['card_id']}"
    status, payload = call("PATCH", card_path, {"title": "日报（修订）", "chart_spec": None, "order_index": 5})
    assert status == 200
    patched = data_of(payload)
    assert patched["title"] == "日报（修订）" and patched["chart_spec"] is None and patched["order_index"] == 5
    assert patched["sql_query"] == DAILY_SALES and patched["source_id"] == SOURCE_ID
    assert patched["card_id"] == created["card_id"] and patched["dashboard_id"] == dashboard["dashboard_id"]

    # 卡片挂在别的看板下：改、删、渲染都是 404，不会动到别的看板
    foreign = f"{DASHBOARDS}/{other['dashboard_id']}/cards/{created['card_id']}"
    status, payload = call("DELETE", foreign)
    assert status == 404 and payload["error"]["code"] == "NOT_FOUND"
    status, payload = call("PATCH", foreign, {"title": "改不动"})
    assert status == 404 and payload["error"]["code"] == "NOT_FOUND"
    status, payload = call("POST", f"{foreign}:render", {})
    assert status == 404 and payload["error"]["code"] == "NOT_FOUND"
    assert _get(f"{DASHBOARDS}/{other['dashboard_id']}")["cards"] == []
    # 看板不存在时不能往下面加卡片或排序（旧实现会建出不属于任何看板的卡片）
    status, payload = _post(f"{DASHBOARDS}/dash_missing/cards", {"title": "孤儿"}, "card-orphan")
    assert status == 404 and payload["error"]["code"] == "NOT_FOUND"
    status, payload = _post(f"{DASHBOARDS}/dash_missing/cards:reorder", {"card_ids": []}, "reorder-missing")
    assert status == 404 and payload["error"]["code"] == "NOT_FOUND"
    assert dash_db.list_cards("dash_missing") == []

    status, payload = call("DELETE", card_path)
    assert status == 200
    assert data_of(payload) == {
        "workspace_id": WORKSPACE, "card_id": created["card_id"], "dashboard_id": dashboard["dashboard_id"],
    }
    status, payload = call("DELETE", card_path)
    assert status == 404 and payload["error"]["code"] == "NOT_FOUND"
    assert [card["card_id"] for card in _cards_of(dashboard["dashboard_id"])] == [first["card_id"]]
    # 删除看板连同它上面的卡片
    status, payload = call("DELETE", base)
    assert status == 200 and dash_db.get_card(first["card_id"]) is None


@pytest.mark.parametrize(("method", "path", "body", "issues"), [
    ("POST", "/dimensions", {"name": "渠道", "dimension_id": "dim_fixed"}, [("body.dimension_id", "unknown_field")]),
    ("POST", "/dimensions", {"name": "渠道", "value_source": "view"}, [("body.value_source", "enum")]),
    ("PATCH", "/dimensions/{key}", {"datasource_ref": "sqlite://x"}, [("body.datasource_ref", "unknown_field")]),
    ("POST", "/dashboards", {"name": "看板", "dashboard_id": "dash_fixed"}, [("body.dashboard_id", "unknown_field")]),
    ("POST", "/dashboards", {"name": "看板", "status": "archived"}, [("body.status", "unknown_field")]),
    ("PATCH", "/dashboards/{key}", {"status": "draft"}, [("body.status", "enum")]),
    ("POST", "/dashboards/{key}/cards", {"title": "卡片", "card_id": "card_fixed"}, [("body.card_id", "unknown_field")]),
    ("POST", "/dashboards/{key}/cards", {"title": "卡片", "card_type": "table"}, [("body.card_type", "enum")]),
    ("PATCH", "/dashboards/{key}/cards/{key}", {"datasource_ref": "sqlite://x"}, [("body.datasource_ref", "unknown_field")]),
    ("POST", "/dashboards/{key}/cards:reorder", {"order": ["a"]},
     [("body.card_ids", "missing"), ("body.order", "unknown_field")]),
    ("POST", "/dashboards:import-from-report", {"source_id": SOURCE_ID}, [("body.spec_path", "missing")]),
    ("POST", "/dashboards:import-from-report", {"spec_path": "/x.json", "workspace_id": "other"},
     [("body.workspace_id", "unknown_field")]),
])
def test_writes_take_only_the_fields_they_declare(dashboard_env, method, path, body, issues):
    """编号由服务端生成，取值有枚举，工作空间在路径里：多出来的字段在字段声明这一关就是 422，业务层不执行。

    资源不存在也不要紧：字段声明在业务层之前把关。
    """
    dashboard = _create_dashboard("看板", "seed-dashboard")

    target = f"{ROOT}{path.format(key=dashboard['dashboard_id'])}"
    status, payload = call(method, target, body, {"Idempotency-Key": "declared"})
    assert status == 422 and payload["error"]["code"] == "VALIDATION_FAILED" and _issues(payload) == issues
    assert _get(f"{ROOT}/dashboards")["total"] == 1
    assert _get(f"{ROOT}/dimensions")["total"] == 0
    assert _cards_of(dashboard["dashboard_id"]) == []


def test_cards_with_sql_need_a_registered_source(dashboard_env):
    dashboard = _create_dashboard("销售看板", "dashboard-1")
    cards = f"{ROOT}/dashboards/{dashboard['dashboard_id']}/cards"
    body = {"title": "日报", "sql_query": DAILY_SALES}

    status, payload = _post(cards, body, "card-1")
    assert status == 422 and payload["error"]["code"] == "QUERY_VALIDATION_FAILED"
    status, payload = _post(cards, {**body, "source_id": "ghost"}, "card-2")
    assert status == 404 and payload["error"]["code"] == "SOURCE_NOT_FOUND"
    assert payload["error"]["retryable"] is False
    assert _cards_of(dashboard["dashboard_id"]) == []

    # 修改时换了数据源同样要过这一关，卡片保持原样
    card = _create_card(dashboard["dashboard_id"], {**body, "source_id": SOURCE_ID}, "card-3")
    status, payload = call("PATCH", f"{cards}/{card['card_id']}", {"source_id": "ghost"})
    assert status == 404 and payload["error"]["code"] == "SOURCE_NOT_FOUND"
    assert _cards_of(dashboard["dashboard_id"]) == [_row(card)]


# ---------------------------------------------------------------------------
# 渲染
# ---------------------------------------------------------------------------


def test_render_runs_the_card_sql_inside_the_time_range(dashboard_env):
    dashboard_id = _create_dashboard("销售看板", "dashboard-1")["dashboard_id"]
    base = f"{ROOT}/dashboards/{dashboard_id}"
    kpi = _create_card(dashboard_id, {
        "title": "销售总额", "card_type": "kpi", "order_index": 0,
        "sql_query": "SELECT SUM(amount) FROM sales WHERE dt BETWEEN {{time_start}} AND {{time_end}}",
        "source_id": SOURCE_ID,
    }, "card-1")
    chart = _create_card(dashboard_id, {
        "title": "每日销售", "card_type": "chart", "chart_spec": CHART, "sql_query": DAILY_SALES,
        "source_id": SOURCE_ID, "grid_pos": {"row": 0, "col": 0, "w": 6, "h": 4}, "order_index": 1,
    }, "card-2")
    render = f"{base}:render"

    status, payload = call("POST", render, AUGUST)
    assert status == 200
    rendered = data_of(payload)
    # 渲染结果里的布局、筛选条件、图表配置是解析后的对象（读取接口里它们是 JSON 文本）
    assert set(rendered) == {
        "workspace_id", "dashboard_id", "name", "description", "layout_json", "filter_defaults", "cards",
    }
    assert rendered["workspace_id"] == WORKSPACE and rendered["name"] == "销售看板"
    assert rendered["layout_json"] == {} and rendered["filter_defaults"] is None
    assert [card["card_id"] for card in rendered["cards"]] == [kpi["card_id"], chart["card_id"]]
    kpi_card, chart_card = rendered["cards"]
    # KPI 卡片给当前值；图表卡片给图表配置
    assert kpi_card == {
        "card_id": kpi["card_id"], "title": "销售总额", "card_type": "kpi", "metric_id": None, "grid_pos": {},
        "echarts_option": None, "current_value": 800.0,
    }
    assert set(chart_card) == {"card_id", "title", "card_type", "metric_id", "grid_pos", "echarts_option"}
    assert chart_card["card_id"] == chart["card_id"] and chart_card["title"] == "每日销售"
    assert chart_card["grid_pos"] == {"row": 0, "col": 0, "w": 6, "h": 4}
    assert _dates(chart_card["echarts_option"]) == ["2026-08-01", "2026-08-15"]

    status, payload = call("POST", render, SEPTEMBER)
    cards = {card["card_id"]: card for card in data_of(payload)["cards"]}
    assert cards[kpi["card_id"]]["current_value"] == 200.0
    assert _dates(cards[chart["card_id"]]["echarts_option"]) == ["2026-09-01"]

    # 不带请求体：占位符换成极宽的范围，三个月份都查得到
    status, payload = call("POST", render)
    assert status == 200, payload
    assert _dates(data_of(payload)["cards"][1]["echarts_option"]) == ["2026-08-01", "2026-08-15", "2026-09-01"]
    # 旧的调用方会带上维度筛选；卡片 SQL 不使用它，原样接受
    status, payload = call("POST", render, {**AUGUST, "dimensions": {"大区": "华东"}})
    assert status == 200, payload
    assert _dates(data_of(payload)["cards"][1]["echarts_option"]) == ["2026-08-01", "2026-08-15"]

    # 时间范围必须成对给；格式不对由业务层拒绝，说明是业务层的原话
    status, payload = call("POST", render, {"time_range": {"start": "2026-08-01"}})
    assert status == 422 and _issues(payload) == [("body.time_range.end", "missing")]
    status, payload = call("POST", render, {"time_range": {"start": "2026/08/01", "end": "2026-08-31"}})
    assert status == 422 and payload["error"]["code"] == "VALIDATION_FAILED"
    assert payload["error"]["message"] == "invalid date format: must be YYYY-MM-DD"
    status, payload = call("POST", render, {"force_refresh": "yes"})
    assert status == 422 and _issues(payload) == [("body.force_refresh", "type")]

    # 渲染结果缓存回卡片上：读取接口里能看到 JSON 文本
    cached = {card["card_id"]: card for card in _cards_of(dashboard_id)}
    assert json.loads(cached[chart["card_id"]]["echarts_option"])["series"][0]["data"] == [500.0, 300.0]
    assert cached[kpi["card_id"]]["echarts_option"] is None

    # 单张卡片：force_refresh 忽略缓存重新执行
    status, payload = call("POST", f"{base}/cards/{chart['card_id']}:render", {"force_refresh": True})
    assert status == 200
    assert _dates(data_of(payload)["echarts_option"]) == ["2026-08-01", "2026-08-15", "2026-09-01"]
    assert data_of(payload)["card_id"] == chart["card_id"] and "workspace_id" in data_of(payload)

    status, payload = call("POST", f"{ROOT}/dashboards/dash_missing:render", {})
    assert status == 404 and payload["error"]["code"] == "NOT_FOUND"


def test_render_reports_a_failed_card_without_failing_the_dashboard(dashboard_env, monkeypatch):
    dashboard_id = _create_dashboard("销售看板", "dashboard-1")["dashboard_id"]
    base = f"{ROOT}/dashboards/{dashboard_id}"
    broken = _create_card(dashboard_id, {
        "title": "坏卡片", "card_type": "chart", "chart_spec": CHART, "sql_query": "SELECT nope FROM no_such_table",
        "source_id": SOURCE_ID, "order_index": 0,
    }, "card-1")
    good = _create_card(dashboard_id, {
        "title": "好卡片", "card_type": "chart", "chart_spec": CHART, "sql_query": DAILY_SALES,
        "source_id": SOURCE_ID, "order_index": 1,
    }, "card-2")
    kpi = _create_card(dashboard_id, {"title": "没有 SQL 的 KPI", "card_type": "kpi", "order_index": 2}, "card-3")

    # 一张卡片出错不影响其他卡片：原因写在它自己的 error 里
    status, payload = call("POST", f"{base}:render", AUGUST)
    assert status == 200
    cards = {card["card_id"]: card for card in data_of(payload)["cards"]}
    assert cards[broken["card_id"]]["echarts_option"] is None
    assert "no such table" in cards[broken["card_id"]]["error"]
    assert cards[kpi["card_id"]]["error"] == "KPI 卡片缺少 sql_query"
    assert cards[kpi["card_id"]]["echarts_option"] is None and "current_value" not in cards[kpi["card_id"]]
    assert "error" not in cards[good["card_id"]] and _dates(cards[good["card_id"]]["echarts_option"]) != []

    # 卡片绑定的数据源后来登记不上：同样是逐卡片报错，接口本身还是 200
    def gone(*args, **kwargs):
        raise SourceNotFoundError(f"source {SOURCE_ID!r} is not registered in this workspace")

    monkeypatch.setattr(access, "resolve_source", gone)
    status, payload = call("POST", f"{base}/cards/{good['card_id']}:render", {"force_refresh": True})
    assert status == 200
    assert data_of(payload)["echarts_option"] is None
    assert "is not registered" in data_of(payload)["error"]
    status, payload = call("POST", f"{base}:render", AUGUST)
    assert status == 200 and "is not registered" in data_of(payload)["cards"][1]["error"]


# ---------------------------------------------------------------------------
# 从报告导入
# ---------------------------------------------------------------------------


def test_import_from_report_creates_a_dashboard_with_cards(dashboard_env, tmp_path):
    path = f"{ROOT}/dashboards:import-from-report"
    spec = tmp_path / "销售周报_spec.json"
    spec.write_text(json.dumps({
        "title": "销售周报", "subtitle": "第 33 周",
        "kpis": [{"label": "销售总额", "sql": "SELECT SUM(amount) FROM sales"}],
        "sections": [
            {"title": "每日销售", "chart": {"type": "line", "x": "dt", "y": "amount"},
             "sql": "SELECT dt, SUM(amount) AS amount FROM sales GROUP BY dt"},
            {"title": "区域占比", "chart": "c_region"},
        ],
    }, ensure_ascii=False), encoding="utf-8")
    (tmp_path / "销售周报_data.json").write_text(json.dumps({
        "charts": {"c_region": {"series": [{"type": "pie", "data": [{"name": "华东", "value": 800}, {"name": "华北", "value": 200}]}]}},
    }, ensure_ascii=False), encoding="utf-8")
    body = {"spec_path": str(spec), "dashboard_name": "销售周报（导入）", "source_id": SOURCE_ID}

    status, payload = call("POST", path, body)
    assert status == 400 and payload["error"]["code"] == "IDEMPOTENCY_KEY_REQUIRED"

    status, payload = _post(path, body, "import-1")
    assert status == 201
    imported = data_of(payload)
    # 技能脚本读的是看板编号、名称和卡片（每张的标题、类型）
    assert imported["dashboard_id"].startswith("dash_") and imported["name"] == "销售周报（导入）"
    assert imported["description"] == "第 33 周"
    assert [(card["title"], card["card_type"]) for card in imported["cards"]] == [
        ("销售总额", "kpi"), ("每日销售", "chart"), ("区域占比", "chart"),
    ]
    assert imported["source_type"] == "dw-report" and imported["source_ref"] == str(spec.resolve())
    assert imported["workspace_id"] == WORKSPACE and imported["layout_json"] == "{}"
    cards = {card["title"]: card for card in imported["cards"]}
    assert cards["销售总额"]["sql_query"] == "SELECT SUM(amount) FROM sales"
    assert cards["销售总额"]["source_id"] == SOURCE_ID and cards["销售总额"]["order_index"] == 0
    assert cards["每日销售"]["order_index"] == 1 and cards["每日销售"]["echarts_option"] is None
    assert cards["区域占比"]["sql_query"] is None and cards["区域占比"]["order_index"] == 2
    assert json.loads(cards["区域占比"]["echarts_option"])["series"][0]["type"] == "pie"
    # 导入时记下的连接串只给脱敏摘要
    assert {card["datasource_ref"] for card in imported["cards"]} == {"sqlite:orders.sqlite"}

    status, payload = _post(path, body, "import-1")
    assert status == 201 and data_of(payload) == imported
    status, payload = call("GET", f"{ROOT}/dashboards")
    page = data_of(payload)
    assert page["total"] == 1 and page["items"][0]["cards_count"] == 3
    # 名称不传时取 spec 的标题
    status, payload = _post(path, {"spec_path": str(spec), "source_id": SOURCE_ID}, "import-2")
    assert status == 201 and data_of(payload)["name"] == "销售周报"


def test_import_from_report_refuses_before_writing_anything(dashboard_env, tmp_path):
    path = f"{ROOT}/dashboards:import-from-report"

    # 读不到 spec：details 带上找不到的路径
    missing = str(tmp_path / "no_such_spec.json")
    status, payload = _post(path, {"spec_path": missing}, "import-1")
    assert status == 422
    assert payload["error"] == {
        "code": "DASHBOARD_IMPORT_FAILED", "message": "读不到报告产出文件，无法导入看板", "retryable": False,
        "details": {"spec_path": missing},
    }

    # SQL 预检不通过：整批不导入，逐条给出是哪张卡片的哪条 SQL、为什么
    broken = tmp_path / "问题报告_spec.json"
    broken.write_text(json.dumps({
        "title": "问题报告",
        "sections": [{"title": "趋势", "sql": "SELECT nope FROM no_such_table"}],
        "kpis": [{"label": "没有 SQL"}],
    }, ensure_ascii=False), encoding="utf-8")
    status, payload = _post(path, {"spec_path": str(broken), "source_id": SOURCE_ID}, "import-2")
    assert status == 422 and payload["error"]["code"] == "DASHBOARD_SQL_INVALID"
    assert payload["error"]["retryable"] is False
    errors = payload["error"]["details"]["errors"]
    assert [(error["kind"], error["title"]) for error in errors] == [("chart", "趋势"), ("kpi", "没有 SQL")]
    assert errors[0]["sql"] == "SELECT nope FROM no_such_table" and "no such table" in errors[0]["error"]
    assert errors[1]["sql"] == "" and "sql" in errors[1]["error"]

    # spec 里有 SQL 却没给数据源；给了没登记的数据源
    status, payload = _post(path, {"spec_path": str(broken)}, "import-3")
    assert status == 422 and payload["error"]["code"] == "VALIDATION_FAILED"
    assert payload["error"]["message"] == "source_id is required for dashboard SQL"
    status, payload = _post(path, {"spec_path": str(broken), "source_id": "ghost"}, "import-4")
    assert status == 404 and payload["error"]["code"] == "SOURCE_NOT_FOUND"

    assert _get(f"{ROOT}/dashboards") == {
        "workspace_id": WORKSPACE, "items": [], "next_page_token": "", "total": 0,
    }


# ---------------------------------------------------------------------------
# 能力
# ---------------------------------------------------------------------------


def test_each_operation_checks_its_capability(dashboard_env):
    dashboard_id = _create_dashboard("销售看板", "dashboard-1")["dashboard_id"]
    base = f"{ROOT}/dashboards/{dashboard_id}"
    card = _create_card(dashboard_id, {"title": "日报", "sql_query": "SELECT 1", "source_id": SOURCE_ID}, "card-1")
    status, payload = _post(f"{ROOT}/dimensions", {"name": "大区"}, "dimension-1")
    dimension = f"{ROOT}/dimensions/{data_of(payload)['dimension_id']}"

    for method, path, body in [
        ("GET", f"{ROOT}/dashboards", None), ("GET", base, None), ("GET", f"{base}/cards", None),
        ("GET", f"{ROOT}/dimensions", None), ("GET", dimension, None), ("GET", f"{dimension}/values", None),
        ("POST", f"{base}:render", {}), ("POST", f"{base}/cards/{card['card_id']}:render", {}),
    ]:
        status, payload = call_on(router.ROUTER, method, path, body, principal=READER)
        assert status == 200, (method, path, payload)

    for method, path, body in [
        ("POST", f"{ROOT}/dashboards", {"name": "x"}), ("PATCH", base, {"name": "x"}), ("DELETE", base, None),
        ("POST", f"{ROOT}/dashboards:import-from-report", {"spec_path": "/no_such_spec.json"}),
        ("POST", f"{base}/cards", {"title": "x"}), ("PATCH", f"{base}/cards/{card['card_id']}", {"title": "x"}),
        ("DELETE", f"{base}/cards/{card['card_id']}", None), ("POST", f"{base}/cards:reorder", {"card_ids": []}),
        ("POST", f"{ROOT}/dimensions", {"name": "x"}), ("PATCH", dimension, {"name": "x"}), ("DELETE", dimension, None),
    ]:
        status, payload = call_on(router.ROUTER, method, path, body, {"Idempotency-Key": "denied"}, principal=READER)
        assert status == 403 and payload["error"]["code"] == "ACCESS_DENIED", (method, path, payload)
        assert payload["error"]["details"] == {"operation": registry.ROUTER.match(method, path)[0].operation_id}
    # 被拒绝的请求没有执行
    assert _get(f"{ROOT}/dashboards")["total"] == 1
    assert _get(f"{ROOT}/dashboards")["items"][0]["name"] == "销售看板"
    assert _cards_of(dashboard_id) == [_row(card)]
    assert _get(f"{ROOT}/dimensions")["total"] == 1

    # 只有写权限的调用方能写、不能读
    status, payload = call_on(router.ROUTER, "GET", f"{ROOT}/dashboards", principal=WRITER)
    assert status == 403 and payload["error"]["code"] == "ACCESS_DENIED"
    status, payload = call_on(
        router.ROUTER, "POST", f"{ROOT}/dashboards", {"name": "只写"}, {"Idempotency-Key": "writer-1"}, principal=WRITER
    )
    assert status == 201 and data_of(payload)["name"] == "只写"
    assert _get(f"{ROOT}/dashboards")["total"] == 2
