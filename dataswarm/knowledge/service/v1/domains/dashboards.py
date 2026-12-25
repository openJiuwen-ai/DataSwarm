# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""/v1 的看板接口：维度、看板、看板上的卡片，以及从 dw-report 的产出导入看板。

看板的后端在 ``engine/dashboard/db.py``：维度、看板、卡片三张表的读写，以及卡片的渲染。这里的接口只做
编排和翻译。卡片里保存一条 SQL，渲染时在这张卡片绑定的数据源上以只读方式执行，生成图表配置并缓存；
产品对用户的数据库只读，这里没有任何修改用户数据库的入口。

读取单个资源时 ``data`` 就是资源本身；列表返回 ``items``。维度、看板、卡片行里以 JSON 文本存储的列
（``value_list``、``layout_json``、``chart_spec`` 等）按存储列原样返回，渲染结果里的同名成员是解析后的对象；
``datasource_ref`` 只给脱敏摘要，卡片和维度绑定的是哪个数据源看 ``source_id``。
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from ....engine.common import workspace_context
from ....engine.dashboard import db
from ..errors import NOT_FOUND, VALIDATION_FAILED, ApiError, define
from ..mapping import translated
from ..paging import paginate
from ..request import V1Request
from ..router import route
from ..schema import Any_, Arr, Bool, Field, Int, Obj, Str

TAG = "dashboards"
CAP_READ = "dashboard:read"
CAP_WRITE = "dashboard:write"

DASHBOARD_IMPORT_FAILED = define("DASHBOARD_IMPORT_FAILED", 422, "读不到报告产出文件，无法导入看板")
DASHBOARD_SQL_INVALID = define("DASHBOARD_SQL_INVALID", 422, "报告里的 SQL 没有通过导入前的校验")

_ROOT = "/v1/workspaces/{workspace_id}"
_LEGACY = "/api/dataagent/dashboard"
#: 接口按 source_id 解析数据源（执行、预检 SQL）时可能给出的失败；没给 source_id 是其中的 QUERY_VALIDATION_FAILED
_SOURCE_ERRORS = ("SOURCE_NOT_FOUND", "SOURCE_DISABLED", "QUERY_VALIDATION_FAILED", "CAPABILITY_UNSUPPORTED")


