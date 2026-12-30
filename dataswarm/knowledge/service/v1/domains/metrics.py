# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""/v1 的指标接口：指标语义层的定义、修订、发布批次、术语绑定、查询和追溯。

指标的定义、修订和发布批次保存在元数据库里。这里的接口只做编排和翻译，业务仍在 ``engine/metrics/``
的各个模块里：定义和修订走 ``versioning``，查询规格（QuerySpec）由 ``service`` 确定性地编译成 SQL，
经过只读、对象范围、口径三项校验后执行，或者只编译不执行。

这里的 ``releases`` 是**指标发布批次**：一批修订发布之后形成的版本。它和后续阶段的 Ontology Release
不是同一个概念，按存量能力原样迁移，响应字段不改名；和版本绑定、固定版本有关的接口留到那个阶段。
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from ....engine.datasource.access import resolve_source
from ....engine.metrics import semantic_link, service, store, versioning
from ....engine.metrics.errors import MetricError, QueryPlanError
from ....engine.metrics.model import DEFAULT_LIMIT, MAX_LIMIT, QuerySpec
from ..errors import VALIDATION_FAILED, ApiError, define
from ..mapping import translated
from ..paging import offset_page, paginate
from ..request import V1Request
from ..router import route
from ..schema import Any_, Arr, Bool, Field, Int, Obj, Str

TAG = "metrics"
CAP_READ = "metrics:read"
CAP_WRITE = "metrics:write"
CAP_PUBLISH = "metrics:publish"

_ROOT = "/v1/workspaces/{workspace_id}/metrics"
_LEGACY = "/api/dataagent/metrics/v2"

# 指标模块的稳定错误码。旧接口把 503 类之外的失败一律记成 400；这里按失败的性质分开：调用方改一改
# 请求就能解决的是 422，要找的东西不存在是 404，当前状态不允许是 409。指标模块自己带的 ``retryable``
# 是给修正环节看的（改了规格再试），不是「原样重试」，所以这里不透传，一律按登记的来。
OSSIE_SCHEMA_INVALID = define("OSSIE_SCHEMA_INVALID", 422, "Ossie 模型文件不符合约定的格式")
DEFINITION_INVALID = define("DEFINITION_INVALID", 422, "指标定义、修订或绑定不合法")
METRIC_NOT_FOUND = define("METRIC_NOT_FOUND", 404, "指标、修订、查询记录或业务映射不存在")
BINDING_UNBOUND = define("BINDING_UNBOUND", 422, "指标的修订没有可用的物理绑定")
PROJECTION_REQUIRED = define("PROJECTION_REQUIRED", 409, "还没有已发布的指标批次，先发布再做这个操作")
PROJECTION_STALE = define("PROJECTION_STALE", 409, "当前生效的是旧发布批次留下的投影")
PROJECTION_REF_INCOMPLETE = define("PROJECTION_REF_INCOMPLETE", 409, "发布批次的投影引用不完整")
PROJECTION_CONFLICT = define("PROJECTION_CONFLICT", 503, "并发的发布互相冲突，可以重试", retryable=True)
SEMANTICA_DISABLED = define("SEMANTICA_DISABLED", 503, "语义图服务没有启用，这个部署用不了依赖它的操作")
SEMANTICA_UNAVAILABLE = define("SEMANTICA_UNAVAILABLE", 503, "语义层暂时不可用，可以重试", retryable=True)
SEMANTIC_CONTEXT_EMPTY = define("SEMANTIC_CONTEXT_EMPTY", 400, "检索不到可用的语义上下文")
CAPABILITY_UNAVAILABLE = define("CAPABILITY_UNAVAILABLE", 400, "当前部署不支持这项能力")
QUERY_PLAN_INVALID = define("QUERY_PLAN_INVALID", 422, "查询规格不合法")
SQL_VALIDATION_FAILED = define("SQL_VALIDATION_FAILED", 422, "生成的 SQL 没有通过只读、对象范围或口径校验")
PERMISSION_DENIED = define("PERMISSION_DENIED", 403, "查询涉及的数据源不在这个工作空间的授权范围内")
SCHEMA_CHANGED = define("SCHEMA_CHANGED", 409, "指标绑定的表列和数据源当前的结构对不上")
LLM_UNAVAILABLE = define("LLM_UNAVAILABLE", 503, "模型服务暂时不可用，可以重试", retryable=True)
TRANSIENT = define("TRANSIENT", 503, "暂时性故障，可以重试", retryable=True)
METRIC_ERROR = define("METRIC_ERROR", 400, "指标处理失败")

#: 召回最多返回这么多候选；再多的按上限处理
_RECALL_LIMIT = 10
#: 查询追溯最多读取最近这么多条记录；再多的按上限处理
_QUERY_LOG_WINDOW = 500
#: Ossie 模型原文整份放在请求体里，上限比默认的 1 MiB 放宽到 8 MiB
_IMPORT_MAX_BYTES = 8 * 1024 * 1024
#: 指标列表可以排序的列（和存储层的白名单一致）
_SORT_COLUMNS = ("metric_key", "name", "updated_at", "revision_count")
#: 这一套部署固定具备和不具备的语义层能力
_CAPABILITIES = {"named_graphs": True, "sparql": False, "rdf_import": False, "shacl": False,
                 "provenance": False, "multi_instance": True}

_DEFINITION_ERRORS = ("DEFINITION_INVALID", "QUERY_PLAN_INVALID", "SOURCE_NOT_FOUND", "SOURCE_DISABLED")


@contextmanager
def _translated() -> Iterator[None]:
    """调用指标模块，把它抛出的失败翻译成稳定错误。

    Yields:
        无；写成 ``with _translated(): 业务调用``。

    Raises:
        ApiError: 指标模块抛出的 :class:`MetricError` 自带错误码，按登记的状态码成为响应的
            ``error.code``，它的说明原样给调用方；数据源和工作空间上下文的失败由 ``translated`` 翻译。
    """
    try:
        with translated():
            yield
    except MetricError as exc:
        raise ApiError(exc.code, exc.detail) from exc


def _required(text: str, name: str) -> str:
    """Return ``text`` without the blanks around it; a blank value is rejected.

    Args:
        text: A required string field the caller sent.
        name: The field's name, for the error message.

    Returns:
        The trimmed text.

    Raises:
        ApiError: ``VALIDATION_FAILED`` when ``text`` is empty or only blanks.
    """
    text = text.strip()
    if not text:
        raise ApiError(VALIDATION_FAILED.code, f"{name} 必填")
    return text


# ---------------------------------------------------------------------------
# 请求体和响应的形状
# ---------------------------------------------------------------------------

_STRINGS = Arr(Str())
_STRING_MAP = Obj({}, additional=True, description="字符串到字符串的映射")
#: 形状随内容变化的对象：口径定义、表结构子图、数据范围说明
_ANY_MAP = Obj({}, additional=True)


