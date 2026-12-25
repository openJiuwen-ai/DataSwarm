# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""/v1 的业务知识接口：候选的列出与评审、文档入库与抽取、已退役条目清理、知识派生任务。

知识先作为「候选」保存，审核之后发布，发布之后才能被分析和召回复用。这个模块分三段：

- 稳定错误码和失败翻译：把知识模块抛出的异常换成 ``/v1`` 的稳定错误。
- 接口本身。评审页看到的冲突、待澄清标记、对齐建议和分组由 ``engine/knowledge/review_projection.py``
  计算，这里只把请求交过去。

候选列表有四种形态，由查询参数选择：逐候选（缺省）、按组（``grouped``）、待澄清
（``resolution_pending``）、待审核（``exclude_pending``）。四种形态都是游标分页，响应的 ``items``
在逐候选形态下是候选本身，在分组形态下是组（每组带 ``members``），分页按组计。
"""

from __future__ import annotations

from typing import Any

from ....engine.access.connectors.errors import ConnectorError
from ....engine.common import workspace_context
from ....engine.knowledge import documents, extraction_jobs, schema_enrichment, store
from ....engine.knowledge.document_cleaning import DocumentQualityError
from ....engine.knowledge.extraction_admission import AdmissionRequired
from ....engine.knowledge.retention import maybe_sweep
from ....engine.knowledge.review_projection import (
    REVIEW_STATUSES,
    group_candidates,
    is_resolution_pending,
    pending_count,
    review_rows,
)
from ..errors import NOT_FOUND, VALIDATION_FAILED, ApiError, define
from ..mapping import translated
from ..paging import offset_page, paginate
from ..request import V1Request
from ..router import route
from ..schema import Any_, Arr, Bool, Int, Obj, Str

TAG = "knowledge"
CAP_READ = "knowledge:read"
CAP_WRITE = "knowledge:write"
CAP_PUBLISH = "knowledge:publish"
CAP_ADMIN = "knowledge:admin"

#: 文档上传的请求体上限（文件内容经 Base64 编码后放在 JSON 里），与旧实现一致
UPLOAD_MAX_BODY_BYTES = 42 * 1024 * 1024

# 对外的稳定错误码统一写成大写字母加下划线。业务层用的是小写码（准入门禁的 decision、解析器的
# 质量码），保持原样不动；两边的对应关系只写在下面两张表里。

# 抽取的准入门禁：估算的模型调用量超过阈值时不开始抽取，返回 409。
CONFIRMATION_REQUIRED = define(
    "CONFIRMATION_REQUIRED", 409, "这次抽取的模型调用量较大，需要确认估算后重新提交"
)
EXTRACTION_SCOPE_TOO_LARGE = define(
    "EXTRACTION_SCOPE_TOO_LARGE", 409, "一次提交的抽取范围过大，请拆分成多批提交"
)
#: 业务层给出的 decision → 对外的稳定错误码
_ADMISSION_CODES = {
    "confirmation_required": CONFIRMATION_REQUIRED,
    "extraction_scope_too_large": EXTRACTION_SCOPE_TOO_LARGE,
}

# 文档质量检查的错误码，都是 422。这里登记的是解析和清洗会抛出的全部质量码；
# 引擎新增质量码时要同步加一行，否则接口层构不成稳定错误。
QUALITY_MESSAGE = "文档没有通过质量检查，无法开始知识抽取"
#: 业务层的质量码（DocumentQualityError.code）→ 对外的稳定错误码
QUALITY_CODES = {
    "document_encoding_ambiguous": "DOCUMENT_ENCODING_AMBIGUOUS",
    "document_text_empty": "DOCUMENT_TEXT_EMPTY",
    "document_text_corrupted": "DOCUMENT_TEXT_CORRUPTED",
    "document_chunking_empty": "DOCUMENT_CHUNKING_EMPTY",
    "document_size_limit": "DOCUMENT_SIZE_LIMIT",
    "document_parse_limit": "DOCUMENT_PARSE_LIMIT",
    "pdf_has_no_text_layer": "PDF_HAS_NO_TEXT_LAYER",
    # 同步抽取在文档入库后的质量复核：业务层只抛出这一句话（ValueError），不是 DocumentQualityError
    "document_quality_blocked": "DOCUMENT_QUALITY_BLOCKED",
}
for _code in QUALITY_CODES.values():
    define(_code, 422, QUALITY_MESSAGE)

_ASSET = Obj({
    "asset_id": Str(),
    "asset_type": Str(description="rule、example、mapping、term、metric 之一"),
    "title": Str(),
    "content": Str(),
    "status": Str(description="candidate、approved、published、retired、outdated 之一"),
    "revision": Int(),
    "scope": Obj(additional=True, nullable=True, description="适用范围"),
    "source": Obj(additional=True, nullable=True, description="来源与评审字段"),
    "payload": Obj(additional=True, nullable=True, description="规则、映射、示例的结构化内容"),
    "lineage_id": Str(),
    "owner": Str(),
    "created_at": Str(),
    "updated_at": Str(),
}, additional=True)

# 评审列表里的一行：候选本身，加上列表接口补上的投影
_REVIEW_ASSET = Obj({
    **_ASSET.properties,
    "conflicts": Arr(Any_(), description="同名或同义的冲突条目"),
    "resolution_pending": Bool(description="还有没完成的前置决策（待澄清）；发布前必须先处理"),
    "alignment": Arr(Any_(), description="语义对齐建议"),
    "candidate_structure": Obj(additional=True, nullable=True, description="候选自己的列结构（限定名、类型、采样值）"),
    "scope_issues": Arr(Any_(), description="适用范围里已经解析不到的引用"),
    "template_draft": Bool(description="内容还是模板文案的技术列，需要人工命名或补定义"),
}, additional=True)

_DOCUMENT = Obj({
    "version_id": Str(), "document_id": Str(), "source_id": Str(), "name": Str(), "sha256": Str(),
    "status": Str(), "created_at": Str(), "updated_at": Str(), "path": Str(), "chunk_count": Int(nullable=True),
    "character_count": Int(nullable=True), "extraction_status": Str(nullable=True),
    "extraction_error": Str(nullable=True), "extraction_failed_batches": Int(nullable=True),
}, additional=True)


def _domain_error(exc: ValueError) -> ApiError:
    """把知识模块抛出的 ``ValueError`` 换成稳定错误。

    Args:
        exc: 业务函数抛出的异常。

    Returns:
        抽取准入门禁（409）、文档质量拒绝（422）换成对外的稳定错误码（见 ``_ADMISSION_CODES`` 和
        ``QUALITY_CODES``）；其余按校验失败（422）返回，说明文字保留原文——评审页按文字给出处理引导。
    """
    if isinstance(exc, AdmissionRequired):
        result = exc.result
        entry = _ADMISSION_CODES.get(str(result.get("decision") or ""), CONFIRMATION_REQUIRED)
        return ApiError(entry.code, entry.message, {
            "estimated_batches": int(result.get("estimated_batches") or 0),
            "estimate_fingerprint": str(result.get("estimate_fingerprint") or ""),
        })
    if isinstance(exc, DocumentQualityError):
        return ApiError(QUALITY_CODES[exc.code], exc.detail, {"quality": exc.quality})
    # 同步抽取在文档入库后的质量复核：业务层只抛出一句以质量码为文字的 ValueError
    quality = QUALITY_CODES.get(str(exc))
    if quality:
        return ApiError(quality, QUALITY_MESSAGE)
    return ApiError(VALIDATION_FAILED.code, str(exc))


def _call(function: Any, *args: Any, **kwargs: Any) -> Any:
    """调用知识模块的业务函数，并把它抛出的失败换成 ``/v1`` 的稳定错误。

    Args:
        function: 业务函数。
        *args: 传给它的位置参数。
        **kwargs: 传给它的关键字参数。

    Returns:
        业务函数的返回值。

    Raises:
        ApiError: 业务函数抛出异常时。
    """
    with translated():
        try:
            return function(*args, **kwargs)
        # 工作空间上下文和数据源的异常也是 ValueError，留给 translated() 按它们自己的码翻译
        except (workspace_context.WorkspaceContextError, ConnectorError):
            raise
        except ValueError as exc:
            raise _domain_error(exc) from exc


def _not_found(message: str) -> ApiError:
    """构造一个 404：条目不存在，或者对当前调用方不可见。"""
    return ApiError(NOT_FOUND.code, message)


# ---------------------------------------------------------------------------
# 接口：候选的列出与评审
# ---------------------------------------------------------------------------


def _business_ref(workspace_id: str) -> str:
    """当前工作空间业务库的连接引用；解析不出来时留空（只影响实时采样）。

    显式按请求的工作空间解析，不依赖请求线程的上下文变量。

    Args:
        workspace_id: 路径里的工作空间编号。

    Returns:
        业务库的连接引用，解析失败时是空字符串。
    """
    try:
        return str(workspace_context.business_db_ref(workspace_id) or "")
    except Exception:  # noqa: BLE001 —— 业务库不可解析时跳过实时采样
        return ""


_LIST_DATA = Obj({
    "workspace_id": Str(),
    "items": Arr(Any_(), description="逐候选形态下是候选本身；grouped 为 true 时是组 "
                                     "{members, member_count, title}，分页按组计"),
    "next_page_token": Str(),
    "total": Int(description="逐候选形态：符合条件的候选数（exclude_pending 时是排除前的数量）；"
                             "分组形态：全部组里的成员总数"),
    "total_groups": Int(description="分组形态：筛选后的组数"),
    "filtered_total": Int(description="exclude_pending 时排除后剩余的行数，页数按它计算"),
    "status_counts": Obj(additional=True, description="各状态的候选数（整个工作空间，不受筛选影响）"),
    "type_counts": Obj(additional=True, description="各类型的候选数，不含已退役"),
    "pending_count": Int(description="工作空间里待决策候选的总数（【待澄清】角标），不受筛选和分页影响"),
}, additional=False)


@route(
    "GET", "/v1/workspaces/{workspace_id}/knowledge/assets", operation_id="listKnowledgeAssets",
    summary="列出知识候选（逐候选、按组、待澄清、待审核）", tags=(TAG,), capability=CAP_READ,
    scope="workspace", listed=True, page_size=(50, 500),
    query={
        "status": Str(default="", description="按状态筛选：candidate、approved、published、retired、outdated；"
                                              "active 表示除 retired 以外的状态"),
        "type": Str(default="", description="按资产类型筛选：rule、example、mapping、term、metric"),
        "grouped": Bool(default=False, description="为 true 时按组返回：同标题或经同义判定链相连的候选聚成一组"),
        "resolution_pending": Bool(default=False, description="为 true 时只返回还有前置决策没完成的候选（待澄清）"),
        "exclude_pending": Bool(default=False, description="为 true 时排除待澄清的候选（待审核）；"
                                                           "与 resolution_pending 同传时以它为准"),
    },
    response=_LIST_DATA,
    legacy=("GET /api/dataagent/knowledge/assets", "GET /api/dataagent/knowledge"),
)
def list_assets(req: V1Request) -> dict[str, Any]:
    """列出当前工作空间的知识候选，按查询参数选择形态。

    Args:
        req: 请求；形态由 ``status``、``type``、``grouped``、``resolution_pending``、
            ``exclude_pending`` 选择，分页由 ``page_size``、``page_token`` 控制。

    Returns:
        ``items``、``next_page_token``、``total``，加上页面计算角标用的
        ``status_counts``、``type_counts``、``pending_count``；分组形态多一个 ``total_groups``，
        ``exclude_pending`` 多一个 ``filtered_total``。
    """
    maybe_sweep()  # 保留期清理的惰性触发点（内部按工作空间节流）

    # 同名比对素材整请求装载一次（活跃资产全集 + 术语 / 指标目录）：逐行判定不再各扫一遍全库
    index = store.build_conflict_index()
    params = req.params
    status_arg = params["status"] or None
    type_arg = params["type"] or None
    grouped = bool(params["grouped"])
    pending_only = bool(params["resolution_pending"])
    # exclude_pending 与 resolution_pending 语义互逆、互斥使用；同时传时以 exclude_pending 为准——
    # 两页签筛选状态残留同传时仍返回确定结果，不做 422。
    exclude_pending = bool(params["exclude_pending"])
    pager = req.pager

    if grouped or pending_only or exclude_pending:
        # 分组 / 待决策 / 待审核：先取筛选全量、按目录口径过滤行，再分组 / 切出当前页。唯一例外是
        # 待澄清的分组形态：分组池保持评审阶段全量——判定链锚点候选自身非待决策（如外键列候选）
        # 也随组返回供含义选择定裁，组内任一成员待决策则整组进目录；滤组在分页前进行
        result = store.list_assets_page(status=status_arg, asset_type=type_arg, page=0, page_size=0)
        assets = result["assets"]
        # 计数口径基准：exclude_pending 只影响列表行，total 保持排除前全量（status_counts /
        # pending_count 本就不经此过滤，页签角标与计数语义不变）；grouped 形态的 total 随组内成员走
        pre_exclude_total = len(assets)
        if exclude_pending:
            assets = [row for row in assets if not is_resolution_pending(row, index)]
        elif pending_only:
            if grouped:
                assets = [row for row in assets if str(row.get("status") or "") in REVIEW_STATUSES]
            else:
                assets = [row for row in assets if is_resolution_pending(row, index)]
        if grouped:
            all_groups = group_candidates(assets)
            if pending_only and not exclude_pending:
                all_groups = [
                    group for group in all_groups if any(is_resolution_pending(item, index) for item in group)
                ]
            # 多取一组判断还有没有下一页；分页按组计
            page = pager.page(all_groups[pager.offset : pager.offset + pager.page_size + 1])
            page["items"] = [
                {"members": group, "member_count": len(group), "title": str(group[0].get("title") or "")}
                for group in page["items"]
            ]
            page["total_groups"] = len(all_groups)
            page["total"] = sum(len(group) for group in all_groups)
            rows = [member for group in page["items"] for member in group["members"]]
        else:
            page = pager.page(pager.slice(assets))
            page["total"] = pre_exclude_total if exclude_pending else len(assets)
            if exclude_pending:
                # 过滤后行数（与分页窗口同口径）：total 是排除前全量（页签计数语义，不动），
                # 前端算页数须用本字段，否则尾部空页
                page["filtered_total"] = len(assets)
            rows = page["items"]
        page["status_counts"] = result["status_counts"]
        page["type_counts"] = result["type_counts"]
    else:

        def store_page(page_number: int, size: int) -> dict[str, Any]:
            return store.list_assets_page(status=status_arg, asset_type=type_arg, page=page_number, page_size=size)

        page = offset_page(store_page, pager)
        rows = page["items"]
    # 【待澄清】页签角标数据源：无论当前筛选为何，对工作空间候选全集计算待决策数量
    try:
        page["pending_count"] = pending_count(index)
    except Exception:  # noqa: BLE001 —— 角标是辅助信息，计算异常不拖垮列表主体
        page["pending_count"] = 0
    review_rows(rows, index, _business_ref(req.workspace_id))
    return page


@route(
    "GET", "/v1/workspaces/{workspace_id}/knowledge/assets/{asset_id}", operation_id="getKnowledgeAsset",
    summary="读取一条知识候选及其冲突、审计事件和被引用情况", tags=(TAG,), capability=CAP_READ,
    scope="workspace", response=Obj({"workspace_id": Str(), "asset": _REVIEW_ASSET}, additional=False),
    errors=("NOT_FOUND",),
    legacy=("GET /api/dataagent/knowledge/assets/{id}",),
)
def get_asset(req: V1Request) -> dict[str, Any]:
    """读取一条候选。公共读取只看激活的条目：随数据源停用的知识对评审页不可见。

    Args:
        req: 请求；``asset_id`` 在路径里。

    Returns:
        ``asset``：候选本身，加上 ``conflicts``、``events`` 和 ``incoming_references``。

    Raises:
        ApiError: ``NOT_FOUND``，条目不存在或已随数据源停用。
    """
    asset = store.get_asset(req.path_params["asset_id"], active_only=True)
    if not asset:
        raise _not_found("知识条目不存在或已随数据源停用")
    asset["conflicts"] = store.conflicts(asset)
    asset["events"] = store.events(asset["asset_id"])
    asset["incoming_references"] = store.incoming_references(asset["asset_id"])
    return {"asset": asset}


_SCOPE = Obj(additional=True, description="适用范围，例如 {workspace_wide: true} 或 {table_ids: [...]}")
_SOURCE = Obj(additional=True, description="来源与评审字段，例如 {origin: manual}")
_PAYLOAD = Obj(additional=True, description="规则、映射、示例的结构化内容；其余类型不传")
_ACTOR = Str(default="", max_length=128, description="操作人，记入审计事件")


@route(
    "POST", "/v1/workspaces/{workspace_id}/knowledge/assets", operation_id="createKnowledgeAsset",
    summary="新建一条知识候选", tags=(TAG,), capability=CAP_WRITE, scope="workspace", side_effects=True,
    success_status=201,
    body=Obj({
        "asset_type": Str(required=True, enum=tuple(sorted(store.KINDS))),
        "title": Str(required=True, min_length=1, max_length=512),
        "content": Str(required=True, min_length=1),
        "scope": _SCOPE,
        "payload": _PAYLOAD,
        "source": _SOURCE,
        "owner": Str(default="", max_length=128, description="创建人，记入审计事件"),
    }, additional=False),
    response=Obj({"workspace_id": Str(), "asset": _ASSET}, additional=False),
    errors=("VALIDATION_FAILED",),
    legacy=("POST /api/dataagent/knowledge/assets",),
)
def create_asset(req: V1Request) -> dict[str, Any]:
    """新建一条处于 candidate 状态的知识候选；编号由服务端生成。

    Args:
        req: 请求；请求体是候选的类型、标题、正文，以及可选的适用范围、结构化内容、来源和创建人。

    Returns:
        ``asset``：保存后的候选。

    Raises:
        ApiError: ``VALIDATION_FAILED``，类型不支持、标题或正文不合法，或者结构化内容不合法。
    """
    return {"asset": _call(store.create_candidate, dict(req.body))}


@route(
    "POST", "/v1/workspaces/{workspace_id}/knowledge/assets/{asset_id}:clone",
    operation_id="cloneKnowledgeAsset", summary="以一条已发布或已过时的知识为底稿新建修订候选",
    tags=(TAG,), capability=CAP_WRITE, scope="workspace", side_effects=True, success_status=201,
    body=Obj({"actor": _ACTOR}, additional=False),
    response=Obj({"workspace_id": Str(), "asset": _ASSET, "incoming_references": Arr(Any_())}, additional=False),
    errors=("VALIDATION_FAILED",),
    legacy=("POST /api/dataagent/knowledge/assets/{id}/clone-candidate",),
)
def clone_asset(req: V1Request) -> dict[str, Any]:
    """新建一条修订候选。原条目的评审和对齐结论不带过来，需要重新做。

    Args:
        req: 请求；``asset_id`` 是底稿，请求体可以带操作人 ``actor``。

    Returns:
        ``asset``：新的候选；``incoming_references``：底稿被哪些条目引用（换版前需要人工确认）。

    Raises:
        ApiError: ``VALIDATION_FAILED``，底稿不是已发布或已过时的规则、映射或示例。
    """
    asset_id = req.path_params["asset_id"]
    asset = _call(store.clone_candidate, asset_id, actor=str(req.body.get("actor") or ""))
    return {"asset": asset, "incoming_references": store.incoming_references(asset_id)}


@route(
    "PATCH", "/v1/workspaces/{workspace_id}/knowledge/assets/{asset_id}", operation_id="updateKnowledgeAsset",
    summary="修改一条评审中的候选（已发布的知识不可修改，请新建修订）", tags=(TAG,), capability=CAP_WRITE,
    scope="workspace",
    body=Obj({
        "title": Str(min_length=1, max_length=512),
        "content": Str(min_length=1),
        "scope": _SCOPE,
        "source": Obj(additional=True, description="只合并进现有的 source，不整体替换"),
        "payload": _PAYLOAD,
        "actor": _ACTOR,
    }, additional=False),
    response=Obj({"workspace_id": Str(), "asset": _ASSET}, additional=False),
    errors=("NOT_FOUND", "VALIDATION_FAILED"),
    legacy=("POST /api/dataagent/knowledge/assets/{id}/update",),
)
def update_asset(req: V1Request) -> dict[str, Any]:
    """修改一条候选。只传需要改的字段，没传的字段保持不变。

    Args:
        req: 请求；``asset_id`` 在路径里，请求体是要修改的字段。

    Returns:
        ``asset``：修改后的候选。

    Raises:
        ApiError: ``NOT_FOUND`` 条目不存在；``VALIDATION_FAILED`` 条目已发布、已随数据源停用，
            或者被别人改过（需要重新读取）。
    """
    asset = _call(store.update_candidate, req.path_params["asset_id"], dict(req.body))
    if not asset:
        raise _not_found("知识条目不存在或已随数据源停用")
    return {"asset": asset}


@route(
    "POST", "/v1/workspaces/{workspace_id}/knowledge/assets/{asset_id}:transition",
    operation_id="transitionKnowledgeAsset", summary="推进一条候选的状态（批准、发布、退役）",
    tags=(TAG,), capability=CAP_PUBLISH, scope="workspace", side_effects=True,
    body=Obj({
        "action": Str(required=True, enum=("approve", "publish", "retire")),
        "resolution": Str(default="", max_length=4000, description="审核结论；存在同名冲突时发布必须填写"),
        "actor": _ACTOR,
    }, additional=False),
    response=Obj({"workspace_id": Str(), "asset": _ASSET}, additional=False),
    errors=("NOT_FOUND", "VALIDATION_FAILED"),
    description=(
        "发布前会检查同名冲突、待澄清的判定关系和证据是否仍然有效。不通过时返回 `422 VALIDATION_FAILED`，"
        "`message` 是具体原因。"
    ),
    legacy=("POST /api/dataagent/knowledge/assets/{id}/transition",),
)
def transition_asset(req: V1Request) -> dict[str, Any]:
    """批准、发布或退役一条候选。

    Args:
        req: 请求；``asset_id`` 在路径里，请求体带 ``action``，以及可选的审核结论 ``resolution``
            和操作人 ``actor``。

    Returns:
        ``asset``：状态变更后的候选。

    Raises:
        ApiError: ``NOT_FOUND`` 条目不存在；``VALIDATION_FAILED`` 当前状态不允许这个动作，或者
            发布门禁没有通过（说明文字写明原因）。
    """
    body = req.body
    asset = _call(
        store.transition,
        req.path_params["asset_id"],
        body["action"],
        actor=str(body.get("actor") or ""),
        resolution=str(body.get("resolution") or ""),
    )
    if not asset:
        raise _not_found("知识条目不存在")
    return {"asset": asset}


# ---------------------------------------------------------------------------
# 接口：文档入库与抽取
# ---------------------------------------------------------------------------


@route(
    "GET", "/v1/workspaces/{workspace_id}/knowledge/documents", operation_id="listKnowledgeDocuments",
    summary="列出已入库的文档版本", tags=(TAG,), capability=CAP_READ, scope="workspace", listed=True,
    response=Obj({"workspace_id": Str(), "items": Arr(_DOCUMENT), "next_page_token": Str(), "total": Int()},
                 additional=False),
    legacy=("GET /api/dataagent/knowledge/documents",),
)
def list_documents(req: V1Request) -> dict[str, Any]:
    """按入库时间从新到旧列出文档版本，每行是不含正文的摘要。

    Args:
        req: 请求；分页由 ``page_size``、``page_token`` 控制。

    Returns:
        ``items``、``next_page_token`` 和 ``total``。
    """
    return offset_page(lambda page, size: documents.list_documents_page(page=page, page_size=size), req.pager)


@route(
    "GET", "/v1/workspaces/{workspace_id}/knowledge/documents/{version_id}/candidates",
    operation_id="getKnowledgeDocument", summary="读取一个文档版本（正文、证据片段、解析结构和质量结论）",
    tags=(TAG,), capability=CAP_READ, scope="workspace",
    response=Obj({"workspace_id": Str(), "document": Obj(additional=True)}, additional=False), errors=("NOT_FOUND",),
    legacy=("GET /api/dataagent/knowledge/documents/{id}/candidates",),
)
def get_document(req: V1Request) -> dict[str, Any]:
    """读取一个文档版本。

    Args:
        req: 请求；``version_id`` 在路径里。

    Returns:
        ``document``：入库时保存的完整内容。

    Raises:
        ApiError: ``NOT_FOUND``，文档版本不存在。
    """
    document = documents.get_document(req.path_params["version_id"])
    if not document:
        raise _not_found("文档版本不存在")
    return {"document": document}


@route(
    "DELETE", "/v1/workspaces/{workspace_id}/knowledge/documents/{version_id}",
    operation_id="deleteKnowledgeDocument", summary="删除一个文档版本（它产出的候选先退役，审计事件保留）",
    tags=(TAG,), capability=CAP_WRITE, scope="workspace",
    response=Obj({
        "workspace_id": Str(), "version_id": Str(), "retired_candidates": Arr(Str()), "retire_failed": Arr(Str()),
    }, additional=False),
    errors=("NOT_FOUND",),
    legacy=("DELETE /api/dataagent/knowledge/documents/{id}",),
)
def delete_document(req: V1Request) -> dict[str, Any]:
    """删除一个文档版本。

    Args:
        req: 请求；``version_id`` 在路径里。

    Returns:
        ``version_id``、``retired_candidates``（随之退役的候选）和 ``retire_failed``（退役失败、
        仍然保留的候选）。

    Raises:
        ApiError: ``NOT_FOUND``，文档版本不存在。
    """
    version_id = req.path_params["version_id"]
    if documents.get_document(version_id) is None:
        raise _not_found("文档版本不存在")
    return _call(documents.delete_document, version_id)


def _import_body() -> dict[str, Any]:
    """导入接口共用的请求体字段：文档归属的数据源。"""
    return {
        "source_id": Str(default="", max_length=64, description="文档归属的数据源；不传表示不属于任何数据源"),
    }


@route(
    "POST", "/v1/workspaces/{workspace_id}/knowledge/documents:parse", operation_id="parseKnowledgeDocument",
    summary="解析导入目录里的一个文件并登记为文档版本", tags=(TAG,), capability=CAP_WRITE,
    scope="workspace", side_effects=True, success_status=201,
    body=Obj({
        "path": Str(required=True, description="文件路径；必须位于配置的导入目录内"),
        **_import_body(),
    }, additional=False),
    response=Obj({"version_id": Str(), "quality": Obj(additional=True)}, additional=True),
    errors=("VALIDATION_FAILED", *QUALITY_CODES.values()),
    legacy=("POST /api/dataagent/knowledge/documents/parse",),
)
def parse_document(req: V1Request) -> dict[str, Any]:
    """解析导入目录里的一个文件。内容相同的文件已经入库时直接返回已有的文档版本。

    Args:
        req: 请求；请求体带文件路径 ``path``，以及可选的 ``source_id``。

    Returns:
        入库后的文档：``version_id``、正文、证据片段、解析结构、质量结论等。

    Raises:
        ApiError: ``VALIDATION_FAILED`` 路径不在导入目录内、文件类型不支持或者 ``source_id``
            不可用；文档质量检查没通过时返回对应的文档质量错误码（422）。
    """
    return _call(documents.parse, req.body["path"], source_id=req.body["source_id"])


@route(
    "POST", "/v1/workspaces/{workspace_id}/knowledge/documents:upload", operation_id="uploadKnowledgeDocument",
    summary="上传一个文档（内容经 Base64 编码）并解析入库", tags=(TAG,), capability=CAP_WRITE,
    scope="workspace", side_effects=True, success_status=201, max_body_bytes=UPLOAD_MAX_BODY_BYTES,
    body=Obj({
        "file_name": Str(required=True, min_length=1, max_length=255),
        "content_base64": Str(required=True, description="文件内容的 Base64 编码；文件本身不超过 30 MiB"),
        **_import_body(),
    }, additional=False),
    response=Obj({"version_id": Str(), "quality": Obj(additional=True)}, additional=True),
    errors=("VALIDATION_FAILED", *QUALITY_CODES.values()),
    legacy=("POST /api/dataagent/knowledge/documents/upload",),
)
def upload_document(req: V1Request) -> dict[str, Any]:
    """上传一个文档并解析入库。内容相同的文件已经入库时直接返回已有的文档版本。

    Args:
        req: 请求；请求体带文件名 ``file_name``、Base64 编码的内容 ``content_base64``，
            以及可选的 ``source_id``。

    Returns:
        入库后的文档：``version_id``、正文、证据片段、解析结构、质量结论等。

    Raises:
        ApiError: ``PAYLOAD_TOO_LARGE`` 请求体超过 42 MiB；``VALIDATION_FAILED`` 文件名或内容不合法；
            文档质量检查没通过时返回对应的文档质量错误码（422）。
    """
    return _call(
        documents.upload_and_parse,
        req.body["file_name"],
        req.body["content_base64"],
        source_id=req.body["source_id"],
    )


_ADMISSION_ERRORS = (CONFIRMATION_REQUIRED.code, EXTRACTION_SCOPE_TOO_LARGE.code)


@route(
    "POST", "/v1/workspaces/{workspace_id}/knowledge/documents:extract", operation_id="extractKnowledgeDocuments",
    summary="提交后台批量抽取（请求立即返回，进度看文档列表）", tags=(TAG,), capability=CAP_WRITE,
    scope="workspace", side_effects=True, success_status=202,
    body=Obj({
        "version_ids": Arr(Str(), required=True),
        "estimate_fingerprint": Str(default="", description="确认估算后带上的估算指纹；首次提交不传"),
    }, additional=False),
    response=Obj({
        "workspace_id": Str(), "queued": Arr(Str()),
        "skipped": Arr(Obj({"version_id": Str(), "reason": Str()}, additional=False)),
    }, additional=False),
    errors=_ADMISSION_ERRORS,
    description=(
        "估算的模型调用量超过阈值时不开始抽取，返回 409：`CONFIRMATION_REQUIRED` 表示把响应里的 "
        "`details.estimate_fingerprint` 放进请求体重新提交即可；`EXTRACTION_SCOPE_TOO_LARGE` 表示"
        "需要拆分成多批提交。"
    ),
    legacy=("POST /api/dataagent/knowledge/documents/extract",),
)
def extract_documents(req: V1Request) -> dict[str, Any]:
    """提交后台批量抽取。

    Args:
        req: 请求；请求体带文档版本 ``version_ids``，以及确认估算后的 ``estimate_fingerprint``。

    Returns:
        ``queued``：已入队的文档版本；``skipped``：没有入队的文档版本及原因
        （``not_found``、``already_running`` 或 ``already_complete``）。

    Raises:
        ApiError: ``CONFIRMATION_REQUIRED`` 或 ``EXTRACTION_SCOPE_TOO_LARGE``，抽取没有开始。
    """
    return _call(
        extraction_jobs.submit_extraction,
        list(req.body["version_ids"]),
        estimate_fingerprint=req.body["estimate_fingerprint"],
    )


@route(
    "POST", "/v1/workspaces/{workspace_id}/knowledge/documents/{version_id}:extract",
    operation_id="extractKnowledgeDocument", summary="同步抽取一个文档版本的知识候选",
    tags=(TAG,), capability=CAP_WRITE, scope="workspace", side_effects=True,
    body=Obj({"estimate_fingerprint": Str(default="")}, additional=False),
    response=Obj({
        "version_id": Str(), "candidates": Arr(_ASSET), "invalid_candidates": Arr(Any_()), "status": Str(),
        "candidate_count": Int(),
    }, additional=True),
    errors=("NOT_FOUND", "VALIDATION_FAILED", *_ADMISSION_ERRORS, QUALITY_CODES["document_quality_blocked"]),
    legacy=("POST /api/dataagent/knowledge/documents/{id}/candidates/extract",),
)
def extract_document(req: V1Request) -> dict[str, Any]:
    """同步抽取一个文档版本的知识候选，请求会一直占到抽取结束。

    Args:
        req: 请求；``version_id`` 在路径里，请求体可以带确认估算后的 ``estimate_fingerprint``。

    Returns:
        ``candidates``：抽取出的候选；``invalid_candidates``：模型给出但没有通过校验的条目；
        以及 ``status``、``candidate_count`` 等抽取情况。

    Raises:
        ApiError: ``NOT_FOUND`` 文档版本不存在；``CONFIRMATION_REQUIRED`` 或 ``EXTRACTION_SCOPE_TOO_LARGE``
            抽取没有开始；``DOCUMENT_QUALITY_BLOCKED`` 文档的质量结论是不通过。
    """
    version_id = req.path_params["version_id"]
    if documents.get_document(version_id) is None:
        raise _not_found("文档版本不存在")
    return _call(documents.extract_candidates, version_id, estimate_fingerprint=req.body["estimate_fingerprint"])


# ---------------------------------------------------------------------------
# 接口：已退役条目的清理、知识派生任务
# ---------------------------------------------------------------------------


_RETIRED_SOURCE = Obj({"document_version_id": Str(), "name": Str(), "count": Int()}, additional=False)


@route(
    "GET", "/v1/workspaces/{workspace_id}/knowledge/retired/sources",
    operation_id="listRetiredKnowledgeSources", summary="按来源文档聚合已退役的条目（供按文档清理）",
    tags=(TAG,), capability=CAP_READ, scope="workspace", listed=True, page_size=(200, 500),
    response=Obj({"workspace_id": Str(), "items": Arr(_RETIRED_SOURCE), "next_page_token": Str(), "total": Int()},
                 additional=False),
    legacy=("GET /api/dataagent/knowledge/retired/sources",),
)
def list_retired_sources(req: V1Request) -> dict[str, Any]:
    """按来源文档聚合已退役的条目，按条数从多到少。人工退役的条目没有来源文档，不出现在这里。

    Args:
        req: 请求；分页由 ``page_size``、``page_token`` 控制。

    Returns:
        ``items``：每个来源文档一项（``document_version_id``、``name``、``count``），以及
        ``next_page_token`` 和 ``total``。
    """
    with translated():
        rows = store.retired_sources()
    return paginate(rows, req.pager)


@route(
    "POST", "/v1/workspaces/{workspace_id}/knowledge/retired:purge", operation_id="purgeRetiredKnowledgeAssets",
    summary="物理清理已退役的条目（审计事件保留）", tags=(TAG,), capability=CAP_ADMIN, scope="workspace",
    side_effects=True,
    body=Obj({
        "older_than_days": Int(ge=0, description="只清理退役超过这么多天的条目"),
        "document_version_id": Str(default="", description="只清理这个来源文档版本的条目"),
        "all": Bool(default=False, description="清理全部已退役条目"),
    }, additional=False),
    response=Obj({"workspace_id": Str(), "deleted": Int(), "asset_ids": Arr(Str())}, additional=False),
    errors=("VALIDATION_FAILED",),
    legacy=("POST /api/dataagent/knowledge/retired/purge",),
)
def purge_retired(req: V1Request) -> dict[str, Any]:
    """物理清理已退役的条目。三个条件至少要给一个，防止误清空整个工作空间。

    Args:
        req: 请求；请求体带 ``older_than_days``、``document_version_id``、``all`` 中的至少一个。

    Returns:
        ``deleted``：清理的条数；``asset_ids``：被清理的编号（最多 200 个）。

    Raises:
        ApiError: ``VALIDATION_FAILED``，三个条件都没有给。
    """
    body = req.body
    return _call(
        store.purge_retired,
        older_than_days=body.get("older_than_days"),
        document_version_id=str(body.get("document_version_id") or ""),
        purge_all=bool(body.get("all")),
    )


#: 派生任务已经转去后台执行（或者本来就在跑）时的提交结果；其余结果是当场给出的结论，按 200 返回
_DERIVATION_RUNNING = frozenset({"queued", "already_running"})


@route(
    "POST", "/v1/workspaces/{workspace_id}/knowledge/schema-enrichment:run",
    operation_id="runKnowledgeDerivation", summary="提交或重试知识派生任务（按表列名字派生候选，再由模型补充定义）",
    tags=(TAG,), capability=CAP_WRITE, scope="workspace", side_effects=True, success_status=202,
    also_returns=(200,),
    body=Obj({"source_id": Str(default="", max_length=64)}, additional=False),
    response=Obj({
        "status": Str(description="queued、already_running、superseded 或 not_applicable"),
        "knowledge_derivation": Obj(additional=True),
    }, additional=True),
    errors=("SOURCE_NOT_FOUND", "SOURCE_DISABLED", "QUERY_VALIDATION_FAILED", "CAPABILITY_UNSUPPORTED"),
    description=(
        "任务转去后台执行（或者本来就在跑）时返回 202；`superseded`、`not_applicable` 这类当场就有"
        "结论的结果返回 200。"
    ),
    legacy=("POST /api/dataagent/knowledge/schema-enrichment/run",),
)
def run_derivation(req: V1Request) -> dict[str, Any]:
    """提交知识派生任务。同一个数据源上已有任务在跑时不重复提交。

    Args:
        req: 请求；请求体带 ``source_id``（空字符串表示工作空间当前选定的数据源）。

    Returns:
        ``status`` 是提交结果，``knowledge_derivation`` 是任务的当前状态。``queued``（已入队）、
        ``already_running``（已有任务在跑）说明任务在后台，这次响应是 202；``superseded``（被新的
        提交取代）、``not_applicable``（这个数据源不需要派生）是当场给出的结论，这次响应是 200。

    Raises:
        ApiError: ``SOURCE_NOT_FOUND`` 数据源不存在；``SOURCE_DISABLED`` 数据源已停用；
            ``QUERY_VALIDATION_FAILED`` 没有给 ``source_id``；``CAPABILITY_UNSUPPORTED``
            数据源不支持这项操作。
    """
    workspace_id = req.workspace_id
    source_id = str(req.body.get("source_id") or "")
    with translated():
        submitted = schema_enrichment.submit(workspace_id, source_id=source_id)
    # 声明的成功状态码是 202；当场就有结论的提交不算「已接受、待处理」，按 200 返回
    if submitted.get("status") not in _DERIVATION_RUNNING:
        req.response_status = 200
    return {**submitted,
            "knowledge_derivation": schema_enrichment.derivation_status(workspace_id, source_id)}


@route(
    "POST", "/v1/workspaces/{workspace_id}/knowledge/schema-enrichment:cancel",
    operation_id="cancelKnowledgeDerivation", summary="请求取消运行中的知识派生任务（当前表完成后停止）",
    tags=(TAG,), capability=CAP_WRITE, scope="workspace", side_effects=True, success_status=202,
    body=Obj({"source_id": Str(default="", max_length=64)}, additional=False),
    response=Obj({"status": Str(), "knowledge_derivation": Obj(additional=True)}, additional=True),
    legacy=("POST /api/dataagent/knowledge/schema-enrichment/cancel",),
)
def cancel_derivation(req: V1Request) -> dict[str, Any]:
    """请求取消知识派生任务。已经完成的部分保留，重试时从断点续跑。

    Args:
        req: 请求；请求体带 ``source_id``。

    Returns:
        ``status``：``cancelling``（已标记取消）或 ``not_running``（没有正在运行的任务）；
        ``knowledge_derivation``：任务的当前状态。
    """
    workspace_id = req.workspace_id
    source_id = str(req.body.get("source_id") or "")
    with translated():
        cancelled = schema_enrichment.cancel(workspace_id, source_id)
    return {**cancelled,
            "knowledge_derivation": schema_enrichment.derivation_status(workspace_id, source_id)}
