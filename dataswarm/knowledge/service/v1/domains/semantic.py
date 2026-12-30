# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""/v1 的语义层接口：本体工作台、语义浏览、结构采集任务、表关联、召回和字段资料。

语义层保存数据源的物理结构快照，并在这个快照上承载本体工作台（实体结构、物理映射、业务关系、
领域视图）。这里的接口只做编排和翻译，业务仍在 ``engine/semantic/`` 的各个模块里：
读取不执行业务 SQL（工作台的 ``workbench:preview`` 除外，它按已保存的映射走只读取数边界读取最多 10 行），
保存沿用现有的发布边界和修订号校验；结构采集的「采集、比较、发布、影响传播」仍在业务层自己的元库事务里
完成，接口层不在外面再包事务。

工作台的修改（保存实体、视图、关系，新建或修订知识）在 ``PATCH …/semantic/workbench`` 里按 ``action`` 区分，
需要编辑能力；只读的三个操作（修改历史、来源数据预览、检验召回）各自是独立接口，只要读取能力。
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from ....engine.release import context as release_context
from ....engine.semantic import service
from ....engine.semantic import workbench_actions as actions
from ....engine.semantic.browser import browse, sanitize
from ....engine.semantic.workbench import mutate as mutate_workbench
from ....engine.semantic.workbench import read as read_workbench
from ....engine.semantic.workbench_store import RevisionConflict
from ..errors import ACCESS_DENIED, NOT_FOUND, SOURCE_NOT_FOUND, VALIDATION_FAILED, ApiError, define
from ..mapping import translated
from ..paging import paginate
from ..request import V1Request
from ..router import route
from ..schema import Any_, Arr, Bool, Int, Num, Obj, OneOf, Str

TAG = "semantic"
CAP_READ = "semantic:read"
CAP_COLLECT = "semantic:collect"
CAP_CURATE = "semantic:curate"
CAP_EDIT = "working-copy:write"

REVISION_CONFLICT = define("REVISION_CONFLICT", 409, "内容已经被别人更新，请刷新后重新编辑")

#: 采集任务列表最多读取最近这么多条记录（存储层一次最多返回的条数）
_RUN_WINDOW = 200
#: 采集任务的终态：到了这两个状态之一，这次采集就算执行完了
_RUN_FINISHED = frozenset({"published", "failed"})
_VIEWS = ("graph", "documents", "tables", "history-sql", "table-profile", "fields", "profile", "values")
_KNOWLEDGE_KINDS = ("entity", "term", "rule", "mapping", "example")

_SOURCE_UNAVAILABLE = "数据源不存在、不属于这个工作空间或已停用"
#: 业务层用 ``PermissionError`` 或 ``ValueError`` 加这两个固定文本之一表示「数据源不可用」。
#: 引擎还没有专门的异常类型，只能按文本识别；文本变了会退回 403 / 422 的通用翻译，不会误判。
_SOURCE_GONE = frozenset({"source_not_available", "数据源不在当前空间中或已停用"})