# 修订的口径字段。新建指标时可以直接写在请求体里，也可以放在 revision 对象里。多数字段没有缺省值：
# 「没给」和「给了空值」在业务层是两回事（没给的沿用上一个修订），所以这里不能替它补缺省值。
_REVISION_FIELDS: dict[str, Field] = {
    "metric_type": Str(description="atomic、derived 或 ratio"),
    "expression": Str(description="口径表达式，例如 SUM(orders.amount_cny)"),
    "expression_dialect": Str(description="表达式使用的 SQL 方言；不传时沿用上一个修订的，再没有就用 ANSI_SQL"),
    "unit": Str(description="计量单位"),
    "display_name": Str(description="展示名；不传时用指标的名称"),
    "name": Str(description="展示名的另一种写法"),
    "synonyms": _STRINGS,
    "datatype": Str(description="结果的数据类型；不传时沿用上一个修订"),
    "time_dimension": Str(description="时间字段，例如 orders.paid_at"),
    "allowed_dimensions": _STRINGS,
    "time_grains": _STRINGS,
    "dependencies": _STRINGS,
    "zero_denominator": Str(description="ratio 指标分母为零时的取值：空、null 或 zero；不传时沿用上一个修订"),
    "fixed_filters": Arr(_ANY_MAP, description="口径里固定的过滤条件；不传时沿用上一个修订"),
    "additivity": Obj({}, additional=True, description="各个维度的可加性标记；不传时沿用上一个修订"),
    "timezone": Str(description="时区；不传时沿用上一个修订"),
    "calendar": Str(description="日历；不传时沿用上一个修订"),
    "subject_iri": Str(description="指标度量的业务概念；不传时沿用上一个修订"),
}
_BINDING_FIELDS: dict[str, Field] = {
    "binding_id": Str(), "datasource_alias": Str(), "datasource_ref": Str(), "source_table": Str(),
    "column_map": _STRING_MAP,
    "verify_status": Str(description="verified、unbound 或 failed"),
    "verify_detail": Str(description="校验结论；通过时为空"),
}
#: 新建指标或修订时给的物理绑定：datasource_alias 和 source_table 要同时给
_BINDING = Obj({
    "datasource_alias": Str(description="已登记数据源的编号或名称"),
    "source_table": Str(description="物理表名"),
    "column_map": _STRING_MAP,
}, additional=False, description="逻辑列名到物理列名的映射；不传时按同名列映射")
_SOURCE_FIELDS: dict[str, Field] = {
    "source_id": Str(description="已登记数据源的编号，用来确定目标 SQL 方言；不给 target_db_type 时要给"),
    "target_db_type": Str(description="目标业务库类型，直接指定 SQL 方言"),
    "datasource_alias": Str(description="已登记数据源的编号或名称，作用同 source_id"),
}

_CREATE_BODY = Obj({
    **_REVISION_FIELDS, **_SOURCE_FIELDS,
    "metric_key": Str(required=True, description="指标的稳定编号，例如 commerce.gmv"),
    "name": Str(required=True, description="指标名称；修订没有另给展示名时也作为修订的展示名"),
    "description": Str(default="", description="业务说明"),
    "owner": Str(default="", description="负责人"),
    "revision": Obj(_REVISION_FIELDS, additional=False,
                    description="第一个修订的口径；也可以把这些字段直接写在请求体里"),
    "binding": _BINDING,
}, additional=False)
_REVISION_BODY = Obj({**_REVISION_FIELDS, "binding": _BINDING, **_SOURCE_FIELDS}, additional=False)

_TIME = Obj({
    "dimension": Str(description="时间字段，例如 orders.paid_at"),
    "start": Str(description="起始时间（含）"),
    "end_exclusive": Str(description="结束时间（不含）"),
    "end": Str(description="结束时间的另一种写法，和 end_exclusive 等效"),
    "grain": Str(description="时间粒度：day、week、month、year"),
    "timezone": Str(),
}, additional=False, nullable=True, description="查询的时间范围；不传表示不限时间")
_QUERY_BODY = Obj({
    "release_id": Str(default="", description="固定读取的语义版本（Release）；缺省时实时读当前生效的指标发布批次（个人实例默认活读；企业实例 DATASWARM_REQUIRE_RELEASE 拒绝无版本请求）"),
    "metrics": Arr(Str(), required=True, description="要查询的指标编号，至少一个"),
    "group_by": Arr(Str(), default=(), description="分组字段，必须是指标允许的维度"),
    "filters": Arr(Obj({
        "field": Str(description="过滤字段，必须是指标允许的维度"),
        "op": Str(description="比较符，默认 ="),
        "value": Any_(nullable=True, description="比较值"),
    }, additional=False), default=(), description="过滤条件"),
    "time": _TIME,
    "release": Str(default="active", description="指标发布批次的编号；active 表示当前生效的批次"),
    "limit": Int(default=DEFAULT_LIMIT, description=f"返回行数的上限，默认 {DEFAULT_LIMIT}，最大 {MAX_LIMIT}"),
    "order_by": Arr(Obj({"field": Str(), "direction": Str(description="asc 或 desc，默认 desc")}, additional=False),
                    default=(), description="排序"),
    "top_n": Int(nullable=True, description=f"按 order_by 取前几行，范围 1~{MAX_LIMIT}；必须同时给 order_by"),
    "compile_only": Bool(default=False, description="为 true 时只编译出 SQL，不执行"),
    "session_id": Str(default="", description="会话编号，只用于追溯"),
    "source_id": Str(default="", description="在哪个已登记数据源上执行、取表结构和方言；服务端执行时必须给"),
}, additional=False)