def _call(function: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """调用看板的业务函数，并把它抛出的失败翻译成稳定错误。

    Args:
        function: ``engine/dashboard`` 里的业务函数。
        *args: 传给它的位置参数。
        **kwargs: 传给它的关键字参数。

    Returns:
        业务函数的返回值，不做加工。

    Raises:
        ApiError: 业务失败。参数不合法（例如时间范围的日期格式不对）是 ``422 VALIDATION_FAILED``，
            说明用业务层的原话；数据源不存在、已停用或不在工作空间里沿用数据源的稳定码。
    """
    try:
        with translated():
            return function(*args, **kwargs)
    except (TypeError, ValueError) as exc:
        raise ApiError(VALIDATION_FAILED.code, str(exc)) from exc


def _existing(function: Callable[..., dict | None], resource: str, *args: Any) -> dict:
    """读取一个必须存在的资源，不存在时是 404。"""
    found = function(*args)
    if not found:
        raise ApiError(NOT_FOUND.code, f"{resource}不存在")
    return found


def _shown(row: dict) -> dict:
    """一行给调用方看的形态：``datasource_ref`` 只给脱敏摘要，其余列原样。

    连接串里可能带主机和凭据；卡片、维度绑定的是哪个数据源由 ``source_id`` 说明。
    """
    ref = row.get("datasource_ref")
    return {**row, "datasource_ref": workspace_context.sanitize_ref(ref)} if ref else dict(row)


def _dashboard(dashboard: dict | None) -> dict:
    """看板行连同它的卡片，按给调用方看的形态返回；看板不存在时是 404。"""
    if not dashboard:
        raise ApiError(NOT_FOUND.code, "看板不存在")
    return {**_shown(dashboard), "cards": [_shown(card) for card in dashboard["cards"]]}


def _card_of(dashboard_id: str, card_id: str) -> dict:
    """读取属于 ``dashboard_id`` 的卡片：卡片不存在，或者属于别的看板，都是 404。"""
    card = db.get_card(card_id)
    if not card or card["dashboard_id"] != dashboard_id:
        raise ApiError(NOT_FOUND.code, "卡片不存在")
    return card


def _time_range(body: dict) -> tuple[str, str] | None:
    """请求体里的时间范围；没有给时为 ``None``。"""
    given = body.get("time_range")
    return (given["start"], given["end"]) if given else None


def _sql_errors(result: dict) -> list[dict]:
    """导入预检给出的失败清单：哪一张卡片的哪一条 SQL、失败原因。"""
    errors = result.get("details")
    return [dict(item) for item in errors if isinstance(item, dict)] if isinstance(errors, list) else []


# ---------------------------------------------------------------------------
# 请求体的形状
#
# 写接口只声明业务层会读取的字段，编号一律由服务端生成。字段不带缺省值：缺省由业务层按创建还是修改
# 各自决定（修改时没带的字段保持原值），接口层不替它填。
# ---------------------------------------------------------------------------

_DIMENSION_FIELDS: dict[str, Field] = {
    "name": Str(),
    "label": Str(nullable=True), "description": Str(nullable=True),
    "dim_type": Str(enum=("time", "region", "category"), description="维度类型，缺省为 category"),
    "value_source": Str(enum=("sql", "manual"), description="维度值的来源：manual 取 value_list，sql 执行 value_sql"),
    "value_sql": Str(nullable=True, description="value_source 为 sql 时取维度值的 SQL"),
    "value_list": Arr(Any_(), nullable=True, description="value_source 为 manual 时的维度值列表"),
    "datasource_ref": Str(nullable=True, description="连接串，只作记录；执行 SQL 看 source_id"),
    "source_id": Str(nullable=True, description="value_source 为 sql 时执行 SQL 的数据源"),
}
_DASHBOARD_FIELDS: dict[str, Field] = {
    "name": Str(),
    "description": Str(nullable=True),
    "owner": Str(description="归属人，缺省为 demo"),
    "layout_json": Obj({}, additional=True, description="看板的布局"),
    "filter_defaults": Obj({}, additional=True, nullable=True, description="默认的筛选条件：time_range、dimensions"),
    "source_type": Str(nullable=True, description="看板的来源，例如 manual、dw-report、ai-agent"),
    "source_ref": Str(nullable=True, description="来源的引用，例如导入所用报告文件的路径"),
}
_GRID = Obj({"row": Int(), "col": Int(), "w": Int(), "h": Int()}, additional=True, description="卡片在看板里的位置")
_CHART_SPEC = Obj({
    "type": Str(nullable=True, description="图表类型，例如 line、bar、pie、scatter、heatmap；缺省为 bar"),
    "x": Str(nullable=True, description="横轴或分类列"), "y": Any_(description="数值列；多列时是一个字符串数组"),
    "color": Str(nullable=True, description="可选的分组列"),
}, additional=True, nullable=True, description="图表规格，由 dw-report 的 charts.options 解释；修改时传 null 表示清空")
_CARD_FIELDS: dict[str, Field] = {
    "metric_id": Str(nullable=True, description="历史标签字段，只用于展示"),
    "title": Str(),
    "card_type": Str(enum=("metric", "chart", "kpi"), description="卡片类型，缺省为 metric；kpi 取首行首列作为当前值"),
    "chart_spec": _CHART_SPEC,
    "echarts_option": Obj({}, additional=True, nullable=True, description="直接给出的 ECharts option"),
    "sql_query": Str(nullable=True, description="卡片执行的 SQL，可以带 {{time_start}}、{{time_end}} 占位符"),
    "datasource_ref": Str(nullable=True, description="连接串，只作记录；执行 SQL 看 source_id"),
    "source_id": Str(nullable=True, description="sql_query 执行的数据源；SQL 执行时必须是这个工作空间里登记的数据源"),
    "sparkline_sql": Str(nullable=True), "grid_pos": _GRID,
    "display_format": Str(nullable=True), "trend_direction": Str(nullable=True),
    "order_index": Int(description="在看板里的顺序，缺省为 0"),
}
_TIME_RANGE = Obj({
    "start": Str(required=True, description="起始日期，格式 YYYY-MM-DD"),
    "end": Str(required=True, description="结束日期，格式 YYYY-MM-DD"),
}, additional=False, nullable=True, description="时间范围；start 和 end 必须同时给出")

# 修改接口能带的字段 = 创建时的字段里业务层会更新的那些，外加只有修改才生效的状态
#: 新建的看板一律是 active，状态只能之后改
_DASHBOARD_PATCH = {**_DASHBOARD_FIELDS, "status": Str(enum=("active", "archived"), description="归档后不再出现在默认列表里")}
#: 卡片、维度的 datasource_ref 只在创建时记录；执行 SQL 只认 source_id，创建后不再修改它
_DIMENSION_PATCH = {key: field for key, field in _DIMENSION_FIELDS.items() if key != "datasource_ref"}
_CARD_PATCH = {key: field for key, field in _CARD_FIELDS.items() if key != "datasource_ref"}

# ---------------------------------------------------------------------------
# 响应的形状
# ---------------------------------------------------------------------------

_DIMENSION = Obj({
    "dimension_id": Str(), "name": Str(), "label": Str(nullable=True), "description": Str(nullable=True),
    "dim_type": Str(), "value_source": Str(), "value_sql": Str(nullable=True),
    "value_list": Str(nullable=True, description="维度值列表，JSON 数组文本（存储列原样返回）"),
    "datasource_ref": Str(nullable=True, description="连接串的脱敏摘要，只留类型和库名"),
    "source_id": Str(nullable=True), "created_at": Str(), "updated_at": Str(),
}, additional=True)
_DIMENSIONS = Obj({
    "items": Arr(_DIMENSION), "next_page_token": Str(), "total": Int(description="维度的总数"), "workspace_id": Str(),
}, additional=False)
_DIMENSION_ID = Obj({"dimension_id": Str(), "workspace_id": Str()}, additional=False)
_VALUES = Obj({"values": Arr(Any_()), "workspace_id": Str()}, additional=False, description=(
    "value_source 为 sql 时是 SQL 的查询结果，否则是 value_list。维度不存在或 SQL 执行失败时 values 为空"
))
_CARD = Obj({
    "card_id": Str(), "dashboard_id": Str(), "metric_id": Str(nullable=True), "title": Str(), "card_type": Str(),
    "chart_spec": Str(nullable=True, description="图表规格，JSON 文本（存储列原样返回）"),
    "echarts_option": Str(nullable=True, description="缓存的 ECharts option，JSON 文本（存储列原样返回）"),
    "sql_query": Str(nullable=True),
    "datasource_ref": Str(nullable=True, description="连接串的脱敏摘要，只留类型和库名"),
    "source_id": Str(nullable=True),
    "binding_generation": Int(description=(
        "卡片绑定的数据源代际。数据源换过连接地址之后和当前代际不一致，卡片要先编辑才能继续渲染"
    )),
    "sparkline_sql": Str(nullable=True), "grid_pos": Str(description="位置，JSON 文本（存储列原样返回）"),
    "display_format": Str(nullable=True), "trend_direction": Str(nullable=True), "order_index": Int(),
    "created_at": Str(), "updated_at": Str(),
}, additional=True)
_DASHBOARD = Obj({
    "dashboard_id": Str(), "name": Str(), "description": Str(nullable=True), "owner": Str(),
    "layout_json": Str(nullable=True, description="布局，JSON 文本（存储列原样返回）"),
    "filter_defaults": Str(nullable=True, description="默认筛选条件，JSON 文本（存储列原样返回）"),
    "status": Str(), "source_type": Str(nullable=True), "source_ref": Str(nullable=True),
    "created_at": Str(), "updated_at": Str(),
}, additional=True)
_DASHBOARDS = Obj({
    "items": Obj({**_DASHBOARD.properties, "cards_count": Int()}, additional=True),
    "next_page_token": Str(), "total": Int(description="符合筛选条件的看板数"), "workspace_id": Str(),
}, additional=False)
_DASHBOARD_DETAIL = Obj({**_DASHBOARD.properties, "cards": Arr(_CARD)}, additional=True)
_DASHBOARD_ID = Obj({"dashboard_id": Str(), "workspace_id": Str()}, additional=False)
_CARDS = Obj({"cards": Arr(_CARD), "workspace_id": Str()}, additional=False)
_CARD_ID = Obj({"card_id": Str(), "dashboard_id": Str(), "workspace_id": Str()}, additional=False)
_RENDERED_CARD = Obj({
    "card_id": Str(), "title": Str(), "card_type": Str(), "metric_id": Str(nullable=True), "grid_pos": _GRID,
    "echarts_option": Obj({}, additional=True, nullable=True, description="图表配置；KPI 卡片和渲染失败时为 null"),
    "current_value": Any_(nullable=True, description="KPI 卡片的当前值；其他类型的卡片为 null"),
    "error": Str(description="渲染失败的原因，例如数据源失效；成功时没有这个字段"),
}, additional=True)
_RENDER_OPTIONS = Obj({
    "force_refresh": Bool(default=False, description="忽略缓存的渲染结果，重新执行 SQL"),
}, additional=False)
_RENDER_BODY = Obj({
    **_RENDER_OPTIONS.properties,
    "time_range": _TIME_RANGE,
    "dimensions": Obj({}, additional=True, nullable=True, description="筛选的维度值；卡片 SQL 不使用它，原样接受"),
}, additional=False)
_RENDERED_DASHBOARD = Obj({
    "dashboard_id": Str(), "name": Str(), "description": Str(nullable=True),
    "layout_json": Obj({}, additional=True, description="布局（解析后的对象）"),
    "filter_defaults": Obj({}, additional=True, nullable=True, description="默认筛选条件（解析后的对象）"),
    "cards": Arr(_RENDERED_CARD), "workspace_id": Str(),
}, additional=False)


# ---------------------------------------------------------------------------
# 维度
# ---------------------------------------------------------------------------


@route(
    "GET", f"{_ROOT}/dimensions", operation_id="listDimensions", summary="分页列出维度",
    tags=(TAG,), scope="workspace", capability=CAP_READ, listed=True, page_size=(200, 1000),
    response=_DIMENSIONS, legacy=(f"GET {_LEGACY}/dimensions",),
)
def list_dimensions(req: V1Request) -> dict:
    """按最近修改在前列出维度。"""
    return paginate([_shown(row) for row in db.list_dimensions()], req.pager)


@route(
    "POST", f"{_ROOT}/dimensions", operation_id="createDimension", summary="新建维度",
    tags=(TAG,), scope="workspace", capability=CAP_WRITE, side_effects=True, success_status=201,
    body=Obj(_DIMENSION_FIELDS, additional=False), response=_DIMENSION,
    errors=("VALIDATION_FAILED", *_SOURCE_ERRORS),
    description="value_source 为 sql 时，source_id 必须是这个工作空间里登记的数据源。",
    legacy=(f"POST {_LEGACY}/dimensions",),
)
def create_dimension(req: V1Request) -> dict:
    """新建维度；编号由服务端生成。"""
    return _shown(_call(db.create_dimension, dict(req.body)))


@route(
    "GET", f"{_ROOT}/dimensions/{{dimension_id}}", operation_id="getDimension", summary="读取一个维度",
    tags=(TAG,), scope="workspace", capability=CAP_READ, response=_DIMENSION, errors=("NOT_FOUND",),
    legacy=(f"GET {_LEGACY}/dimensions/{{id}}",),
)
def get_dimension(req: V1Request) -> dict:
    """读取维度。"""
    return _shown(_existing(db.get_dimension, "维度", req.path_params["dimension_id"]))


@route(
    "PATCH", f"{_ROOT}/dimensions/{{dimension_id}}", operation_id="updateDimension", summary="修改维度",
    tags=(TAG,), scope="workspace", capability=CAP_WRITE,
    body=Obj(_DIMENSION_PATCH, additional=False), response=_DIMENSION,
    errors=("NOT_FOUND", "VALIDATION_FAILED", *_SOURCE_ERRORS),
    description="只改请求体里带的字段；名称、说明等文字传 null 不生效，value_list 传空数组或 null 表示清空。",
    legacy=(f"POST {_LEGACY}/dimensions/{{id}}/update",),
)
def update_dimension(req: V1Request) -> dict:
    """修改维度的名称、取值方式等。"""
    updated = _call(db.update_dimension, req.path_params["dimension_id"], dict(req.body))
    if not updated:
        raise ApiError(NOT_FOUND.code, "维度不存在")
    return _shown(updated)


@route(
    "DELETE", f"{_ROOT}/dimensions/{{dimension_id}}", operation_id="deleteDimension", summary="删除维度",
    tags=(TAG,), scope="workspace", capability=CAP_WRITE, response=_DIMENSION_ID, errors=("NOT_FOUND",),
    legacy=(f"POST {_LEGACY}/dimensions/{{id}}/delete",),
)
def delete_dimension(req: V1Request) -> dict:
    """删除维度。"""
    dimension_id = req.path_params["dimension_id"]
    if not db.delete_dimension(dimension_id):
        raise ApiError(NOT_FOUND.code, "维度不存在")
    return {"dimension_id": dimension_id}


@route(
    "GET", f"{_ROOT}/dimensions/{{dimension_id}}/values", operation_id="getDimensionValues",
    summary="读取维度的取值", tags=(TAG,), scope="workspace", capability=CAP_READ, response=_VALUES,
    legacy=(f"GET {_LEGACY}/dimensions/{{id}}/values",),
)
def get_dimension_values(req: V1Request) -> dict:
    """读取维度的取值：手工维度的值列表，或在维度绑定的数据源上执行 value_sql 的结果。"""
    return {"values": db.get_dimension_values(req.path_params["dimension_id"])}


# ---------------------------------------------------------------------------
# 看板
# ---------------------------------------------------------------------------


@route(
    "GET", f"{_ROOT}/dashboards", operation_id="listDashboards", summary="分页列出看板",
    tags=(TAG,), scope="workspace", capability=CAP_READ, listed=True, page_size=(200, 1000),
    query={
        "status": Str(default="", enum=("", "active", "archived"), description="按状态筛选；不传表示全部"),
        "owner": Str(default="", description="按归属人筛选"),
    },
    response=_DASHBOARDS, legacy=(f"GET {_LEGACY}/dashboards",),
)
def list_dashboards(req: V1Request) -> dict:
    """按最近修改在前列出看板，每项带卡片数量。"""
    params = req.params
    return paginate(db.list_dashboards(params["status"] or None, params["owner"] or None), req.pager)


@route(
    "POST", f"{_ROOT}/dashboards", operation_id="createDashboard", summary="新建看板",
    tags=(TAG,), scope="workspace", capability=CAP_WRITE, side_effects=True, success_status=201,
    body=Obj(_DASHBOARD_FIELDS, additional=False), response=_DASHBOARD_DETAIL,
    errors=("VALIDATION_FAILED",),
    description="新看板没有卡片；编号由服务端生成。",
    legacy=(f"POST {_LEGACY}/dashboards",),
)
def create_dashboard(req: V1Request) -> dict:
    """新建一个空的看板。"""
    return _dashboard(_call(db.create_dashboard, dict(req.body)))


@route(
    "POST", f"{_ROOT}/dashboards:import-from-report", operation_id="importDashboardFromReport",
    summary="从 dw-report 的产出导入看板", tags=(TAG,), scope="workspace", capability=CAP_WRITE,
    side_effects=True, success_status=201,
    body=Obj({
        "spec_path": Str(required=True, description="dw-report 产出的 spec 文件路径；同目录的数据文件一并读取"),
        "dashboard_name": Str(nullable=True, description="看板名称；不传时取 spec 的标题"),
        "source_id": Str(nullable=True, description="卡片 SQL 执行的数据源；spec 里有 SQL 时必填"),
    }, additional=False),
    response=_DASHBOARD_DETAIL,
    errors=("VALIDATION_FAILED", "DASHBOARD_IMPORT_FAILED", "DASHBOARD_SQL_INVALID", *_SOURCE_ERRORS),
    description=(
        "spec 的每个 section 和 kpi 各成一张卡片。导入前先在数据源上预检每条 SQL：有不通过的卡片时整批不导入，"
        "返回 `DASHBOARD_SQL_INVALID`，`details.errors` 逐条给出是哪张卡片的哪条 SQL、失败原因；"
        "spec 文件读不到时返回 `DASHBOARD_IMPORT_FAILED`。应当导入 dw-report 产出的原始 spec，不要改写其中的 SQL。"
    ),
    legacy=(f"POST {_LEGACY}/import-from-report",),
)
def import_from_report(req: V1Request) -> dict:
    """按 dw-report 的 spec 和数据文件创建看板和卡片。"""
    body = req.body
    result = _call(
        db.import_from_report, spec_path=body["spec_path"], dashboard_name=body.get("dashboard_name"),
        source_id=body.get("source_id"),
    )
    if not result:
        raise ApiError(DASHBOARD_IMPORT_FAILED.code, details={"spec_path": body["spec_path"]})
    if result.get("error"):
        raise ApiError(DASHBOARD_SQL_INVALID.code, details={"errors": _sql_errors(result)})
    return _dashboard(result)


@route(
    "GET", f"{_ROOT}/dashboards/{{dashboard_id}}", operation_id="getDashboard", summary="读取一个看板和它的卡片",
    tags=(TAG,), scope="workspace", capability=CAP_READ, response=_DASHBOARD_DETAIL, errors=("NOT_FOUND",),
    legacy=(f"GET {_LEGACY}/dashboards/{{id}}",),
)
def get_dashboard(req: V1Request) -> dict:
    """读取看板，附带它的全部卡片。"""
    return _dashboard(db.get_dashboard(req.path_params["dashboard_id"]))


@route(
    "PATCH", f"{_ROOT}/dashboards/{{dashboard_id}}", operation_id="updateDashboard", summary="修改看板",
    tags=(TAG,), scope="workspace", capability=CAP_WRITE,
    body=Obj(_DASHBOARD_PATCH, additional=False), response=_DASHBOARD_DETAIL, errors=("NOT_FOUND",),
    description="只改请求体里带的字段；filter_defaults 传 null 表示清空。",
    legacy=(f"POST {_LEGACY}/dashboards/{{id}}/update",),
)
def update_dashboard(req: V1Request) -> dict:
    """修改看板的名称、布局、默认筛选等。"""
    updated = _call(db.update_dashboard, req.path_params["dashboard_id"], dict(req.body))
    return _dashboard(updated)


@route(
    "DELETE", f"{_ROOT}/dashboards/{{dashboard_id}}", operation_id="deleteDashboard", summary="删除看板和它的卡片",
    tags=(TAG,), scope="workspace", capability=CAP_WRITE, response=_DASHBOARD_ID, errors=("NOT_FOUND",),
    legacy=(f"POST {_LEGACY}/dashboards/{{id}}/delete",),
)
def delete_dashboard(req: V1Request) -> dict:
    """删除看板，连同它上面的全部卡片。"""
    dashboard_id = req.path_params["dashboard_id"]
    if not db.delete_dashboard(dashboard_id):
        raise ApiError(NOT_FOUND.code, "看板不存在")
    return {"dashboard_id": dashboard_id}


@route(
    "POST", f"{_ROOT}/dashboards/{{dashboard_id}}:render", operation_id="renderDashboard",
    summary="渲染看板的全部卡片", tags=(TAG,), scope="workspace", capability=CAP_READ,
    body=_RENDER_BODY, response=_RENDERED_DASHBOARD, errors=("NOT_FOUND", "VALIDATION_FAILED"),
    description=(
        "逐张卡片执行 SQL 并生成图表配置，结果缓存到卡片上。卡片的 SQL 带时间占位符，或者要求强制刷新时才重新执行。"
        "单张卡片渲染失败不影响其他卡片，失败原因在该卡片的 error 里。"
    ),
    legacy=(f"POST {_LEGACY}/dashboards/{{id}}/render",),
)
def render_dashboard(req: V1Request) -> dict:
    """渲染整个看板。"""
    dashboard_id = req.path_params["dashboard_id"]
    rendered = _call(
        db.render_dashboard, dashboard_id, force_refresh=req.body["force_refresh"], time_range=_time_range(req.body),
    )
    if not rendered:
        raise ApiError(NOT_FOUND.code, "看板不存在")
    return rendered


# ---------------------------------------------------------------------------
# 卡片
# ---------------------------------------------------------------------------


@route(
    "GET", f"{_ROOT}/dashboards/{{dashboard_id}}/cards", operation_id="listDashboardCards",
    summary="列出看板上的卡片", tags=(TAG,), scope="workspace", capability=CAP_READ, response=_CARDS,
    errors=("NOT_FOUND",),
    legacy=(f"GET {_LEGACY}/dashboards/{{id}}/cards",),
)
def list_cards(req: V1Request) -> dict:
    """按在看板里的顺序列出卡片。"""
    dashboard_id = req.path_params["dashboard_id"]
    _existing(db.get_dashboard, "看板", dashboard_id)
    return {"cards": [_shown(card) for card in db.list_cards(dashboard_id)]}


@route(
    "POST", f"{_ROOT}/dashboards/{{dashboard_id}}/cards", operation_id="createDashboardCard",
    summary="在看板上添加一张卡片", tags=(TAG,), scope="workspace", capability=CAP_WRITE,
    side_effects=True, success_status=201, body=Obj(_CARD_FIELDS, additional=False), response=_CARD,
    errors=("NOT_FOUND", "VALIDATION_FAILED", *_SOURCE_ERRORS),
    description="卡片带 sql_query 时，source_id 必须是这个工作空间里登记的数据源。编号由服务端生成。",
    legacy=(f"POST {_LEGACY}/dashboards/{{id}}/cards",),
)
def create_card(req: V1Request) -> dict:
    """在看板上添加卡片。"""
    dashboard_id = req.path_params["dashboard_id"]
    _existing(db.get_dashboard, "看板", dashboard_id)
    return _shown(_call(db.create_card, dashboard_id, dict(req.body)))


@route(
    "POST", f"{_ROOT}/dashboards/{{dashboard_id}}/cards:reorder", operation_id="reorderDashboardCards",
    summary="调整看板上卡片的顺序", tags=(TAG,), scope="workspace", capability=CAP_WRITE, side_effects=True,
    body=Obj({
        "card_ids": Arr(Str(), required=True, description="卡片编号，按期望的先后顺序排列"),
    }, additional=False),
    response=Obj({"dashboard_id": Str(), "card_ids": Arr(Str()), "workspace_id": Str()}, additional=False),
    errors=("NOT_FOUND",),
    description="按给出的顺序重排这些卡片；不属于这个看板的卡片编号被忽略。",
    legacy=(f"POST {_LEGACY}/dashboards/{{id}}/reorder",),
)
def reorder_cards(req: V1Request) -> dict:
    """按 card_ids 的顺序重排看板上的卡片。"""
    dashboard_id = req.path_params["dashboard_id"]
    _existing(db.get_dashboard, "看板", dashboard_id)
    card_ids = list(req.body["card_ids"])
    db.reorder_cards(dashboard_id, card_ids)
    return {"dashboard_id": dashboard_id, "card_ids": card_ids}


@route(
    "PATCH", f"{_ROOT}/dashboards/{{dashboard_id}}/cards/{{card_id}}", operation_id="updateDashboardCard",
    summary="修改卡片", tags=(TAG,), scope="workspace", capability=CAP_WRITE,
    body=Obj(_CARD_PATCH, additional=False), response=_CARD,
    errors=("NOT_FOUND", "VALIDATION_FAILED", *_SOURCE_ERRORS),
    description="只改请求体里带的字段。换了数据源或 SQL 之后卡片的绑定代际随之更新，缓存的渲染结果要重新生成。",
    legacy=(f"POST {_LEGACY}/dashboards/{{id}}/cards/{{card_id}}/update",),
)
def update_card(req: V1Request) -> dict:
    """修改卡片的 SQL、图表规格、位置等。"""
    dashboard_id, card_id = req.path_params["dashboard_id"], req.path_params["card_id"]
    _card_of(dashboard_id, card_id)
    return _shown(_call(db.update_card, card_id, dict(req.body)))


@route(
    "DELETE", f"{_ROOT}/dashboards/{{dashboard_id}}/cards/{{card_id}}", operation_id="deleteDashboardCard",
    summary="从看板上删除卡片", tags=(TAG,), scope="workspace", capability=CAP_WRITE, response=_CARD_ID,
    errors=("NOT_FOUND",), legacy=(f"POST {_LEGACY}/dashboards/{{id}}/cards/{{card_id}}/delete",),
)
def delete_card(req: V1Request) -> dict:
    """删除卡片。"""
    dashboard_id, card_id = req.path_params["dashboard_id"], req.path_params["card_id"]
    _card_of(dashboard_id, card_id)
    db.delete_card(card_id)
    return {"card_id": card_id, "dashboard_id": dashboard_id}


@route(
    "POST", f"{_ROOT}/dashboards/{{dashboard_id}}/cards/{{card_id}}:render", operation_id="renderDashboardCard",
    summary="渲染一张卡片", tags=(TAG,), scope="workspace", capability=CAP_READ, body=_RENDER_OPTIONS,
    response=_RENDERED_CARD, errors=("NOT_FOUND", "VALIDATION_FAILED"),
    description=(
        "执行卡片的 SQL 并生成图表配置，结果缓存到卡片上。数据源换过连接地址而卡片没有重新编辑时不能渲染，"
        "原因在 error 里。"
    ),
    legacy=(f"POST {_LEGACY}/cards/{{card_id}}/render",),
)
def render_card(req: V1Request) -> dict:
    """渲染一张卡片。"""
    dashboard_id, card_id = req.path_params["dashboard_id"], req.path_params["card_id"]
    _card_of(dashboard_id, card_id)
    return _call(db.render_card, card_id, force_refresh=req.body["force_refresh"])