def _call(function: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """调用语义层的业务函数，并把它抛出的失败翻译成稳定错误。

    Args:
        function: ``engine/semantic`` 里的业务函数。
        *args: 传给它的位置参数。
        **kwargs: 传给它的关键字参数。

    Returns:
        业务函数的返回值，不做加工。

    Raises:
        ApiError: 业务失败。修订冲突是 ``409 REVISION_CONFLICT``；数据源不存在、不属于这个工作空间
            或已停用是 ``404 SOURCE_NOT_FOUND``；其余参数和状态校验失败是 ``422 VALIDATION_FAILED``；
            没有权限是 ``403 ACCESS_DENIED``。
    """
    try:
        with translated():
            return function(*args, **kwargs)
    except RevisionConflict as exc:
        raise ApiError(REVISION_CONFLICT.code, str(exc)) from exc
    except ApiError as exc:
        if exc.code == ACCESS_DENIED.code and exc.message in _SOURCE_GONE:
            raise ApiError(SOURCE_NOT_FOUND.code, _SOURCE_UNAVAILABLE) from exc
        raise
    except (TypeError, ValueError) as exc:
        if str(exc) in _SOURCE_GONE:
            raise ApiError(SOURCE_NOT_FOUND.code, _SOURCE_UNAVAILABLE) from exc
        raise ApiError(VALIDATION_FAILED.code, str(exc)) from exc


# ---------------------------------------------------------------------------
# 请求体和响应的形状
# ---------------------------------------------------------------------------

_PROPERTY = Obj({
    "id": Str(max_length=80, description="属性身份；不传时由服务端生成"),
    "name": Str(required=True, min_length=1, max_length=200),
    "definition": Str(default="", max_length=4000, description="属性说明"),
    "data_type": Str(default="string", enum=("string", "number", "datetime", "boolean")),
    "role": Str(default="", enum=("", "identifier", "dimension", "time"), description="属性在实体里的角色"),
    "column_id": Str(default="", description="绑定的物理列；为空表示还没有绑定"),
}, additional=False)
_MAPPING = Obj({
    "source_id": Str(), "table_id": Str(), "snapshot_id": Str(), "binding_generation": Int(),
    "identity_column_id": Str(description="实体的标识列"),
    "grain": Str(max_length=500, description="行粒度，例如「每行一张订单」"),
    "evidence": Str(max_length=2000, description="映射依据"),
}, additional=False)
_PAIR = Obj({"left": Str(required=True), "right": Str(required=True)}, additional=False)
_KNOWLEDGE_SCOPE = Obj({}, additional=True, nullable=True, description="知识的适用范围，形状随知识类型不同")
_KNOWLEDGE_PAYLOAD = Obj({}, additional=True, nullable=True, description="结构化内容，形状随知识类型不同")

_WORKBENCH_MUTATION = OneOf("action", {
    "remove-relation": Obj({
        "action": Str(required=True), "id": Str(required=True), "revision": Int(required=True, ge=0),
    }, additional=False),
    "remove-view": Obj({
        "action": Str(required=True), "id": Str(required=True), "revision": Int(required=True, ge=0),
    }, additional=False),
    "save-entity": Obj({
        "action": Str(required=True), "id": Str(required=True),
        "properties": Arr(_PROPERTY, required=True, max_length=200),
        "mapping": _MAPPING,
        "revision": Int(default=0, ge=0, description="上次读到的修订号；0 表示新建"),
        "mapping_status": Str(enum=("current", "unbound", "stale"), description="回显字段，保存时不使用"),
        "updated_at": Str(description="回显字段，保存时不使用"),
        "derived": Bool(description="回显字段，保存时不使用"),
    }, additional=False),
    "save-view": Obj({
        "action": Str(required=True),
        "id": Str(default="", description="视图编号；为空时由服务端按名称生成"),
        "name": Str(required=True, min_length=1, max_length=200),
        "members": Arr(Str(), required=True, min_length=1, max_length=2000, description="视图包含的知识"),
        "positions": Obj({}, additional=True, description="布局：知识编号到 {x, y} 坐标"),
        "revision": Int(default=0, ge=0),
        "unavailable_count": Int(ge=0, description="回显字段，保存时不使用"),
    }, additional=False),
    "save-relation": Obj({
        "action": Str(required=True),
        "id": Str(default="", description="关系编号；为空时由服务端生成"),
        "revision": Int(default=0, ge=0),
        "source": Str(required=True), "target": Str(required=True),
        "label": Str(required=True, min_length=1, max_length=120),
        "relation_type": Str(default="related", enum=tuple(actions.RELATION_TYPES),
                             description="关系类型；取值和两端允许的知识类型见工作台返回的 relation_types"),
        "cardinality": Str(default="", enum=("", "1:1", "1:N", "N:1", "N:N")),
        "evidence": Str(required=True, min_length=1, max_length=2000, description="关系依据"),
        "implementation": Obj({
            "pairs": Arr(_PAIR, description="两端实体的关联字段"),
            "evidence": Str(max_length=2000, description="字段关联依据"),
        }, additional=False, description="字段关联；只能配置在实体业务关系上，为空表示不配置"),
    }, additional=False),
    "create-knowledge": Obj({
        "action": Str(required=True),
        "kind": Str(required=True, enum=_KNOWLEDGE_KINDS, description="知识的类型；指标请在指标接口里新建"),
        "name": Str(required=True, min_length=1, max_length=200),
        "definition": Str(required=True, min_length=1, max_length=4000),
        "synonyms": Any_(description="别名字符串或字符串数组"),
        "evidence": Str(max_length=4000, description="来源依据"),
        "scope": _KNOWLEDGE_SCOPE, "payload": _KNOWLEDGE_PAYLOAD,
    }, additional=False),
    "save-definition": Obj({
        "action": Str(required=True), "id": Str(required=True),
        "name": Str(required=True, min_length=1, max_length=200),
        "definition": Str(required=True, min_length=1, max_length=4000),
        "synonyms": Any_(description="别名字符串或字符串数组"),
        "fingerprint": Str(description="术语当前的定义指纹；与库里的不一致时返回 409"),
        "revision": Int(ge=0, description="知识资产上次读到的修订号"),
        "evidence": Str(max_length=4000, description="来源依据"),
        "scope": _KNOWLEDGE_SCOPE, "payload": _KNOWLEDGE_PAYLOAD,
    }, additional=False),
    "revise-knowledge": Obj({"action": Str(required=True), "id": Str(required=True)}, additional=False),
    "enable-knowledge": Obj({"action": Str(required=True), "id": Str(required=True)}, additional=False),
}, description="本体工作台的一次保存操作，按 action 区分")

_ITEM = Obj({
    "id": Str(), "kind": Str(), "kind_label": Str(), "label": Str(), "description": Str(),
    "details": Obj({}, additional=True, description="随类型不同的补充信息：状态、适用范围、实体结构等"),
}, additional=False)
_TABLE = Obj({
    "id": Str(), "name": Str(), "label": Str(), "source_id": Str(), "source_name": Str(),
    "snapshot_id": Str(), "binding_generation": Int(),
    "sql_parts": Arr(Str(), description="表名按数据库、表拆开的各个部分"),
    "columns": Arr(Obj({
        "id": Str(), "name": Str(), "label": Str(), "data_type": Str(),
        "sensitive": Bool(description="敏感列：不返回采样值和画像"),
    }, additional=False)),
}, additional=False)
_CATALOG = Obj({
    "items": Arr(_ITEM, description="业务目录：术语、实体、指标和知识"),
    "edges": Arr(Obj({
        "id": Str(), "source": Str(), "target": Str(), "label": Str(), "basis": Str(),
        "revision": Int(), "cardinality": Str(), "relation_type": Str(), "usage": Str(),
        "editable": Bool(description="手动建立的关系可以编辑；由知识定义推导的关系只读"),
    }, additional=True)),
    "tables": Arr(_TABLE, description="当前快照里的物理表，与业务目录分开"),
    "views": Arr(Obj({
        "id": Str(), "name": Str(), "members": Arr(Str()),
        "positions": Obj({}, additional=True), "revision": Int(),
        "unavailable_count": Int(description="已经不在目录里的成员数量"),
    }, additional=False), description="保存的领域视图"),
    "sources": Arr(Obj({"id": Str(), "name": Str()}, additional=False)),
    "warnings": Arr(Str()),
    "workspace_id": Str(),
    "relation_types": Obj({}, additional=True, description="可选的关系类型及其适用两端"),
}, additional=False)
_MUTATION_RESULT = Obj({"id": Str(), "revision": Int()}, additional=True, description=(
    "随 action 不同：保存类操作返回保存后的条目（含 id、revision）或新建对象的 id"
))
_HISTORY_ITEM = Obj({
    "id": Str(description="修改记录的编号"), "asset_id": Str(description="被修改的知识"),
    "title": Str(description="知识当时的名称；已经不在目录里时为空"),
    "action": Str(description="做了什么，例如 entity_save、view_remove"),
    "at": Str(description="修改时间"), "revision": Int(nullable=True), "summary": Str(),
}, additional=False)
_HISTORY = Obj({
    "items": Arr(_HISTORY_ITEM, description="最近的修改记录，新的在前；一次最多 100 条"),
    "limit": Int(), "workspace_id": Str(),
}, additional=False)
_PREVIEW = Obj({
    "columns": Arr(Str(), description="返回的列：只取实体映射到的非敏感列，最多 20 列"),
    "rows": Arr(Any_(), description="来源数据的采样行，最多 10 行"),
    "data_scope": Obj({}, additional=True, description="读数边界给出的数据范围说明"),
    "truncated": Bool(), "source_id": Str(), "snapshot_id": Str(), "limit": Int(), "workspace_id": Str(),
}, additional=False)
_USAGE = Obj({
    "question": Str(),
    "route": Str(enum=("term_shortcut", "full_recall", "full_context"), description="这个问题走的召回路线"),
    "route_reasons": Arr(Str()),
    "shortcut": Obj({}, additional=True, nullable=True, description="术语捷径命中时的结论"),
    "warnings": Arr(Str()),
    "terms": Arr(Obj({}, additional=True), description="召回的术语"),
    "metrics": Arr(Obj({}, additional=True), description="召回的指标定义"),
    "rules": Arr(Obj({}, additional=True), description="召回的规则"),
    "knowledge": Arr(Obj({}, additional=True), description="召回的知识资料"),
    "entities": Arr(Any_(), description="召回的实体"), "relations": Arr(Any_(), description="召回的实体关系"),
    "tables": Arr(Obj({
        "table": Any_(), "source_id": Any_(), "snapshot_id": Any_(), "columns": Any_(),
    }, additional=False), description="召回的表及其列"),
    "executed_sql": Bool(description="恒为 false：检验召回不执行 SQL"),
    "answer_generated": Bool(description="恒为 false：检验召回不生成答案"),
    "workspace_id": Str(),
}, additional=False)

_RUN = Obj({
    "run_id": Str(), "operation_id": Str(nullable=True), "source_id": Str(), "trigger_type": Str(),
    "status": Str(description="queued、running、staged、published 或 failed"),
    "scope_json": Str(nullable=True), "collector_version": Str(nullable=True),
    "rule_version": Str(nullable=True), "base_snapshot_id": Str(nullable=True),
    "current_snapshot_id": Str(nullable=True), "semantica_stage_id": Str(nullable=True),
    "semantica_version": Str(nullable=True), "started_at": Str(), "finished_at": Str(nullable=True),
    "error_json": Str(nullable=True, description="诊断信息（JSON 文本）：成功时是采集范围和各通道的状态，失败时是原因"),
    "created_at": Str(),
    "diagnostics": Obj({}, additional=True, description="error_json 解析后的内容"),
    "workspace_id": Str(),
}, additional=False)
_RUN_PAGE = Obj({
    "items": Arr(_RUN),
    "next_page_token": Str(),
    "total": Int(description="符合筛选条件的采集记录数；最多统计到最近 200 条"),
    "truncated": Bool(description="为 true 表示只覆盖到最近 200 条，可能还有更早的采集记录没有列出"),
    "workspace_id": Str(),
}, additional=False)
_JOIN = Obj({
    "join_node_id": Str(), "left_column_id": Str(), "right_column_id": Str(),
    "left_table_id": Str(), "right_table_id": Str(), "cardinality": Str(), "confidence": Num(),
    "source": Arr(Str()), "level": Str(), "status": Str(),
    "usable_for_generation": Bool(description="已人工确认且置信度达标，可用于生成关联"),
}, additional=False)


# ---------------------------------------------------------------------------
# 本体工作台
# ---------------------------------------------------------------------------


@route(
    "GET", "/v1/workspaces/{workspace_id}/semantic/workbench", operation_id="getSemanticWorkbench",
    summary="读取本体工作台：业务目录、实体结构与物理映射、业务关系和领域视图",
    tags=(TAG,), scope="workspace", capability=CAP_READ, response=_CATALOG,
    description="只读元库和已发布的快照，不执行业务 SQL，不调用模型。连接信息和敏感字段不会返回。",
    legacy=("GET /api/dataagent/semantic/workbench",),
)
def get_workbench(req: V1Request) -> dict:
    """读取当前工作空间的本体工作台。"""
    return _call(read_workbench)


@route(
    "PATCH", "/v1/workspaces/{workspace_id}/semantic/workbench", operation_id="updateSemanticWorkbench",
    summary="修改本体工作台：保存实体、视图、关系，新建、修订或启用知识，移除视图或手动关系",
    tags=(TAG,), scope="workspace", capability=CAP_EDIT, side_effects=True,
    body=_WORKBENCH_MUTATION, response=_MUTATION_RESULT,
    errors=("REVISION_CONFLICT",),
    description=(
        "请求体按 `action` 区分操作，每个操作接受的字段不同，没有列出的字段返回 422。保存类操作带修订号"
        "或定义指纹，别人已经改过时返回 `409 REVISION_CONFLICT`，不会覆盖对方的修改。"
        "只读的操作不在这里：修改历史、来源数据预览和检验召回各自是 `workbench:history`、`workbench:preview` "
        "和 `workbench:inspect-usage`，只要读取能力。"
    ),
    legacy=("POST /api/dataagent/semantic/workbench",),
)
def update_workbench(req: V1Request) -> dict:
    """执行一次工作台保存操作；返回值里的连接信息和敏感字段会被去掉。"""
    return sanitize(_call(mutate_workbench, dict(req.body)))


@route(
    "GET", "/v1/workspaces/{workspace_id}/semantic/workbench:history", operation_id="readSemanticWorkbenchHistory",
    summary="读取本体工作台的修改历史",
    tags=(TAG,), scope="workspace", capability=CAP_READ, response=_HISTORY,
    query={"id": Str(default="", description="某一条知识的编号；不传表示整个工作空间")},
    description=(
        "只读元库，返回最近 100 条修改记录，新的在前；不包含凭据和操作者的内部流程。"
        "整份历史里每条关系的变化只出现一次。"
    ),
    legacy=("POST /api/dataagent/semantic/workbench",),
)
def workbench_history(req: V1Request) -> dict:
    """读取整个工作空间或某一条知识的修改历史。"""
    catalog = _call(read_workbench)
    return sanitize(_call(actions.history, req.params["id"], catalog))


@route(
    "GET", "/v1/workspaces/{workspace_id}/semantic/workbench:preview", operation_id="previewSemanticWorkbenchItem",
    summary="预览一个实体映射到的来源数据：最多 10 行、最多 20 个非敏感列",
    tags=(TAG,), scope="workspace", capability=CAP_READ, response=_PREVIEW,
    query={"id": Str(required=True, description="实体的知识编号")},
    description=(
        "按实体已经保存并核对过的来源映射读取：只选非敏感的已映射列，服务端自己拼查询，不接受调用方的 SQL。"
        "读取前后都会核对来源没有变化。读取工作台本身不会触发预览。"
    ),
    legacy=("POST /api/dataagent/semantic/workbench",),
)
def workbench_preview(req: V1Request) -> dict:
    """按实体已保存的映射预览来源数据；返回值里的连接信息会被去掉。"""
    catalog = _call(read_workbench)
    return sanitize(_call(actions.preview, req.params["id"], catalog))


@route(
    "POST", "/v1/workspaces/{workspace_id}/semantic/workbench:inspect-usage",
    operation_id="inspectSemanticWorkbenchUsage", summary="用一个问题检验召回：会用到哪些术语、指标、规则和表",
    tags=(TAG,), scope="workspace", capability=CAP_READ, response=_USAGE,
    body=Obj({
        "question": Str(required=True, min_length=1, max_length=2000, description="用来检验召回的验证问题"),
        "source_ids": Arr(Str(), description="只在这些数据源范围内检索；不传表示整个工作空间"),
    }, additional=False),
    description=(
        "按这个问题实际跑一遍上下文召回，把结果给出来看；不执行业务 SQL，也不调用回答模型，所以用 POST "
        "但没有副作用，不需要幂等键。"
    ),
    legacy=("POST /api/dataagent/semantic/workbench",),
)
def workbench_inspect_usage(req: V1Request) -> dict:
    """按验证问题跑一遍召回，返回召回到的内容；返回值里的连接信息会被去掉。"""
    catalog = _call(read_workbench)
    return sanitize(_call(actions.inspect_usage, dict(req.body), catalog))


# ---------------------------------------------------------------------------
# 语义浏览、召回和字段资料
# ---------------------------------------------------------------------------


@route(
    "GET", "/v1/workspaces/{workspace_id}/semantic/browse", operation_id="browseSemantic",
    summary="浏览已发布的语义对象：图、文档、表、字段、字段画像和维值",
    tags=(TAG,), scope="workspace", capability=CAP_READ, listed=True, page_size=(12, 60),
    query={
        "view": Str(default="graph", enum=_VIEWS,
                    description="浏览视图；profile 只返回一个字段的资料，不分页"),
        "source_id": Str(default="", description="只看这个数据源；不传表示工作空间里的全部数据源"),
        "q": Str(default="", description="按名称或说明过滤"),
        "kind": Str(default="", description="按对象类型过滤"),
        "focus": Str(default="", description="图视图下聚焦的知识编号：返回它和相邻的全部节点，不分页"),
        "field_id": Str(default="", description="字段编号；profile 和 values 视图必填"),
        "sort": Str(default="updated", enum=("updated", "name")),
        "table_id": Str(default="", description="表编号；history-sql 和 table-profile 视图必填"),
    },
    response=Obj({
        "items": Arr(Obj({}, additional=True), description="当前页的元素，形状随 view 不同"),
        "next_page_token": Str(),
        "total": Int(description="符合筛选条件的元素总数"),
        "page": Int(description="当前页码，从 1 起；由 page_token 换算而来"),
        "page_size": Int(description="每页条数"),
        "sources": Arr(Obj({"id": Str(), "name": Str()}, additional=False)),
        "warnings": Arr(Str()),
    }, additional=True, description="graph 视图带 edges，聚焦时另带 neighborhood_total；table-profile 视图带 table 和 overview"),
    errors=("SOURCE_NOT_FOUND",),
    legacy=("GET /api/dataagent/semantic/browse",),
)
def browse_semantic(req: V1Request) -> dict:
    """按视图浏览已发布的语义对象；游标换算成业务层使用的页码。"""
    params, pager = req.params, req.pager
    page = pager.offset // pager.page_size + 1
    result = _call(
        browse, params["view"], source_id=params["source_id"], query=params["q"], kind=params["kind"],
        page=page, page_size=pager.page_size, focus=params["focus"], field_id=params["field_id"],
        sort=params["sort"], table_id=params["table_id"],
    )
    data = {key: item for key, item in result.items() if key not in {"page", "page_size"}}
    data["items"] = list(result.get("items") or [])
    total = result.get("total")
    # 聚焦时相邻节点一次返回完；其余视图按「请求的页码 × 每页条数」判断还有没有下一页
    more = "neighborhood_total" not in result and isinstance(total, int) and page * pager.page_size < total
    data.update(next_page_token=pager.token_for(pager.offset + pager.page_size) if more else "",
                page=page, page_size=pager.page_size)
    return data


@route(
    "POST", "/v1/workspaces/{workspace_id}/semantic/field-context", operation_id="readSemanticFieldContext",
    summary="读取选定字段的资料：已发布的画像、维值和语义版本",
    tags=(TAG,), scope="workspace", capability=CAP_READ,
    body=Obj({
        "source_id": Str(required=True),
        "tables": Arr(Obj({
            "table": Str(required=True, description="表名；同名表有歧义时带上数据库前缀"),
            "columns": Arr(Str(), required=True, description="要读取资料的列名"),
        }, additional=False), required=True, max_length=10),
    }, additional=False),
    response=Obj({
        "source_id": Str(), "source_type": Str(),
        "semantic_versions": Obj({"snapshots": Arr(Obj({}, additional=True))}, additional=True),
        "packs": Obj({"schema_tables": Arr(Obj({}, additional=True))}, additional=True),
        "warnings": Arr(Str(), description="数据源还没有已发布快照时带 field_profiles_missing_snapshot"),
        "workspace_id": Str(),
    }, additional=False),
    errors=("SOURCE_NOT_FOUND",),
    description="只读已经发布的画像，不做业务查询、采样或重新采集，所以用 POST 但没有副作用。",
    legacy=("POST /api/dataagent/semantic/field-context",),
)
def field_context(req: V1Request) -> dict:
    """读取若干表里选定字段的已发布资料。"""
    return _call(service.field_context, dict(req.body))


@route(
    "GET", "/v1/workspaces/{workspace_id}/semantic/value-matches", operation_id="matchSemanticValues",
    summary="在数据源的维值字典里找出问题中出现的取值",
    tags=(TAG,), scope="workspace", capability=CAP_READ,
    query={
        "source_id": Str(required=True),
        "q": Str(required=True, description="要匹配的问题或文本"),
        "limit": Int(default=20, ge=1, description="最多返回的取值数；超过 50 时按 50 处理"),
    },
    response=Obj({
        "source_id": Str(),
        "values": Arr(Obj({
            "value": Str(), "table": Str(), "column": Str(),
            "match_type": Str(description="exact 表示原样出现"),
        }, additional=False)),
        "ambiguous": Arr(Obj({"value": Str(), "columns": Arr(Str())}, additional=False),
                         description="同一个取值出现在多张表或多个列里"),
        "warnings": Arr(Str()), "workspace_id": Str(),
    }, additional=False),
    errors=("SOURCE_NOT_FOUND",),
    legacy=("GET /api/dataagent/semantic/value-matches",),
)
def value_matches(req: V1Request) -> dict:
    """在维值字典里匹配取值；按相似度取前若干个，不是分页列表。"""
    params = req.params
    return _call(service.value_matches, params["source_id"], params["q"], params["limit"])


@route(
    "GET", "/v1/workspaces/{workspace_id}/semantic/vector-recall", operation_id="recallSemanticVectors",
    summary="按意思召回与问题相近的表和字段（向量通道）",
    tags=(TAG,), scope="workspace", capability=CAP_READ,
    query={
        "source_id": Str(required=True),
        "q": Str(required=True, description="用来召回的问题"),
        "limit": Int(default=20, ge=1, description="最多返回的表数"),
    },
    response=Obj({
        "tables": Arr(Obj({}, additional=True), description="召回的表及其得分"),
        "query_vectors": Arr(Str(), description="实际使用的查询向量原文"),
        "warnings": Arr(Str(), description="通道关闭或索引为空时说明原因；这时 tables 为空不表示没有相似的表"),
        "workspace_id": Str(),
    }, additional=False),
    errors=("SOURCE_NOT_FOUND",),
    legacy=("GET /api/dataagent/semantic/vector-recall",),
)
def vector_recall(req: V1Request) -> dict:
    """按向量召回相近的表；按得分取前若干个，不是分页列表。"""
    params = req.params
    return _call(service.vector_recall, params["source_id"], params["q"], params["limit"])


# ---------------------------------------------------------------------------
# 结构采集任务
# ---------------------------------------------------------------------------


@route(
    "GET", "/v1/workspaces/{workspace_id}/semantic/runs", operation_id="listSemanticRuns",
    summary="列出结构采集任务", tags=(TAG,), scope="workspace", capability=CAP_READ,
    listed=True, page_size=(50, _RUN_WINDOW), response=_RUN_PAGE,
    query={"source_id": Str(default="", description="只看这个数据源的采集任务")},
    description="按创建时间从新到旧列出，最多列出最近 200 条。",
    legacy=("GET /api/dataagent/semantic/runs",),
)
def list_runs(req: V1Request) -> dict:
    """分页列出最近的采集任务；超出最近 200 条的部分用 ``truncated`` 标明。"""
    source_id = req.params["source_id"] or None
    rows = sanitize(_call(service.list_runs, source_id, _RUN_WINDOW))
    page = paginate(rows, req.pager)
    # 存储层一次最多给 200 条：窗口读满了就不知道后面还有没有，读到窗口最后一页时如实说明
    if len(rows) >= _RUN_WINDOW and req.pager.offset + req.pager.page_size >= _RUN_WINDOW:
        page["truncated"] = True
    return page


@route(
    "POST", "/v1/workspaces/{workspace_id}/semantic/runs", operation_id="startSemanticRun",
    summary="发起一次结构采集：读取数据源的物理结构，比较变化，发布快照并传播影响",
    tags=(TAG,), scope="workspace", capability=CAP_COLLECT, side_effects=True, success_status=202,
    also_returns=(200,),
    body=Obj({
        "source_id": Str(required=True),
        "trigger_type": Str(default="manual", max_length=64, description="触发方式，例如 manual、binding"),
        "schemas": Arr(Str(), default=[], max_length=3, description="只采集这些 schema；最多 3 个，不传表示全部"),
        "include_profile": Bool(default=True, description="是否采集字段画像"),
        "profile_max_columns_per_table": Int(default=20, ge=0, le=100),
        "profile_top_k": Int(default=10, ge=0, le=50),
        "profile_sample_rows": Int(default=10000, ge=100, le=100000),
        "run_id": Str(default="", description="调用方指定的任务编号；为空时由服务端生成"),
        "synchronous": Bool(default=False, description=(
            "为 true 时当场执行，执行完才返回（200）；默认转后台执行，立即返回 202"
        )),
    }, additional=False),
    response=_RUN,
    errors=("SOURCE_NOT_FOUND", "VALIDATION_FAILED"),
    description=(
        "默认转后台执行，立即返回 202，用读取接口轮询状态。`synchronous` 为 true 时当场执行，执行完返回 200，"
        "任务是否成功看返回的 status。同一个数据源同一时间只能有一个采集任务在运行：已经有人在采集时"
        "返回正在运行的那个任务（202）。采集、比较、发布和影响传播在同一个元库事务里完成，失败时整体回滚，"
        "不影响上一次发布的快照。"
    ),
    legacy=("POST /api/dataagent/semantic/runs",),
)
def start_run(req: V1Request) -> dict:
    """发起一次结构采集；返回新建的（或同一数据源正在运行的）任务。"""
    body = dict(req.body)
    synchronous = bool(body.pop("synchronous"))
    run = sanitize(_call(service.start_run, body, synchronous=synchronous))
    # 同步采集当场执行完才返回 200；转后台的，或者撞上同一数据源正在运行的任务的，仍是 202
    if synchronous and run.get("status") in _RUN_FINISHED:
        req.response_status = 200
    return run


@route(
    "GET", "/v1/workspaces/{workspace_id}/semantic/runs/{run_id}", operation_id="getSemanticRun",
    summary="读取一个结构采集任务", tags=(TAG,), scope="workspace", capability=CAP_READ,
    response=Obj({"run": _RUN, "workspace_id": Str()}, additional=False),
    legacy=("GET /api/dataagent/semantic/runs/{id}",),
)
def get_run(req: V1Request) -> dict:
    """读取一个采集任务；不存在时返回 404。"""
    run = _call(service.get_run, req.path_params["run_id"])
    if run is None:
        raise ApiError(NOT_FOUND.code, "结构采集任务不存在")
    return {"run": sanitize(run)}


# ---------------------------------------------------------------------------
# 表之间的关联
# ---------------------------------------------------------------------------


@route(
    "GET", "/v1/workspaces/{workspace_id}/semantic/joins", operation_id="listSemanticJoins",
    summary="列出数据源最新已发布快照里的表关联（含人工确认的结果；Release 固定版本或实时）",
    tags=(TAG,), scope="workspace", capability=CAP_READ, listed=True, page_size=(100, 500),
    release="optional",
    query={
        "release_id": Str(default="", description="固定读取的语义版本；人工确认状态取发布时内容；缺省时确认状态读实时（个人实例默认活读）"),
        "source_id": Str(required=True),
        "status": Str(default=None, nullable=True, enum=("verified", "candidate"),
                      description="verified 人工确认过；candidate 待确认。不传表示全部"),
        "level": Str(default=None, nullable=True, enum=("declared", "lineage", "inferred"),
                     description="关联的证据等级。不传表示全部"),
    },
    response=Obj({
        "items": Arr(_JOIN), "next_page_token": Str(),
        "total": Int(description="符合筛选条件的关联数"),
        "snapshot_id": Str(nullable=True, description="关联所属的快照；数据源还没有已发布快照时为 null"),
        "workspace_id": Str(),
        "release_id": Str(),
    }, additional=False),
    errors=("RELEASE_REQUIRED_STRICT", "OBJECT_STORAGE_UNAVAILABLE"),
    legacy=("GET /api/dataagent/semantic/joins",),
)
def list_joins(req: V1Request) -> dict:
    """分页列出表关联（边来自当前快照；release_id 在场时确认状态固定在 Release，缺省读实时）。"""
    params = req.params
    source_id = params["source_id"]
    with release_context.pinned(req.release_id, workspace_id=req.workspace_id):
        result = _call(service.list_joins, source_id, status=params["status"], level=params["level"])
    page = paginate(result["joins"], req.pager, snapshot_id=result["snapshot_id"])
    page["release_id"] = req.release_id
    return page


@route(
    "POST", "/v1/workspaces/{workspace_id}/semantic/joins/{join_node_id}:confirm",
    operation_id="confirmSemanticJoin", summary="人工确认或否定一条表关联",
    tags=(TAG,), scope="workspace", capability=CAP_CURATE, side_effects=True,
    body=Obj({
        "source_id": Str(required=True),
        "status": Str(required=True, enum=("verified", "rejected")),
        "confirmed_by": Str(default="", max_length=200, description="确认人标识"),
        "note": Str(default="", max_length=4000, description="备注"),
    }, additional=False),
    response=Obj({"join": Obj({}, additional=True), "existed_in_snapshot": Bool(), "workspace_id": Str()},
                 additional=False),
    errors=("VALIDATION_FAILED",),
    description=(
        "快照不可变：确认结果单独保存，读取时与快照合并生效；同一条关联重复确认以后一次为准。"
        "关联不在该数据源最新已发布的快照里时返回 422。"
    ),
    legacy=("POST /api/dataagent/semantic/joins/confirm",),
)
def confirm_join(req: V1Request) -> dict:
    """确认或否定一条表关联；关联编号在地址里，其余信息在请求体里。"""
    body = dict(req.body)
    return _call(
        service.confirm_join, req.path_params["join_node_id"], body["source_id"], body["status"],
        body["confirmed_by"], body["note"],
    )