_BINDING_PAYLOAD = Obj(_BINDING_FIELDS, additional=False)
_OUTDATED_DETAIL = Obj({"event_id": Str(), "source_id": Str(), "reason": Str(), "created_at": Str()}, additional=False)
_REVISION_PROPERTIES: dict[str, Field] = {
    "revision_id": Str(), "revision_no": Int(description="版本号，从 1 起"),
    "metric_type": Str(description="atomic、derived 或 ratio"), "unit": Str(), "display_name": Str(),
    "status": Str(description="candidate、published、outdated 或 retired"),
    "definition_ref": Str(description="口径的引用名"), "definition_hash": Str(description="口径内容哈希的前 16 位"),
    "synonyms": _STRINGS, "time_dimension": Str(), "allowed_dimensions": _STRINGS, "time_grains": _STRINGS,
    "dependencies": _STRINGS, "zero_denominator": Str(),
    "unparsed_reason": Str(nullable=True, description="口径表达式没解析出来的原因；解析出来时为 null"),
    "outdated_details": Arr(_OUTDATED_DETAIL, description="修订过时的原因；没有过时时为空"),
}
_REVISION = Obj(_REVISION_PROPERTIES, additional=False)
#: 手动新建指标或修订之后的修订：多带表达式的解析结果和物理绑定
_MANUAL_REVISION = Obj({
    **_REVISION_PROPERTIES, "expression_sql": Str(), "expression_dialect": Str(),
    "parsed_operator": Str(description="表达式的聚合算子，例如 sum；没解析出来时为空"),
    "parsed_fields": _STRINGS, "binding": Obj(_BINDING_FIELDS, additional=False, nullable=True),
}, additional=False)
_REVISION_DETAIL = Obj({
    **_REVISION_PROPERTIES, "expression_sql": Str(), "expression_dialect": Str(),
    "bindings": Arr(_BINDING_PAYLOAD),
    "candidate_maps": Arr(Obj({
        "mapping_id": Str(), "relation_type": Str(), "target_ref": Str(), "evidence": Str(),
    }, additional=False), description="还没确认的业务映射；确认时用 mapping_id"),
}, additional=False)
_METRIC_DEF = Obj({
    "metric_id": Str(), "workspace_id": Str(), "metric_key": Str(), "name": Str(), "description": Str(),
    "owner": Str(), "status": Str(description="draft 或 archived"),
    "current_revision_id": Str(nullable=True, description="当前修订的编号；一个修订都没有时为 null"),
    "created_at": Str(), "updated_at": Str(),
}, additional=False)
_METRIC = Obj({
    "metric_id": Str(), "metric_key": Str(), "name": Str(), "description": Str(), "owner": Str(),
    "status": Str(description="draft 或 archived"),
    "current_revision": Obj(_REVISION_PROPERTIES, additional=False, nullable=True,
                            description="当前修订的摘要；一个修订都没有时为 null"),
    "latest_revision": Obj(_REVISION_PROPERTIES, additional=False, nullable=True,
                           description="最新一版修订的摘要，可能还没发布；一个修订都没有时为 null"),
    "revision_count": Int(), "has_published": Bool(description="当前修订已发布且没过时：只有这样才能用它取数"),
    "updated_at": Str(),
}, additional=False)
_METRIC_PAGE = Obj({
    "items": Arr(_METRIC), "next_page_token": Str(), "total": Int(description="符合筛选条件的指标数"),
    "status_counts": Obj({"published": Int(), "draft": Int(), "outdated": Int()}, additional=False,
                         description="整个工作空间的指标状态计数，不受筛选影响"),
    "workspace_id": Str(),
}, additional=False)
_RELEASE = Obj({
    "release_id": Str(), "workspace_id": Str(), "label": Str(description="发布说明"),
    "status": Str(description="published、draft、failed 或 revoked"), "revision_ids": _STRINGS,
    "manifest": _ANY_MAP, "checksum": Str(),
    "projection_graph": Str(description="投影到的语义图；没有投影时为空"),
    "projection_status": Str(description="pending、published、skipped 或 failed"),
    "error_code": Str(), "error_message": Str(), "projected_at": Str(),
    "published_at": Str(), "published_by": Str(), "created_at": Str(),
}, additional=False)
_RELEASE_PAGE = Obj({
    "items": Obj({
        **_RELEASE.properties,
        "effective_member_count": Int(description="批次里仍在生效的修订数"),
        "outdated_member_count": Int(description="批次里已经过时的修订数"),
        "availability_status": Str(description="current 或 partially_outdated"),
    }, additional=False),
    "next_page_token": Str(), "total": Int(), "workspace_id": Str(),
}, additional=False)
_CONCEPT_MAPPING = Obj({
    "mapping_id": Str(), "workspace_id": Str(), "revision_id": Str(), "relation_type": Str(),
    "target_ref": Str(description="指向的对象：术语编号、概念或依赖指标的编号"),
    "status": Str(description="candidate、confirmed 或 rejected"), "evidence": Str(description="映射的依据"),
    "confirmed_by": Str(), "confirmed_at": Str(), "created_at": Str(),
}, additional=False)
_HEALTH = Obj({
    "enabled": Bool(), "semantic": Obj({
        "available": Bool(description="有没有数据源采集过语义快照"), "mode": Str(), "detail": Str(),
        "error_code": Str(nullable=True, description="恒为 null"),
    }, additional=False),
    "capabilities": Obj({name: Bool() for name in _CAPABILITIES}, additional=False),
    "semantic_refs": Arr(Obj({"source_id": Str(), "snapshot_id": Str()}, additional=False),
                         description="采集过语义快照的数据源及其最新快照"),
    "projection_status": Str(nullable=True, description="当前生效批次的图投影状态；没有生效批次时为 null"),
    "workspace_id": Str(),
}, additional=False)
_SCHEMA_SUBGRAPH = Obj({}, additional=True, nullable=True,
                       description="指标涉及的表和列在语义快照里的关系子图；没有可用快照时为 null")
_CONTEXT = Obj({
    "metric_key": Str(), "revision": Str(nullable=True, description="修订的版本号"), "label": Str(),
    "comment": Str(), "unit": Str(), "operator": Str(description="聚合算子"), "formula_summary": Str(),
    "synonyms": _STRINGS, "concept": Str(nullable=True, description="指标度量的业务概念"),
    "dependencies": Arr(Obj({"metric_key": Str(), "roles": _STRINGS, "fields": _STRINGS}, additional=False),
                        description="依赖的指标：它扮演的角色（dependsOn、numerator、denominator）和用到的物理列"),
    "numerator": Str(nullable=True), "denominator": Str(nullable=True),
    "time_field": Str(nullable=True, description="时间字段的物理形态（表.列）"), "group_by_fields": _STRINGS,
    "definition_ref": Str(nullable=True), "warnings": _STRINGS, "schema": _SCHEMA_SUBGRAPH,
    "schema_snapshot_id": Str(nullable=True),
    "drift": Bool(description="绑定的表列在当前语义快照里找不到了"),
}, additional=False)
_ANSWER_PROPERTIES: dict[str, Field] = {
    "sql": Str(description="编译出的 SQL，参数用占位符表示"),
    "sql_executable": Str(description="参数已经内联、可以直接执行的 SQL"),
    "params": Arr(Str()), "metric_keys": Arr(Str()), "dialect": Str(),
    "release_id": Str(description="指标发布批次的编号；探索没有批次时为空"),
    "path": Str(description="compiler 表示按权威口径编译；exploratory 表示模型在表结构子图范围内生成"),
    "authoritative": Bool(description="是不是权威口径；探索结果恒为 false"),
    "degraded_reason": Str(),
    "spec": _ANY_MAP,
    "query_id": Str(description="追溯记录的编号"), "warnings": _STRINGS, "workspace_id": Str(),
}
_QUERY_RESULT = Obj({
    **_ANSWER_PROPERTIES,
    "rows": Arr(_ANY_MAP, description="数据行，每行一个对象"),
    "columns": _STRINGS, "row_count": Int(), "elapsed_ms": Int(description="耗时，毫秒"),
    "truncated": Bool(), "data_scope": _ANY_MAP, "stale": Bool(description="结果来自已经不再生效的批次"),
}, additional=False, description="compile_only 为 true 时只有 SQL 相关的字段；服务端执行后另外带数据行和执行信息")
_IMPORTED = Obj({
    "revisions": _STRINGS, "bindings": _STRINGS, "candidate_mappings": _STRINGS,
    "carried_term_maps": _STRINGS, "unresolved_concepts": _STRINGS, "binding_warnings": _STRINGS,
    "created": Bool(description="false 表示内容和已有修订相同，沿用了已有的修订"),
    "workspace_id": Str(),
}, additional=False)


# ---------------------------------------------------------------------------
# 载荷组装（原来在 engine/metrics/api_v2.py）
# ---------------------------------------------------------------------------


def _revision_summary(revision: Any) -> dict[str, Any]:
    """修订摘要；不带 Ossie 原文（太长，而且是整份文件）。"""
    return {
        "revision_id": revision.revision_id, "revision_no": revision.revision_no,
        "metric_type": revision.metric_type, "unit": revision.unit,
        "display_name": revision.display_name, "status": revision.status,
        "definition_ref": revision.definition_ref,
        "definition_hash": revision.definition_hash[:16],
        "synonyms": list(revision.synonyms),
        "time_dimension": revision.time_dimension,
        "allowed_dimensions": list(revision.allowed_dimensions),
        "time_grains": list(revision.time_grains),
        "dependencies": list(revision.dependencies),
        "zero_denominator": revision.zero_denominator,
        "unparsed_reason": revision.expression.unparsed_reason,
        "outdated_details": (
            store.revision_outdated_details(revision.revision_id) if revision.status == "outdated" else []
        ),
    }


def _def_summary(metric: Any) -> dict[str, Any]:
    """指标列表项：身份、当前修订摘要，以及管理页要显示的修订数和发布状态。"""
    revision = store.get_revision(metric.current_revision_id) if metric.current_revision_id else None
    revisions = store.list_revisions(metric.metric_id)
    latest = revisions[0] if revisions else None
    return {
        "metric_id": metric.metric_id, "metric_key": metric.metric_key,
        "name": metric.name, "description": metric.description, "owner": metric.owner,
        "status": metric.status,
        "current_revision": _revision_summary(revision) if revision else None,
        "latest_revision": _revision_summary(latest) if latest else None,
        "revision_count": len(revisions),
        "has_published": store.published_revision(metric) is not None,
        "updated_at": metric.updated_at,
    }


