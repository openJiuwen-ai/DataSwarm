# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""/v1 的业务术语接口：术语的增删改查、批量导入、检索和投影重建。

术语是业务名词的标准说法和定义。这里的接口只做编排和翻译，业务仍在 ``engine/glossary/``：
``db`` 读写术语表（唯一真相源），``recall`` 做三级检索，``sync`` 维护图和向量两个投影，``release_view``
做固定版本的消费检索。写入术语后同步更新投影；投影失败不回滚表的写入，状态随响应透出。

读面分两类（G5）：``glossary:resolve`` 是**知识消费**接口——必须显式带 ``release_id``，
从 Release 固定内容检索（别名精确 + 文本模糊，向量通道按版本隔离原则降级）；术语
列表/详情是**编辑面**，读 Working Copy 实时状态（今天的调用方是术语管理页）。

新建术语先和已有术语消歧：候选和既有术语冲突时返回 ``409 DISAMBIGUATION_CONFLICT``，并带上可以展示给
用户的候选；自动消歧需要的模型不可用时返回 ``503 SEMANTIC_UNAVAILABLE``，术语不入库。
"""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Callable
from typing import Any

from ....engine.glossary import db, recall, sync
from ....engine.knowledge import conflict_judge
from ..errors import NOT_FOUND, VALIDATION_FAILED, ApiError, define
from ..mapping import translated
from ..paging import paginate
from ..request import V1Request
from ..router import route
from ..schema import Any_, Arr, Bool, Int, Num, Obj, Str

logger = logging.getLogger(__name__)

TAG = "glossary"
CAP_READ = "glossary:read"
CAP_WRITE = "glossary:write"
#: 重建整个投影是运维兜底操作，单独一个能力
CAP_ADMIN = "glossary:admin"

DISAMBIGUATION_CONFLICT = define("DISAMBIGUATION_CONFLICT", 409, "候选术语与既有术语冲突，未入库")
SEMANTIC_UNAVAILABLE = define(
    "SEMANTIC_UNAVAILABLE", 503, "消歧需要的模型不可用，未入库；可以改用人工消歧", retryable=True
)

_CONFLICT_MESSAGE = "候选术语与既有术语冲突，未入库；请编辑后重试或切换人工消歧"
_UNAVAILABLE_MESSAGE = "模型不可用，未入库；可切换人工消歧后重试"
#: 新建术语的消歧方式：auto 调用模型判定，manual 只做确定性的同名与别名检查
_CREATE_MODES = ("auto", "manual")
#: 创建术语时请求体里可以带、并且会写进术语行的字段；编号由服务端生成
_TERM_FIELDS = ("name", "definition", "synonyms", "scope", "owner", "tags", "source")


# ---------------------------------------------------------------------------
# 请求体和响应的形状
# ---------------------------------------------------------------------------

_TERM = Obj({
    "term_id": Str(),
    "name": Str(description="术语名，最多 200 个字符"),
    "definition": Str(description="定义，最多 4000 个字符"),
    "synonyms": Str(description="别名，JSON 数组文本（存储列原样返回）"),
    "synonyms_list": Arr(Str(), description="解析后的别名列表"),
    "scope": Obj({}, additional=True, description=(
        "适用范围：source_ids、table_ids、column_ids 等来源列表，以及由此推导的 physical_associations"
    )),
    "scope_json": Str(description="适用范围的 JSON 文本（存储列原样返回）"),
    "status": Str(enum=("active", "inactive", "deprecated"), description=(
        "inactive 是所属数据源被停用后的临时状态；deprecated 是人工废弃"
    )),
    "owner": Str(), "source": Str(description="来源：manual、import 等"), "tags": Str(),
    "fingerprint": Str(description="名称、定义和别名的摘要"),
    "physical_associations_invalid": Bool(description="为 true 表示范围内的来源已经失效，关联不能再用"),
    "created_at": Str(), "updated_at": Str(),
}, additional=True)
_SYNC = Obj({
    "graph": Obj({"status": Str(), "reason": Str()}, additional=True, description="图投影的同步结果"),
    "vector": Obj({"status": Str(), "reason": Str()}, additional=True, description="向量投影的同步结果"),
}, additional=True, description="两个投影各自的同步状态；失败不影响术语写入")
_VERDICT = Obj({
    "term_id": Str(), "name": Str(), "definition": Str(),
    "qualified_name": Str(description="优先展示「表.列」形态的限定名"),
    "tier": Str(description="判定依据的档位：exact、fuzzy、semantic 等"),
    "relation": Str(description="与候选的关系：conflict、close_match 等"),
    "confidence": Num(), "reason": Str(),
}, additional=True, description="与候选相关的一条既有术语；不含给模型的 action")
_CREATE = Obj({
    "term": _TERM, "sync": _SYNC,
    "disambiguation": Obj({
        "mode": Str(enum=_CREATE_MODES), "decision": Str(description="created"),
        "warnings": Arr(_VERDICT, description="创建了，但和这些既有术语相近，提示用户复核"),
    }, additional=False),
    "workspace_id": Str(),
}, additional=False)
_UPDATE = Obj({"term": _TERM, "sync": _SYNC, "workspace_id": Str()}, additional=False)
_IMPORT_ITEM = Obj({
    "term": Str(description="术语名；与 name 二选一"), "name": Str(description="术语名；与 term 二选一"),
    "definition": Str(description="定义"), "defenition": Str(description="定义（兼容的拼写）"),
    "synonyms": Any_(description="别名：字符串数组，或逗号分隔、JSON 数组形式的字符串"),
    "owner": Str(), "tags": Str(),
}, additional=True, description="一条待导入的术语；单条失败不阻断整批")
_IMPORT = Obj({
    "imported": Int(description="新建的条数"), "updated": Int(description="按名称命中后更新的条数"),
    "failed": Arr(Obj({"index": Int(), "name": Str(), "reason": Str()}, additional=True),
                  description="失败的条目及其原因"),
    "sync": Obj({}, additional=True, description="导入后做一次全量对账的结果"),
    "workspace_id": Str(),
}, additional=False)
_MATCH = Obj({
    "term": Obj({
        "term_id": Str(), "name": Str(), "definition": Str(), "synonyms_list": Arr(Str()), "status": Str(),
        "updated_at": Str(), "scope": Obj({}, additional=True),
    }, additional=False),
    "qualified_name": Str(description="限定名：优先「表.列」，没有范围时是术语名"),
    "source": Obj({
        "source_ids": Arr(Str()), "table_ids": Arr(Str()), "column_ids": Arr(Str()),
    }, additional=False, description="命中术语所属的来源"),
    "score": Num(), "match_type": Str(enum=("alias", "vector", "like"), description="胜出的通道"),
    "matched_text": Str(description="命中的别名或用于比较的术语文本"),
    "matched_token": Str(description="问句里被精确命中的那段文本；非精确命中时为空"),
    "emb_via": Str(description="向量比较用的是哪一段查询文本"),
    "scores": Obj({"alias": Num(), "vector": Num(), "like": Num()}, additional=False),
}, additional=False)
_RESOLVE = Obj({
    "query": Str(),
    "degraded": Bool(description="为 true 表示向量通道没有跑成（未配置、索引为空、维度不符或嵌入失败）"),
    "query_vectors": Arr(Str(), description="用来比较的查询文本"),
    "matches": Arr(_MATCH), "warnings": Arr(Str(), description="降级原因，例如 emb_index_empty"),
    "workspace_id": Str(),
}, additional=False)


def _call(function: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """调用术语库的业务函数，并把它抛出的失败翻译成稳定错误。

    Args:
        function: ``engine/glossary`` 里的业务函数。
        *args: 传给它的位置参数。
        **kwargs: 传给它的关键字参数。

    Returns:
        业务函数的返回值，不做加工。

    Raises:
        ApiError: 业务失败。名称、定义或别名不合法是 ``422 VALIDATION_FAILED``，说明用业务层的原话；
            没有权限是 ``403 ACCESS_DENIED``；工作空间和数据源的失败沿用各自的稳定码。
    """
    try:
        with translated():
            return function(*args, **kwargs)
    except (TypeError, ValueError) as exc:
        raise ApiError(VALIDATION_FAILED.code, str(exc)) from exc


# ---------------------------------------------------------------------------
# 新建术语的消歧：候选构造、模型探测、判定结果展示、审计
# ---------------------------------------------------------------------------


def _sha256(text: str) -> str:
    return hashlib.sha256(str(text or "").encode("utf-8")).hexdigest()


def _candidate_from(payload: dict) -> dict:
    """把请求体投影成判定器候选（名称、定义、别名、适用范围）。

    Args:
        payload: 创建术语的参数。

    Returns:
        判定器需要的四个字段。

    Raises:
        ValueError: 别名或适用范围解析失败。
    """
    return {
        "term_id": str(payload.get("term_id") or ""),
        "name": str(payload.get("name") or "").strip(),
        "definition": str(payload.get("definition") or "").strip(),
        "synonyms_list": db.parse_synonyms(payload.get("synonyms")),
        "scope": db.parse_scope(payload.get("scope")),
    }


def _semantic_preflight() -> str:
    """自动消歧的前置探测：嵌入和对话模型的配置是否可用（不发起请求）。

    Returns:
        ``""`` 表示可用；``"embedding"`` / ``"llm"`` 是不可用的那一面。探测本身出错按不可用处理。
    """
    try:
        from ....engine.metrics import embedding

        if not embedding.emb_available():
            return "embedding"
    except Exception as exc:  # noqa: BLE001 —— 探测失败按不可用处理
        logger.warning("[glossary][warn] embedding 探测失败: %s: %s", type(exc).__name__, exc)
        return "embedding"
    try:
        from ....engine.metrics import llm

        if not getattr(llm, "LLM_AVAILABLE", False):
            return "llm"
        config = llm.load_llm_config() or {}
        if not all(config.get(key) for key in ("model_name", "api_base", "api_key")):
            return "llm"
    except Exception as exc:  # noqa: BLE001 —— 配置读不到按不可用处理
        logger.warning("[glossary][warn] LLM 配置探测失败: %s: %s", type(exc).__name__, exc)
        return "llm"
    return ""


def _qualified_name(term: dict) -> str:
    """既有术语的限定名：取范围内第一列，展示成「表.列」；没有列时为空。"""
    scope = term.get("scope")
    columns = scope.get("column_ids") if isinstance(scope, dict) else None
    if not isinstance(columns, (list, tuple)) or not columns:
        return ""
    return recall.human_qualified_name(str(columns[0]))


def _verdict_payload(verdict: conflict_judge.RelationVerdict, others_by_id: dict[str, dict]) -> dict:
    """把一条判定结果整理成给页面展示的候选：只留展示字段，不给模型的 action。"""
    other = others_by_id.get(verdict.other_id) or {}
    return {
        "term_id": verdict.other_id,
        "name": str(other.get("name") or ""),
        "definition": str(other.get("definition") or ""),
        "qualified_name": _qualified_name(other),
        "tier": verdict.tier,
        "relation": verdict.relation,
        "confidence": verdict.confidence,
        "reason": verdict.reason,
    }


def _audit_summary(items: list[dict]) -> list[dict]:
    """审计摘要：只留判定三元组和编号，不落名称和定义的正文。"""
    return [
        {
            "term_id": item.get("term_id", ""),
            "tier": item.get("tier", ""),
            "relation": item.get("relation", ""),
            "confidence": item.get("confidence", 0.0),
        }
        for item in items
    ]


def _record_create_event(asset_id: str, action: str, payload: dict) -> None:
    """尽最大努力写审计事件：失败只记日志，不阻断创建。"""
    try:
        from ....engine.knowledge import store as knowledge_store

        knowledge_store.record_event(asset_id, action, "glossary-create", payload)
    except Exception as exc:  # noqa: BLE001 —— 审计失败不得影响主流程
        logger.warning(
            "[glossary][warn] 消歧审计事件写入失败 action=%s asset_id=%s: %s: %s",
            action, asset_id, type(exc).__name__, exc,
        )


def _base_audit_payload(
    *, mode: str, decision: str, name: str, definition: str, candidate_only: bool = False,
) -> dict:
    """审计事件的公共部分：方式、结论、名称和定义的摘要（不落正文）。"""
    payload: dict = {
        "mode": mode,
        "decision": decision,
        "name_sha256": _sha256(name),
        "definition_sha256": _sha256(definition),
    }
    if candidate_only:
        payload["candidate_only"] = True
    return payload


def _create(body: dict) -> dict:
    """按消歧方式判定后创建术语。

    Args:
        body: 校验过的请求体。

    Returns:
        ``{"term", "sync", "disambiguation"}``。

    Raises:
        ApiError: ``DISAMBIGUATION_CONFLICT`` 候选与既有术语冲突；``SEMANTIC_UNAVAILABLE`` 自动消歧的模型
            不可用；``VALIDATION_FAILED`` 名称、定义、别名或适用范围不合法。
    """
    mode = str(body["disambiguation_mode"])
    payload = {key: body[key] for key in _TERM_FIELDS if key in body}
    candidate_id = db.new_term_id()
    payload["term_id"] = candidate_id
    payload.setdefault("source", "manual")  # 候选的来源记为手工录入
    candidate = _candidate_from(payload)
    others = db.list_terms(status="active")

    verdicts: list[conflict_judge.RelationVerdict] = []
    if mode == "auto" and others:
        # 已有术语时才探测模型并做语义判定；首个术语直接创建
        reason = _semantic_preflight()
        if reason:
            audit = _base_audit_payload(
                mode=mode, decision=conflict_judge.Decision.SEMANTIC_UNAVAILABLE.value,
                name=candidate["name"], definition=candidate["definition"], candidate_only=True,
            )
            audit["degraded_reason"] = reason
            _record_create_event(candidate_id, "glossary_term_create_blocked", audit)
            raise ApiError(SEMANTIC_UNAVAILABLE.code, _UNAVAILABLE_MESSAGE, {"reason": reason})
        verdicts = conflict_judge.judge_relation(candidate, others, semantic_required=True)
    elif mode == "manual":
        # 人工消歧只做同名的精确和模糊检查，不调用模型
        verdicts = conflict_judge.judge_relation(candidate, others, deterministic_only=True)

    decision = conflict_judge.decide_create(verdicts, mode)
    others_by_id = {str(other.get("term_id") or other.get("id") or ""): other for other in others}
    if decision is conflict_judge.Decision.BLOCKED:
        suggestions = [
            _verdict_payload(verdict, others_by_id)
            for verdict in verdicts
            if verdict.other_id and (
                verdict.relation in {"conflict", "exact_match"}
                or verdict.action != "allow"
                or (verdict.relation == "close_match" and verdict.confidence >= 0.8)
            )
        ]
        audit = _base_audit_payload(
            mode=mode, decision=decision.value, name=candidate["name"], definition=candidate["definition"],
            candidate_only=True,
        )
        audit["suggestions"] = _audit_summary(suggestions)
        _record_create_event(candidate_id, "glossary_term_create_blocked", audit)
        raise ApiError(DISAMBIGUATION_CONFLICT.code, _CONFLICT_MESSAGE, {
            "mode": mode, "decision": decision.value, "suggestions": suggestions,
        })
    if decision is conflict_judge.Decision.SEMANTIC_UNAVAILABLE:
        degraded = next((verdict for verdict in verdicts if verdict.degraded), None)
        # 运行时嵌入失败会合成一条没有对方编号的降级判定；其余情况是模型终审不可用
        reason = "embedding" if degraded is not None and not degraded.other_id else "llm"
        audit = _base_audit_payload(
            mode=mode, decision=decision.value, name=candidate["name"], definition=candidate["definition"],
            candidate_only=True,
        )
        audit["degraded_reason"] = reason
        _record_create_event(candidate_id, "glossary_term_create_blocked", audit)
        raise ApiError(SEMANTIC_UNAVAILABLE.code, _UNAVAILABLE_MESSAGE, {"reason": reason})

    term = db.create_term(payload)
    sync_result = sync.publish_term(term)
    if mode == "auto":
        warned = [
            verdict for verdict in verdicts
            if verdict.relation in {"close_match", "broad", "narrow"} and not verdict.degraded
        ]
    else:
        warned = [verdict for verdict in verdicts if verdict.tier == "fuzzy"]
    warnings = [_verdict_payload(verdict, others_by_id) for verdict in warned]
    audit = _base_audit_payload(
        mode=mode, decision=decision.value, name=candidate["name"], definition=candidate["definition"],
    )
    audit["warnings"] = _audit_summary(warnings)
    _record_create_event(str(term["term_id"]), "glossary_term_create", audit)
    return {
        "term": term,
        "sync": sync_result,
        "disambiguation": {"mode": mode, "decision": decision.value, "warnings": warnings},
    }


def _publish(term: dict | None, *, deleted: bool = False) -> dict:
    """返回修改或删除后的术语和它的投影同步结果；术语不存在时是 404。"""
    if not term:
        raise ApiError(NOT_FOUND.code, "术语不存在")
    return {"term": term, "sync": sync.publish_term(term, deleted=deleted)}


# ---------------------------------------------------------------------------
# 接口
# ---------------------------------------------------------------------------


@route(
    "GET", "/v1/workspaces/{workspace_id}/glossary/terms", operation_id="listGlossaryTerms",
    summary="分页列出术语", tags=(TAG,), scope="workspace", capability=CAP_READ, listed=True,
    page_size=(50, 500),
    query={
        "keyword": Str(default="", description="按名称、别名或定义过滤"),
        "status": Str(default="", enum=("", "active", "inactive", "deprecated"),
                      description="按状态筛选；不传表示除已废弃以外的全部"),
        "include_deprecated": Bool(default=False, description="是否包含已废弃的术语"),
        "include_inactive": Bool(default=False, description="是否包含所属数据源已停用的术语"),
    },
    response=Obj({
        "items": Arr(_TERM), "next_page_token": Str(), "total": Int(description="符合筛选条件的术语数"),
        "workspace_id": Str(),
    }, additional=False),
    legacy=("GET /api/dataagent/glossary/terms",),
)
def list_terms(req: V1Request) -> dict:
    """按关键词和状态分页列出术语；默认不返回已废弃和未激活的术语。"""
    params = req.params
    rows = _call(
        db.list_terms, params["keyword"] or None, params["status"] or None, params["include_deprecated"],
        include_inactive=params["include_inactive"],
    )
    # 「未激活」是读完登记后算出来的状态，SQL 里表达不了：先过滤完再按游标切片
    return paginate(rows, req.pager)


@route(
    "GET", "/v1/workspaces/{workspace_id}/glossary/terms/{term_id}", operation_id="getGlossaryTerm",
    summary="读取一个术语", tags=(TAG,), scope="workspace", capability=CAP_READ,
    response=Obj({**_TERM.properties, "vector_count": Int(description="这个术语在向量投影里的条数")},
                 additional=True),
    errors=("NOT_FOUND",),
    legacy=("GET /api/dataagent/glossary/terms/{id}",),
)
def get_term(req: V1Request) -> dict:
    """读取术语；所属数据源停用后状态显示为 inactive。"""
    term_id = req.path_params["term_id"]
    term = _call(db.get_term, term_id)
    if not term:
        raise ApiError(NOT_FOUND.code, "术语不存在")
    return {**term, "vector_count": sync.vector_count(term["term_id"])}


@route(
    "GET", "/v1/workspaces/{workspace_id}/glossary:resolve", operation_id="resolveGlossary",
    summary="检索术语：精确别名、向量相似、名称与定义的模糊匹配三路一起查",
    tags=(TAG,), scope="workspace", capability=CAP_READ, release="optional",
    query={
        "release_id": Str(default="", description="固定读取的语义版本；缺省时实时读 Working Copy（个人实例默认活读；企业实例 DATASWARM_REQUIRE_RELEASE 拒绝无版本请求）"),
        "q": Str(required=True, description="自然语言的问题或文本"),
        "limit": Int(default=10, ge=1, description="最多返回的条数；超过 50 时按 50 处理"),
    },
    response=_RESOLVE, errors=("VALIDATION_FAILED", "RELEASE_REQUIRED_STRICT", "OBJECT_STORAGE_UNAVAILABLE"),
    description=(
        "只返回生效中的术语。向量通道没有跑成时 matches 仍然可用，degraded 为 true 并给出 warnings。"
        "固定版本模式只读取该 Release 自己的向量索引；索引缺失、损坏或维度漂移时降级为词法通道，"
        "绝不回退 Working Copy 或其他版本索引。Release 内容对象不可用返回 503。"
        "不带 release_id 时按 Working Copy 实时检索（F_44）：会话未绑定版本时默认活读，"
        "此时向量走术语表的实时索引。"
    ),
    legacy=("GET /api/dataagent/glossary/resolve",),
)
def resolve(req: V1Request) -> dict:
    """按问题检索术语，返回每个命中的通道和分数（固定版本两路召回 + 向量降级；无版本时实时检索）。"""
    from ....engine.release import context
    with context.pinned(req.release_id, workspace_id=req.workspace_id):
        return _call(recall.resolve, req.params["q"], req.params["limit"])


@route(
    "POST", "/v1/workspaces/{workspace_id}/glossary/terms", operation_id="createGlossaryTerm",
    summary="新建术语：先和既有术语消歧，再入库并同步投影", tags=(TAG,), scope="workspace",
    capability=CAP_WRITE, side_effects=True, success_status=201,
    body=Obj({
        "name": Str(required=True, description="术语名，不能为空，最多 200 个字符"),
        "definition": Str(required=True, description="定义，不能为空，最多 4000 个字符"),
        "synonyms": Any_(description="别名：字符串数组，或逗号分隔、JSON 数组形式的字符串"),
        "scope": Obj({}, additional=True, nullable=True, description="适用范围：source_ids、table_ids、column_ids 等"),
        "owner": Str(default="", description="归属人"), "tags": Str(default="", description="标签"),
        "source": Str(default="manual", description="来源标记"),
        "disambiguation_mode": Str(default="manual", enum=_CREATE_MODES, description=(
            "auto 调用模型判断和既有术语的关系；manual（默认）只做同名的精确和模糊检查"
        )),
    }, additional=False),
    response=_CREATE, errors=("VALIDATION_FAILED", "DISAMBIGUATION_CONFLICT", "SEMANTIC_UNAVAILABLE"),
    description=(
        "编号由服务端生成。候选与既有术语冲突返回 `DISAMBIGUATION_CONFLICT`，`details.suggestions` "
        "是可以展示给用户的既有术语；自动消歧需要的模型不可用返回 `SEMANTIC_UNAVAILABLE`，"
        "`details.reason` 说明是 embedding 还是 llm。两种情况术语都没有入库。"
    ),
    legacy=("POST /api/dataagent/glossary/terms",),
)
def create_term(req: V1Request) -> dict:
    """新建术语；创建成功时 `disambiguation.warnings` 列出与之相近的既有术语。"""
    return _call(_create, dict(req.body))


@route(
    "PATCH", "/v1/workspaces/{workspace_id}/glossary/terms/{term_id}", operation_id="updateGlossaryTerm",
    summary="修改术语的名称、定义、别名、归属人或标签", tags=(TAG,), scope="workspace", capability=CAP_WRITE,
    body=Obj({
        "name": Str(description="术语名，不能为空，最多 200 个字符"),
        "definition": Str(description="定义，不能为空，最多 4000 个字符"),
        "synonyms": Any_(description="别名：字符串数组，或逗号分隔、JSON 数组形式的字符串；传了就整体替换"),
        "owner": Str(), "tags": Str(),
    }, additional=False),
    response=_UPDATE, errors=("NOT_FOUND", "VALIDATION_FAILED"),
    description="只改请求体里带的字段。名称或别名和其他术语冲突时返回 `VALIDATION_FAILED`。",
    legacy=("POST /api/dataagent/glossary/terms/{id}/update",),
)
def update_term(req: V1Request) -> dict:
    """修改术语并同步投影。"""
    updated = _call(db.update_term, req.path_params["term_id"], dict(req.body))
    return _publish(updated)


@route(
    "DELETE", "/v1/workspaces/{workspace_id}/glossary/terms/{term_id}", operation_id="deleteGlossaryTerm",
    summary="废弃术语（软删除）", tags=(TAG,), scope="workspace", capability=CAP_WRITE,
    response=_UPDATE, errors=("NOT_FOUND",),
    description="状态改成 deprecated，记录保留；图投影写墓碑，向量删除。",
    legacy=("POST /api/dataagent/glossary/terms/{id}/delete",),
)
def delete_term(req: V1Request) -> dict:
    """废弃术语；默认的列表和检索不再返回它。"""
    return _publish(db.delete_term(req.path_params["term_id"]), deleted=True)


@route(
    "POST", "/v1/workspaces/{workspace_id}/glossary/terms:import", operation_id="importGlossaryTerms",
    summary="批量导入术语：按名称幂等，单条失败不阻断整批", tags=(TAG,), scope="workspace",
    capability=CAP_WRITE, side_effects=True,
    body=Obj({
        "items": Arr(_IMPORT_ITEM, required=True, min_length=1, description="待导入的术语"),
    }, additional=False),
    response=_IMPORT, errors=("VALIDATION_FAILED",),
    description="名称命中已有术语时更新它，否则新建。导入完成后做一次投影对账，结果放在 `sync`。",
    legacy=("POST /api/dataagent/glossary/terms/import",),
)
def import_terms(req: V1Request) -> dict:
    """批量导入术语，并对账投影。"""
    result = _call(db.import_terms, req.body["items"])
    result["sync"] = sync.reconcile()
    return result


@route(
    "POST", "/v1/workspaces/{workspace_id}/glossary:reindex", operation_id="reindexGlossary",
    summary="重建术语的两个投影（运维兜底）", tags=(TAG,), scope="workspace", capability=CAP_ADMIN,
    side_effects=True, body=Obj({}, additional=False),
    response=Obj({
        "workspace": Str(), "terms": Int(description="参与重建的术语数"),
        "graph": Obj({"status": Str(), "reason": Str()}, additional=True),
        "vector": Obj({"status": Str(), "rebuilt": Int(), "removed": Int(), "reason": Str()}, additional=True),
        "metric_reproject": Obj({}, additional=True, description="术语图重建后补跑的指标重投影结果"),
        "vector_errors": Arr(Obj({}, additional=True), description="重建失败的术语及原因"),
    }, additional=True),
    description="向量投影清空重灌，图投影整体替换。图和向量互不阻塞，各自的失败记在各自的状态里。",
    legacy=("POST /api/dataagent/glossary/reindex",),
)
def reindex(req: V1Request) -> dict:
    """重建当前工作空间的术语投影。"""
    return sync.reindex()