def _binding_payload(binding: Any) -> dict[str, Any] | None:
    """物理绑定；修订没有绑定时是 ``None``。"""
    if binding is None:
        return None
    return {
        "binding_id": binding.binding_id,
        "datasource_alias": binding.datasource_alias,
        "datasource_ref": binding.datasource_ref,
        "source_table": binding.source_table,
        "column_map": dict(binding.column_map),
        "verify_status": binding.verify_status,
        "verify_detail": binding.verify_detail,
    }


def _manual_revision_payload(revision: Any, binding: Any) -> dict[str, Any]:
    """手动建修订的响应：修订摘要、表达式的解析结果和绑定。

    解析结果直接回给表单，表达式写错了在保存时就暴露；``unparsed_reason`` 不为空表示没有解析成功，
    发布前需要人工修正。
    """
    parsed = revision.expression.parsed
    return {
        **_revision_summary(revision),
        "expression_sql": revision.expression.expression,
        "expression_dialect": revision.expression.resolved_dialect,
        "parsed_operator": parsed.operator if parsed else "",
        "parsed_fields": list(parsed.fields) if parsed else [],
        "binding": _binding_payload(binding),
    }


def _def_detail(metric: Any) -> dict[str, Any]:
    """指标详情：身份、修订历史，以及每个修订的候选映射（确认时要用 mapping_id）。"""
    revisions = store.list_revisions(metric.metric_id)
    pending = 0
    revision_payloads = []
    for revision in revisions:
        candidates = store.list_concept_maps(revision.revision_id, status="candidate")
        pending += len(candidates)
        revision_payloads.append({
            **_revision_summary(revision),
            "expression_sql": revision.expression.expression,
            "expression_dialect": revision.expression.resolved_dialect,
            "bindings": [_binding_payload(b) for b in store.list_bindings(revision.revision_id)],
            "candidate_maps": [{
                "mapping_id": m.mapping_id,
                "relation_type": m.relation_type,
                "target_ref": m.target_ref,
                "evidence": m.evidence,
            } for m in candidates],
        })
    return {
        "metric": metric.__dict__,
        "revisions": revision_payloads,
        "pending_concept_maps": pending,
    }


def _release_summary(release: Any) -> dict[str, Any]:
    """发布批次：清单原样保留，另外给出当前仍在生效和已经过时的成员数。"""
    revisions = store.list_revisions_by_ids(list(release.revision_ids))
    effective = 0
    for revision in revisions:
        current = store.published_revision(store.get_def(revision.metric_id))
        effective += int(current is not None and current.revision_id == revision.revision_id)
    outdated = sum(revision.status == "outdated" for revision in revisions)
    return {
        **release.__dict__, "effective_member_count": effective, "outdated_member_count": outdated,
        "availability_status": "partially_outdated" if outdated else "current",
    }


def _context_payload(ctx: Any) -> dict[str, Any]:
    """指标的语义上下文。"""
    return {
        "metric_key": ctx.metric_key, "revision": ctx.revision, "label": ctx.label, "comment": ctx.comment,
        "unit": ctx.unit, "operator": ctx.operator, "formula_summary": ctx.formula_summary,
        "synonyms": list(ctx.synonyms), "concept": ctx.concept, "dependencies": list(ctx.dependencies),
        "numerator": ctx.numerator, "denominator": ctx.denominator, "time_field": ctx.time_field,
        "group_by_fields": list(ctx.group_by_fields), "definition_ref": ctx.definition_ref,
        "warnings": list(ctx.warnings), "schema": ctx.schema, "schema_snapshot_id": ctx.schema_snapshot_id,
        "drift": ctx.drift,
    }


def _answer_payload(answer: Any) -> dict[str, Any]:
    """编译产物：权威口径的 SQL 交给执行层，这里没有数据行。"""
    return {
        "sql": answer.compiled.sql,
        "sql_executable": answer.sql_executable,
        "params": [str(p) for p in answer.compiled.params],
        "metric_keys": list(answer.compiled.metric_keys),
        "dialect": answer.compiled.dialect,
        "release_id": answer.compiled.release_id,
        "path": answer.path,
        "authoritative": answer.authoritative,
        "degraded_reason": answer.degraded_reason,
        "spec": answer.spec,
        "query_id": answer.query_id,
        "warnings": list(answer.warnings),
    }


def _result_payload(result: Any) -> dict[str, Any]:
    """服务端执行之后的查询结果。"""
    return {
        "rows": result.rows, "columns": result.columns,
        "row_count": result.row_count, "elapsed_ms": result.elapsed_ms,
        "truncated": result.truncated, "data_scope": result.data_scope,
        "query_id": result.query_id, "path": result.path,
        "authoritative": result.authoritative,
        "degraded_reason": result.degraded_reason, "stale": result.stale,
        "sql": result.compiled.sql, "dialect": result.compiled.dialect,
        "release_id": result.compiled.release_id,
        "metric_keys": list(result.compiled.metric_keys),
        "warnings": list(result.warnings),
    }


def _target_db_type(body: dict[str, Any], workspace_id: str) -> str:
    """新建指标或修订时的目标 SQL 方言：给了 target_db_type 就用它，否则取数据源的方言。

    Raises:
        MetricError: 没给 target_db_type 也没给数据源，或者数据源没有方言。
    """
    explicit = str(body.get("target_db_type") or "").strip()
    if explicit:
        return explicit
    source_id = str(body.get("source_id") or "").strip()
    if not source_id:
        # 表单把数据源放在 binding.datasource_alias；平铺写法也可能直接写 datasource_alias
        binding = body.get("binding")
        if isinstance(binding, dict):
            source_id = str(binding.get("datasource_alias") or "").strip()
        if not source_id:
            source_id = str(body.get("datasource_alias") or "").strip()
    if not source_id:
        raise QueryPlanError("source_id or target_db_type is required")
    environment = resolve_source(source_id, workspace_id=workspace_id).public_context()
    dialect = environment["sql_dialect"] or environment["target_sql_dialect"]
    if not dialect:
        raise QueryPlanError("selected source has no SQL dialect")
    return str(dialect)


# ---------------------------------------------------------------------------
# 语义层状态与召回
# ---------------------------------------------------------------------------


@route(
    "GET", f"{_ROOT}/health", operation_id="getMetricHealth",
    summary="读取指标语义层的可用状态：有没有语义快照、具备哪些能力、当前批次的投影状态",
    tags=(TAG,), scope="workspace", capability=CAP_READ, response=_HEALTH,
    description="只读元数据库，不连业务库，也不连图服务。",
    legacy=(f"GET {_LEGACY}/health",),
)
def metric_health(req: V1Request) -> dict:
    """读取语义层状态；还没有数据源采集过语义快照时 available 为 false。"""
    with _translated():
        refs = semantic_link.workspace_semantic_refs()
        release = store.get_active_release(req.workspace_id)
    return {
        "enabled": True,
        "semantic": {
            "available": bool(refs),
            "mode": "semantic-data-plane",
            "detail": f"{len(refs)} 个数据源已采集语义快照" if refs else "没有已发布语义快照——绑定数据源后自动触发采集",
            "error_code": None,
        },
        "capabilities": dict(_CAPABILITIES),
        "semantic_refs": [{"source_id": r.source_id, "snapshot_id": r.snapshot_id} for r in refs],
        "projection_status": release.projection_status if release else None,
    }


@route(
    "GET", f"{_ROOT}/recall", operation_id="recallMetrics",
    summary="按问题召回已发布的指标定义",
    tags=(TAG,), scope="workspace", capability=CAP_READ, release="optional",
    query={
        "q": Str(required=True, description="用户的问题"),
        "limit": Int(default=5, ge=1,
                     description=f"最多返回的候选数，默认 5；超过 {_RECALL_LIMIT} 时按 {_RECALL_LIMIT} 处理"),
        "source_id": Str(default="", description="只在这个已登记数据源上召回；不传表示当前工作空间的全部数据源"),
        "release_id": Str(default="", description="固定的语义版本（Release）编号；召回读该版本的内容；缺省时实时召回（个人实例默认活读）"),
    },
    response=Obj({
        "query": Str(),
        "candidates": Arr(Obj({
            "metric_key": Str(), "display_name": Str(), "revision_id": Str(), "matched_on": _STRINGS,
            "evidence_tier": Str(description="confirmed 表示顺着人工确认的术语关系找到的；scored 表示靠相似度选中的"),
            "allowed_dimensions": _STRINGS, "time_grains": _STRINGS,
            "definition": _ANY_MAP, "bindings": _ANY_MAP,
        }, additional=False), description="召回到的已发布指标定义，按得分从高到低"),
        "channel_status": Str(description="ok、no_hit 或 unavailable；unavailable 表示指标通道本身不可用，不等于没有指标"),
        "warnings": _STRINGS, "workspace_id": Str(), "release_id": Str(),
    }, additional=False),
    errors=("SOURCE_NOT_FOUND", "SOURCE_DISABLED", "RELEASE_REQUIRED_STRICT", "OBJECT_STORAGE_UNAVAILABLE"),
    description="召回读 Release 固定版本里的指标定义，不读业务库。没有发布的修订不会出现在候选里。"
                "不带 release_id 时按 Working Copy 实时召回（F_44）：候选取当前生效的指标发布批次。",
    legacy=(f"GET {_LEGACY}/recall",),
)
def recall_metrics(req: V1Request) -> dict:
    """按问题从固定版本召回已发布的指标；指定的数据源对不上任何注册源时在 warnings 里说明。"""
    # analysis 依赖 metrics：放在函数里导入，免得两边在模块导入时互相等待
    from ....engine.analysis import context_pack, recall
    from ....engine.analysis.model import RecallHit
    from ....engine.analysis.rerank import dedupe_and_rank
    from ....engine.release import context as release_context

    params = req.params
    workspace_id = req.workspace_id
    question = _required(params["q"], "q")
    source_id = params["source_id"].strip()
    with release_context.pinned(req.release_id, workspace_id=workspace_id), _translated():
        selected = resolve_source(source_id, workspace_id=workspace_id) if source_id else None
        try:
            source_map = semantic_link.resolve_source_map(workspace_id, strict=True)
        except semantic_link.SourceMapUnavailable:
            return {
                "query": question, "candidates": [], "channel_status": "unavailable",
                "warnings": ["metric_source_map_unavailable"], "release_id": req.release_id,
            }
        # 不指定数据源时，在当前工作空间的全部已注册源里召回
        source_ids: set[str] | None = None if selected is None else (
            {source_id} if source_map.get(selected.row["db_ref"]) == source_id else set())

        roads = recall.recall_all(question, workspace_id, roads=("terms", "metrics"))
        road = roads["metrics"]
        # 顺着已确认的「术语 → 指标」关系，把问题里提到的术语带出它度量的指标
        related = []
        for term in roads["terms"].hits if "terms" in roads else ():
            for mapping in store.list_concept_maps_by_target(
                    workspace_id, "measuresConcept", term.entity_id, status="confirmed"):
                revision = store.get_revision(mapping.revision_id)
                metric = store.get_def(revision.metric_id) if revision else None
                if metric is None:
                    continue
                current = store.published_revision(metric)
                if current is None or current.revision_id != mapping.revision_id:
                    continue
                related.append(RecallHit(kind="metric", entity_id=metric.metric_key,
                                         label=current.display_name or metric.name,
                                         matched_on=[f"graph:measuresConcept:{term.entity_id}"],
                                         payload={"revision_id": current.revision_id}))
        hits = dedupe_and_rank(road, related)
        candidates, warnings = context_pack.metric_candidates(hits, workspace_id, source_ids=source_ids,
                                                               source_map=source_map)
        if source_ids is not None and not source_ids:
            warnings.append("metric_source_not_bound")
        return {
            "query": question, "candidates": candidates[:min(params["limit"], _RECALL_LIMIT)],
            "channel_status": "ok" if candidates else road.channel_status,
            "warnings": list(road.warnings) + warnings, "release_id": req.release_id,
        }


# ---------------------------------------------------------------------------
# 指标定义：列表、读取、新建、修改、删除
# ---------------------------------------------------------------------------


@route(
    "GET", _ROOT, operation_id="listMetrics", summary="分页列出指标：身份、当前修订摘要、修订数和是否已发布",
    tags=(TAG,), scope="workspace", capability=CAP_READ, listed=True,
    query={
        "keyword": Str(default="", description="对编号、名称、描述做包含匹配"),
        "status": Str(default="", enum=("", "published", "draft", "outdated"),
                      description="按当前修订的状态筛选；不传表示全部"),
        "sort": Str(default="metric_key", enum=_SORT_COLUMNS, description="排序列"),
        "order": Str(default="asc", enum=("asc", "desc"), description="升序还是降序"),
    },
    response=_METRIC_PAGE,
    legacy=(f"GET {_LEGACY}/metrics",),
)
def list_metrics(req: V1Request) -> dict:
    """按筛选条件分页列出指标；每个列表项带当前修订的摘要。"""
    params, workspace_id = req.params, req.workspace_id

    def store_page(page: int, size: int) -> dict[str, Any]:
        return store.list_defs_page(workspace_id, keyword=params["keyword"], status=params["status"] or None,
                                    sort=params["sort"], order=params["order"], page=page, page_size=size)

    with _translated():
        page = offset_page(store_page, req.pager)
        page["items"] = [_def_summary(row["def"]) for row in page["items"]]
    return page


@route(
    "POST", _ROOT, operation_id="createMetric", summary="新建指标：身份、第一个修订和可选的物理绑定",
    tags=(TAG,), scope="workspace", capability=CAP_WRITE, side_effects=True, success_status=201, body=_CREATE_BODY,
    response=Obj({
        "metric": _METRIC, "revision": _MANUAL_REVISION, "candidate_mappings": _STRINGS, "workspace_id": Str(),
    }, additional=False),
    errors=_DEFINITION_ERRORS,
    description=(
        "修订的口径可以直接写在请求体里，也可以放在 revision 对象里。目标 SQL 方言取 target_db_type；"
        "没有它时取 source_id（或 binding.datasource_alias）所指数据源的方言。"
    ),
    legacy=(f"POST {_LEGACY}/metrics",),
)
def create_metric(req: V1Request) -> dict:
    """新建指标；修订的表达式在保存时就解析，算子和字段一起返回给表单。"""
    body = dict(req.body)
    with _translated():
        created = versioning.create_metric(
            req.workspace_id, body, target_db_type=_target_db_type(body, req.workspace_id))
        return {
            "metric": _def_summary(created["metric"]),
            "revision": _manual_revision_payload(created["revision"], created["binding"]),
            "candidate_mappings": created["candidate_mappings"],
        }


@route(
    "GET", f"{_ROOT}/{{metric_key}}", operation_id="getMetric", summary="读取指标详情和修订历史",
    tags=(TAG,), scope="workspace", capability=CAP_READ,
    response=Obj({
        "metric": _METRIC_DEF, "revisions": Arr(_REVISION_DETAIL), "pending_concept_maps": Int(),
        "workspace_id": Str(),
    }, additional=False),
    errors=("METRIC_NOT_FOUND",),
    legacy=(f"GET {_LEGACY}/metrics/{{key}}",),
)
def get_metric(req: V1Request) -> dict:
    """读取一个指标；不存在时返回 404。"""
    metric_key = req.path_params["metric_key"]
    with _translated():
        metric = store.get_def_by_key(req.workspace_id, metric_key)
        if metric is None:
            raise ApiError(METRIC_NOT_FOUND.code, f"指标 {metric_key} 不存在")
        return _def_detail(metric)


@route(
    "PATCH", f"{_ROOT}/{{metric_key}}", operation_id="updateMetric",
    summary="修改指标的名称、描述或负责人（口径的变更请新建修订）",
    tags=(TAG,), scope="workspace", capability=CAP_WRITE,
    body=Obj({"name": Str(), "description": Str(), "owner": Str()}, additional=False),
    response=Obj({"metric": _METRIC, "workspace_id": Str()}, additional=False),
    errors=("METRIC_NOT_FOUND", "DEFINITION_INVALID"),
    description="没有给的字段保持不变。",
    legacy=(f"POST {_LEGACY}/metrics/{{key}}/update",),
)
def update_metric(req: V1Request) -> dict:
    """修改指标身份里可以改的字段。"""
    with _translated():
        metric = versioning.update_metric(req.workspace_id, req.path_params["metric_key"], dict(req.body))
        return {"metric": _def_summary(metric)}


@route(
    "DELETE", f"{_ROOT}/{{metric_key}}", operation_id="deleteMetric",
    summary="删除指标及其修订、绑定和候选映射",
    tags=(TAG,), scope="workspace", capability=CAP_WRITE,
    query={"force": Bool(default=False, description="指标已经发布时必须为 true 才会删除")},
    response=Obj({
        "deleted": Bool(), "metric_key": Str(), "revisions": Int(description="删掉的修订数"),
        "bindings": Int(description="删掉的绑定数"), "mappings": Int(description="删掉的候选映射数"),
        "projection": Obj({"status": Str(), "detail": Str()}, additional=False,
                          description="删除已发布指标之后重新投影图的结果；没删已发布指标时 status 为 not_required"),
        "workspace_id": Str(),
    }, additional=False),
    errors=("METRIC_NOT_FOUND", "DEFINITION_INVALID"),
    description="已经发布的指标默认不删除，因为它会影响在线取数和语义图；确认影响之后带 force=true。",
    legacy=(f"POST {_LEGACY}/metrics/{{key}}/delete",),
)
def delete_metric(req: V1Request) -> dict:
    """删除一个指标；删的是已发布的指标时，之后尽力重新投影语义图。"""
    with _translated():
        return {
            "deleted": True,
            **versioning.delete_metric(req.workspace_id, req.path_params["metric_key"],
                                       force=bool(req.params["force"])),
        }


@route(
    "POST", f"{_ROOT}/{{metric_key}}/revisions", operation_id="createMetricRevision",
    summary="为指标新建一个修订（口径变更的唯一入口）",
    tags=(TAG,), scope="workspace", capability=CAP_WRITE, side_effects=True, success_status=201, body=_REVISION_BODY,
    response=Obj({
        "revision": _MANUAL_REVISION, "carried_term_maps": _STRINGS, "candidate_mappings": _STRINGS,
        "workspace_id": Str(),
    }, additional=False),
    errors=_DEFINITION_ERRORS,
    description="修订的口径创建之后不能再改。没有给绑定时沿用上一个修订的绑定；上一个修订里没给的口径约束也会带过来。",
    legacy=(f"POST {_LEGACY}/metrics/{{key}}/revisions",),
)
def create_metric_revision(req: V1Request) -> dict:
    """为指标新建一个候选修订。"""
    body = dict(req.body)
    with _translated():
        created = versioning.create_revision(
            req.workspace_id, req.path_params["metric_key"], body,
            target_db_type=_target_db_type(body, req.workspace_id))
        return {
            "revision": _manual_revision_payload(created["revision"], created["binding"]),
            "carried_term_maps": created["carried_term_maps"],
            "candidate_mappings": created["candidate_mappings"],
        }


# ---------------------------------------------------------------------------
# 指标与术语的绑定、语义上下文
# ---------------------------------------------------------------------------


@route(
    "GET", f"{_ROOT}/{{metric_key}}/terms", operation_id="listMetricTerms",
    summary="列出指标已经绑定的业务术语",
    tags=(TAG,), scope="workspace", capability=CAP_READ,
    response=Obj({
        "metric_key": Str(), "revision_id": Str(description="绑定落在哪个修订上"),
        "terms": Arr(Obj({
            "mapping_id": Str(), "target_ref": Str(), "status": Str(), "evidence": Str(),
            "resolved": Bool(description="false 表示是历史遗留的自由文本引用，现在解析不到术语"),
            "term_id": Str(), "name": Str(), "definition": Str(),
        }, additional=False)),
        "workspace_id": Str(),
    }, additional=False),
    errors=("METRIC_NOT_FOUND",),
    legacy=(f"GET {_LEGACY}/metrics/{{key}}/terms",),
)
def list_metric_terms(req: V1Request) -> dict:
    """列出指标当前修订上已经绑定的术语。"""
    with _translated():
        return versioning.list_terms_of(req.workspace_id, req.path_params["metric_key"])


@route(
    "POST", f"{_ROOT}/{{metric_key}}/terms:bind", operation_id="bindMetricTerm",
    summary="把指标绑定到一个业务术语（点选即确认，不需要再确认一轮）",
    tags=(TAG,), scope="workspace", capability=CAP_WRITE, side_effects=True,
    body=Obj({
        "term_id": Str(required=True, description="术语的编号"),
        "bound_by": Str(default="", description="操作人，只用于审计"),
    }, additional=False),
    response=Obj({
        "mapping": _CONCEPT_MAPPING, "created": Bool(description="false 表示这条绑定已经存在，这次只是重新确认"),
        "term": Obj({"term_id": Str(), "name": Str()}, additional=False),
        "reproject_required": Bool(description="修订已经发布时为 true：图上的这条边要等下次发布才出现"),
        "warnings": _STRINGS, "workspace_id": Str(),
    }, additional=False),
    errors=("METRIC_NOT_FOUND", "DEFINITION_INVALID"),
    legacy=(f"POST {_LEGACY}/metrics/{{key}}/terms",),
)
def bind_metric_term(req: V1Request) -> dict:
    """把指标绑定到术语；同一个术语重复绑定不会多出一条记录。"""
    body = req.body
    with _translated():
        return versioning.bind_term(
            req.workspace_id, req.path_params["metric_key"], _required(body["term_id"], "term_id"),
            bound_by=body["bound_by"])


@route(
    "POST", f"{_ROOT}/{{metric_key}}/terms:unbind", operation_id="unbindMetricTerm",
    summary="解除指标与一个业务术语的绑定",
    tags=(TAG,), scope="workspace", capability=CAP_WRITE, side_effects=True,
    body=Obj({"term_id": Str(required=True, description="术语的编号")}, additional=False),
    response=Obj({
        "removed": Bool(description="false 表示本来就没有绑定"), "reproject_required": Bool(), "workspace_id": Str(),
    }, additional=False),
    errors=("METRIC_NOT_FOUND",),
    legacy=(f"POST {_LEGACY}/metrics/{{key}}/terms",),
)
def unbind_metric_term(req: V1Request) -> dict:
    """解除指标与术语的绑定；本来就没绑定时也返回成功。"""
    with _translated():
        return versioning.unbind_term(req.workspace_id, req.path_params["metric_key"],
                                      _required(req.body["term_id"], "term_id"))


@route(
    "GET", f"{_ROOT}/{{metric_key}}/context", operation_id="getMetricContext",
    summary="读取指标的语义上下文：口径、依赖和涉及的表结构（Release 固定版本或当前生效批次）",
    tags=(TAG,), scope="workspace", capability=CAP_READ, release="optional",
    query={"release_id": Str(default="", description="固定读取的语义版本；缺省时实时读当前生效批次（个人实例默认活读）")},
    response=Obj({
        "context": _CONTEXT, "release_id": Str(description="语义上下文取自哪个 Release；空表示实时读"),
        "context_digest": Str(description="语义上下文的摘要，查询追溯里记的是它"), "workspace_id": Str(),
    }, additional=False),
    errors=("SEMANTIC_CONTEXT_EMPTY", "RELEASE_REQUIRED_STRICT", "OBJECT_STORAGE_UNAVAILABLE"),
    description="按 release_id 指向的 Release 内容读取；指标不在这个版本的已发布修订里时返回 400 SEMANTIC_CONTEXT_EMPTY。"
                "不带 release_id 时按 Working Copy 实时组装（F_44，当前生效批次）。",
    legacy=(f"GET {_LEGACY}/metrics/{{key}}/context",),
)
def get_metric_context(req: V1Request) -> dict:
    """读取指标的语义上下文（release_id 在场读 Release 内容，缺省读当前生效批次）。"""
    metric_key = req.path_params["metric_key"]
    from ....engine.release import context as release_context
    with release_context.pinned(req.release_id, workspace_id=req.workspace_id), _translated():
        if store.get_def_by_key(req.workspace_id, metric_key) is None:
            raise ApiError(SEMANTIC_CONTEXT_EMPTY.code, f"语义层检索不到 {metric_key}")
        ctx = semantic_link.build_semantic_context(req.workspace_id, metric_key, None)
        if str(getattr(ctx, "metric_key", "") or "") != metric_key:
            raise ApiError(SEMANTIC_CONTEXT_EMPTY.code, f"语义层检索不到 {metric_key}")
        return {
            "context": _context_payload(ctx), "release_id": req.release_id,
            "context_digest": semantic_link.context_digest(ctx),
        }


# ---------------------------------------------------------------------------
# 导入、发布批次、候选映射
# ---------------------------------------------------------------------------


@route(
    "POST", "/v1/workspaces/{workspace_id}/metrics:import-ossie", operation_id="importOssieModel",
    summary="导入 Ossie 语义模型：落库为候选修订、物理绑定和候选业务映射",
    tags=(TAG,), scope="workspace", capability=CAP_WRITE, side_effects=True, max_body_bytes=_IMPORT_MAX_BYTES,
    body=Obj({
        "content": Str(required=True, description="Ossie 模型的原文"),
        "fmt": Str(default="yaml", enum=("yaml", "json"), description="content 的格式"),
        "target_db_type": Str(default="", description="目标业务库类型；和模型声明的方言不一致时拒绝"),
        "source_id": Str(default="", description="已登记数据源的编号：只有一个逻辑源的模型用它指定物理数据源"),
        "source_bindings": Obj({}, additional=True, description="模型的逻辑源到已登记数据源编号的映射；多源模型逐源指定"),
    }, additional=False),
    response=_IMPORTED,
    errors=("OSSIE_SCHEMA_INVALID", "DEFINITION_INVALID", "QUERY_PLAN_INVALID"),
    description=(
        "同一份内容重复导入不会多出修订（created 为 false）。模型里的数据源在当前工作空间里不存在、"
        "已停用或者方言对不上时，在写入任何指标之前就拒绝。"
    ),
    legacy=(f"POST {_LEGACY}/ossie/import",),
)
def import_ossie_model(req: V1Request) -> dict:
    """导入一份 Ossie 模型；返回新建的修订、绑定和候选映射的编号。"""
    body = req.body
    with _translated():
        return versioning.import_ossie(
            _required(body["content"], "content"), req.workspace_id, fmt=body["fmt"],
            target_db_type=body["target_db_type"], source_id=body["source_id"],
            source_bindings=body.get("source_bindings"),
        )


@route(
    "GET", f"{_ROOT}/releases", operation_id="listMetricReleases", summary="分页列出指标发布批次",
    tags=(TAG,), scope="workspace", capability=CAP_READ, listed=True, response=_RELEASE_PAGE,
    description="按创建时间从新到旧列出。",
    legacy=(f"GET {_LEGACY}/releases",),
)
def list_metric_releases(req: V1Request) -> dict:
    """分页列出发布批次，每个批次带仍在生效和已经过时的成员数。"""
    with _translated():
        return paginate([_release_summary(r) for r in store.list_releases(req.workspace_id)], req.pager)


@route(
    "POST", f"{_ROOT}/releases:publish", operation_id="publishMetricRelease",
    summary="把一批修订发布成新的指标发布批次，并投影到语义图",
    tags=(TAG,), scope="workspace", capability=CAP_PUBLISH, side_effects=True,
    body=Obj({
        "revision_ids": Arr(Str(), required=True, min_length=1, description="参与发布的修订编号，至少一个"),
        "label": Str(default="", description="发布说明"),
        "published_by": Str(default="", description="发布人"),
    }, additional=False),
    response=Obj({
        "release": _RELEASE,
        "projection": Obj({"projection_status": Str()}, additional=False,
                          description="投影到语义图的结果；元数据库里的批次才是真相"),
        "workspace_id": Str(),
    }, additional=False),
    errors=("METRIC_NOT_FOUND", "DEFINITION_INVALID"),
    description=(
        "发布之后，这批修订成为当前生效的版本，之前生效的批次被撤销。往语义图投影失败不算发布失败："
        "release.status 仍是 published，projection_status 是 failed，图可以重建。"
    ),
    legacy=(f"POST {_LEGACY}/releases/publish",),
)
def publish_metric_release(req: V1Request) -> dict:
    """发布一批修订；新批次成为当前生效的版本。"""
    body = req.body
    with _translated():
        release = versioning.publish_release(
            req.workspace_id, [str(r) for r in body["revision_ids"]], label=body["label"],
            published_by=body["published_by"])
    return {"release": release.__dict__, "projection": {"projection_status": release.projection_status}}


@route(
    "POST", f"{_ROOT}/concept-maps/{{mapping_id}}:confirm", operation_id="confirmMetricMapping",
    summary="确认或驳回一条候选业务映射；只有确认过的映射才进入正式投影",
    tags=(TAG,), scope="workspace", capability=CAP_WRITE, side_effects=True,
    body=Obj({
        "action": Str(default="confirm", enum=("confirm", "reject"), description="确认还是驳回"),
        "confirmed_by": Str(default="", description="操作人，只用于审计"),
    }, additional=False),
    response=Obj({
        "mapping": _CONCEPT_MAPPING, "mapping_id": Str(), "status": Str(), "workspace_id": Str(),
    }, additional=False, description="确认时返回 mapping；驳回时返回 mapping_id 和 status=rejected"),
    errors=("METRIC_NOT_FOUND",),
    legacy=(f"POST {_LEGACY}/concept-map/{{id}}/confirm",),
)
def confirm_metric_mapping(req: V1Request) -> dict:
    """确认或驳回一条候选映射；映射编号在地址里。"""
    body, mapping_id = req.body, req.path_params["mapping_id"]
    with _translated():
        if body["action"] == "reject":
            versioning.reject_mapping(mapping_id)
            return {"mapping_id": mapping_id, "status": "rejected"}
        return {"mapping": versioning.confirm_mapping(mapping_id, confirmed_by=body["confirmed_by"]).__dict__}


# ---------------------------------------------------------------------------
# 查询、探索与追溯
# ---------------------------------------------------------------------------


@route(
    "POST", "/v1/workspaces/{workspace_id}/metrics:query", operation_id="queryMetrics",
    summary="按结构化的查询规格取数：确定性地编译成 SQL，校验之后执行（或者只编译）；口径取自 Release 固定版本或当前生效批次",
    tags=(TAG,), scope="workspace", capability=CAP_READ, release="optional",
    body=_QUERY_BODY, response=_QUERY_RESULT,
    errors=("RELEASE_NOT_FOUND", "METRIC_NOT_FOUND", "RELEASE_REQUIRED_STRICT", "QUERY_PLAN_INVALID",
            "SQL_VALIDATION_FAILED", "BINDING_UNBOUND", "PERMISSION_DENIED", "SCHEMA_CHANGED",
            "QUERY_VALIDATION_FAILED", "OBJECT_STORAGE_UNAVAILABLE"),
    description=(
        "这是计算类接口，不要求 Idempotency-Key。compile_only 为 true 时只返回编译出的 SQL，由调用方"
        "自己执行；否则服务端连业务库执行并返回数据行。规格不合法、维度不在指标允许的范围内，"
        "或者要查的指标不在固定版本的已发布修订里，都在连业务库之前拒绝。"
        "不带 release_id 时按 Working Copy 实时消费（F_44）：口径取当前生效的指标发布批次，"
        "修订准入不变（草稿修订不上业务库）。"
    ),
    legacy=(f"POST {_LEGACY}/query",),
)
def query_metrics(req: V1Request) -> dict:
    """按查询规格编译并（默认）执行一次指标查询（release_id 在场读 Release 内容，缺省读当前生效批次）。"""
    body = dict(req.body)
    from ....engine.release import context as release_context
    with release_context.pinned(req.release_id, workspace_id=req.workspace_id), _translated():
        spec = QuerySpec.from_dict(body)
        if body["compile_only"]:
            return _answer_payload(service.compile_only(
                spec, req.workspace_id, session_id=body["session_id"],
                source_id=body["source_id"]))
        return _result_payload(service.query(
            spec, req.workspace_id, session_id=body["session_id"],
            source_id=body["source_id"]))


@route(
    "POST", "/v1/workspaces/{workspace_id}/metrics:explore", operation_id="exploreMetrics",
    summary="受控探索：由模型在表结构子图的范围内生成 SQL（不执行）",
    tags=(TAG,), scope="workspace", capability=CAP_READ, release="optional",
    body=Obj({
        "release_id": Str(default="", description="固定人工关联覆盖层和查询追溯；物理结构始终取当前快照"),
        "question": Str(required=True, description="要探索的问题"),
        "subgraph_scope": Obj({}, additional=True, nullable=True,
                              description="调用方自带的表结构子图（tables、columns）；不传时按问题召回"),
        "source_id": Str(default="", description="已登记数据源的编号，用来取表结构和方言"),
    }, additional=False),
    response=Obj(_ANSWER_PROPERTIES, additional=False),
    errors=("SEMANTIC_CONTEXT_EMPTY", "LLM_UNAVAILABLE", "RELEASE_REQUIRED_STRICT", "SQL_VALIDATION_FAILED",
            "PERMISSION_DENIED", "QUERY_VALIDATION_FAILED", "OBJECT_STORAGE_UNAVAILABLE"),
    description=(
        "这是计算类接口，不要求 Idempotency-Key。生成的 SQL 不在子图范围内，或者没有通过只读校验时拒绝，"
        "不会返回没有依据的结果。探索结果 authoritative 为 false，回答时要说明。"
    ),
    legacy=(f"POST {_LEGACY}/explore",),
)
def explore_metrics(req: V1Request) -> dict:
    """按问题在表结构子图范围内生成一条 SQL；只编译，不执行。"""
    body = req.body
    from ....engine.release import context as release_context
    with release_context.pinned(req.release_id, workspace_id=req.workspace_id), _translated():
        return _answer_payload(service.explore(
            _required(body["question"], "question"), req.workspace_id,
            subgraph_scope=body.get("subgraph_scope"), source_id=body["source_id"],
            release_id=req.release_id))


#: 一条查询追溯记录。表里还有口径、修订清单、参数和校验结果等内部表示（JSON 文本），不进接口
_QUERY_LOG_ROW = Obj({
    "query_id": Str(), "workspace_id": Str(), "session_id": Str(nullable=True), "question": Str(nullable=True),
    "path": Str(nullable=True, description="compiler、llm 或 exploratory"),
    "authoritative": Int(description="1 表示按权威口径编译，0 表示探索"),
    "release_id": Str(nullable=True), "generated_sql": Str(nullable=True), "dialect": Str(nullable=True),
    "executed": Int(description="1 表示在服务端执行过，0 表示只编译或者失败"),
    "row_count": Int(nullable=True), "elapsed_ms": Int(nullable=True),
    "degraded_reason": Str(nullable=True), "feedback": Str(description="none、verified 或 rejected"),
    "error_code": Str(nullable=True), "error_message": Str(nullable=True), "created_at": Str(),
}, additional=False)


@route(
    "GET", f"{_ROOT}/query-log", operation_id="listMetricQueries", summary="分页列出最近的指标查询追溯记录",
    tags=(TAG,), scope="workspace", capability=CAP_READ, listed=True,
    query={"limit": Int(
        default=50, ge=1,
        description=f"最多读取最近这么多条记录，默认 50；超过 {_QUERY_LOG_WINDOW} 时按 {_QUERY_LOG_WINDOW} 处理")},
    response=Obj({
        "items": Arr(_QUERY_LOG_ROW, description="最近的查询记录，新的在前"),
        "next_page_token": Str(), "total": Int(description="这次读到的记录数，不超过 limit"), "workspace_id": Str(),
    }, additional=False),
    description="limit 是这次读取的范围（最近多少条），不是分页大小：先取最近 limit 条，再在其中分页。",
    legacy=(f"GET {_LEGACY}/query-log",),
)
def list_metric_queries(req: V1Request) -> dict:
    """先取最近若干条查询记录，再在这些记录里分页；每条只带声明过的字段。"""
    with _translated():
        rows = store.list_queries(req.workspace_id, limit=min(req.params["limit"], _QUERY_LOG_WINDOW))
    # 表里还有口径、修订、参数等内部表示（JSON 文本），不进接口：只给声明过的字段
    return paginate([{name: row.get(name) for name in _QUERY_LOG_ROW.properties} for row in rows], req.pager)


@route(
    "POST", f"{_ROOT}/query-log/{{query_id}}:feedback", operation_id="recordMetricQueryFeedback",
    summary="记录对一次查询结果的反馈；verified 的权威查询会固化成可复用的 SQL",
    tags=(TAG,), scope="workspace", capability=CAP_WRITE, side_effects=True,
    body=Obj({
        "feedback": Str(default="none", enum=("verified", "rejected", "none"), description="反馈：认可、否定或清除"),
        "confirmed_by": Str(default="", description="操作人，只用于审计"),
    }, additional=False),
    response=Obj({
        "query_id": Str(), "feedback": Str(),
        "verified_id": Str(nullable=True, description="固化进复用池的记录编号；没有固化时为 null"),
        "workspace_id": Str(),
    }, additional=False),
    errors=("METRIC_NOT_FOUND",),
    legacy=(f"POST {_LEGACY}/query-log/{{id}}/feedback",),
)
def record_metric_query_feedback(req: V1Request) -> dict:
    """记录一次查询的反馈；查询记录不存在时返回 404。"""
    body = req.body
    with _translated():
        return service.record_feedback(req.path_params["query_id"], body["feedback"], confirmed_by=body["confirmed_by"])
