# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""glossary/api.py —— 术语库 HTTP API（/api/dataagent/glossary）。

对齐 builder/controller.py 的 is_route/_split/_read_body 模式。底层 HTTP
网关只把 GET/POST 分发进 dataagent（app_web.py do_PUT/do_DELETE 仅走代理），
更新与软删用 POST 子动作表达。

写路径钩子（方案 P0 §7.1）：单条 CRUD 落库后调 sync.publish_term 实时同步
双投影；import 后走一次 reconcile（幂等批量对账）。sync 状态随响应透出，
不影响写操作的成功语义。
"""

from __future__ import annotations

import hashlib
import json
import logging
from urllib.parse import unquote

from ..knowledge import conflict_judge
from . import db, recall, sync

logger = logging.getLogger(__name__)

_PREFIX = "/api/dataagent/glossary"

#: 新建术语的消歧方式（缺省 manual；方案 §3.2.1）
_CREATE_MODES = {"auto", "manual"}


def is_route(path: str) -> bool:
    """Return whether a path belongs to glossary APIs."""
    return path.startswith(_PREFIX)


def _split(path: str) -> list[str]:
    return path[len(_PREFIX) :].rstrip("/").split("/")


def _read_body(handler) -> dict | None:
    try:
        length = int(handler.headers.get("Content-Length", "0") or "0")
    except ValueError:
        return None
    if not length:
        return {}
    try:
        body = json.loads(handler.rfile.read(length).decode("utf-8"))
    except ValueError:
        return None
    return body if isinstance(body, dict) else None


# ==========================================================================
# 新建术语消歧（方案 §3.2.1 v4）：候选构造 / 前置探测 / 决策映射 / 审计
# ==========================================================================


def _sha256(text: str) -> str:
    return hashlib.sha256(str(text or "").encode("utf-8")).hexdigest()


def _candidate_from(payload: dict) -> dict:
    """把请求体投影成判定器候选（名称/定义/别名/scope；零网络）。

    Raises:
        ValueError: synonyms/scope 解析失败（API 层转 400）。
    """
    return {
        "term_id": str(payload.get("term_id") or ""),
        "name": str(payload.get("name") or "").strip(),
        "definition": str(payload.get("definition") or "").strip(),
        "synonyms_list": db.parse_synonyms(payload.get("synonyms")),
        "scope": db.parse_scope(payload.get("scope")),
    }


def _semantic_preflight() -> str:
    """auto 前置探测：embedding 与 LLM 配置是否可用（不发起请求）。

    Returns:
        ``""`` 可用；``"embedding"`` / ``"llm"`` 为不可用面（映射 503 的 reason）。
    """
    try:
        from ..metrics import embedding

        if not embedding.emb_available():
            return "embedding"
    except Exception as exc:  # noqa: BLE001 —— 探测失败按不可用处理
        logger.warning("[glossary][warn] embedding 探测失败: %s: %s", type(exc).__name__, exc)
        return "embedding"
    try:
        from ..metrics import llm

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
    scope = term.get("scope")
    columns = scope.get("column_ids") if isinstance(scope, dict) else None
    if not isinstance(columns, (list, tuple)) or not columns:
        return ""
    return recall.human_qualified_name(str(columns[0]))


def _verdict_payload(verdict: conflict_judge.RelationVerdict, others_by_id: dict[str, dict]) -> dict:
    """409 面板/200 warning 的单条展示（不含 action 三档值）。"""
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
    """审计摘要：只留判定三元组 + ID，**不落名称/定义正文**。"""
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
    """best-effort 写审计事件：失败只记日志，不阻断创建（可观测性非合规门禁）。"""
    try:
        from ..knowledge import store as knowledge_store

        knowledge_store.record_event(asset_id, action, "glossary-create", payload)
    except Exception as exc:  # noqa: BLE001 —— 审计失败不得影响主流程
        logger.warning(
            "[glossary][warn] 消歧审计事件写入失败 action=%s asset_id=%s: %s: %s",
            action, asset_id, type(exc).__name__, exc,
        )


def _base_audit_payload(
    *,
    mode: str,
    decision: str,
    name: str,
    definition: str,
    candidate_only: bool = False,
) -> dict:
    payload: dict = {
        "mode": mode,
        "decision": decision,
        "name_sha256": _sha256(name),
        "definition_sha256": _sha256(definition),
    }
    if candidate_only:
        payload["candidate_only"] = True
    return payload


def _create_term(handler, body: dict) -> None:
    """POST /terms：按消歧方式判定并创建（方案 §3.2.1）。"""
    mode = str(body.get("disambiguation_mode") or "manual").strip()
    if mode not in _CREATE_MODES:
        handler._write_json(400, {
            "error": "bad_request",
            "detail": "disambiguation_mode 只能是 auto 或 manual",
        })
        return

    payload = dict(body)
    payload.pop("term_id", None)  # 客户端 term_id 一律忽略，由服务端生成
    candidate_id = db.new_term_id()
    payload["term_id"] = candidate_id
    payload.setdefault("source", "manual")  # 候选 origin=manual
    try:
        candidate = _candidate_from(payload)
    except ValueError as exc:
        handler._write_json(400, {"error": "bad_request", "detail": str(exc)})
        return

    others = db.list_terms(status="active")
    verdicts: list[conflict_judge.RelationVerdict] = []
    if mode == "auto" and not others:
        # 首个术语直接创建：不触发模型探测与判定。
        pass
    elif mode == "auto":
        reason = _semantic_preflight()
        if reason:
            audit = _base_audit_payload(
                mode=mode,
                decision=conflict_judge.Decision.SEMANTIC_UNAVAILABLE.value,
                name=candidate["name"],
                definition=candidate["definition"],
                candidate_only=True,
            )
            audit["degraded_reason"] = reason
            _record_create_event(candidate_id, "glossary_term_create_blocked", audit)
            handler._write_json(503, {
                "error": "semantic_unavailable",
                "reason": reason,
                "detail": "模型不可用，未入库；可切换人工消歧后重试",
            })
            return
        verdicts = conflict_judge.judge_relation(candidate, others, semantic_required=True)
    else:
        # manual：只做 exact/fuzzy 确定性检查，零 embedding/LLM。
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
            mode=mode,
            decision=decision.value,
            name=candidate["name"],
            definition=candidate["definition"],
            candidate_only=True,
        )
        audit["suggestions"] = _audit_summary(suggestions)
        _record_create_event(candidate_id, "glossary_term_create_blocked", audit)
        handler._write_json(409, {
            "error": "disambiguation_conflict",
            "mode": mode,
            "decision": decision.value,
            "detail": "候选术语与既有术语冲突，未入库；请编辑后重试或切换人工消歧",
            "suggestions": suggestions,
        })
        return

    if decision is conflict_judge.Decision.SEMANTIC_UNAVAILABLE:
        degraded = next((verdict for verdict in verdicts if verdict.degraded), None)
        # 合成 degraded verdict（other_id 为空）= 运行时 embedding 失败；其余 = LLM 终审不可用。
        reason = "embedding" if degraded is not None and not degraded.other_id else "llm"
        audit = _base_audit_payload(
            mode=mode,
            decision=decision.value,
            name=candidate["name"],
            definition=candidate["definition"],
            candidate_only=True,
        )
        audit["degraded_reason"] = reason
        _record_create_event(candidate_id, "glossary_term_create_blocked", audit)
        handler._write_json(503, {
            "error": "semantic_unavailable",
            "reason": reason,
            "detail": "模型不可用，未入库；可切换人工消歧后重试",
        })
        return

    # created：先落库（DB ValueError 由 handle_post 外层转 400），再同步投影与审计。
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
        mode=mode,
        decision=decision.value,
        name=candidate["name"],
        definition=candidate["definition"],
    )
    audit["warnings"] = _audit_summary(warnings)
    _record_create_event(str(term["term_id"]), "glossary_term_create", audit)
    handler._write_json(200, {
        "term": term,
        "sync": sync_result,
        "disambiguation": {"mode": mode, "decision": decision.value, "warnings": warnings},
    })


def handle_get(handler, parsed) -> None:
    parts = _split(parsed.path)
    try:
        if len(parts) == 2 and parts[1] == "terms":
            keyword = handler._query_arg(parsed, "keyword") or None
            status = handler._query_arg(parsed, "status") or None
            include_deprecated = (handler._query_arg(parsed, "include_deprecated") or "") in {"1", "true"}
            include_inactive = (handler._query_arg(parsed, "include_inactive") or "") in {"1", "true"}
            try:
                page = int(handler._query_arg(parsed, "page") or "")
                page_size = int(handler._query_arg(parsed, "page_size") or "")
            except (TypeError, ValueError):
                page, page_size = 0, 0
            handler._write_json(200, db.list_terms_page(
                page=page,
                page_size=page_size,
                keyword=keyword,
                status=status,
                include_deprecated=include_deprecated,
                include_inactive=include_inactive,
            ))
            return
        if len(parts) == 3 and parts[1] == "terms":
            term = db.get_term(unquote(parts[2]))
            if not term:
                handler._write_json(404, {"error": "not_found"})
                return
            term["vector_count"] = sync.vector_count(term["term_id"])
            handler._write_json(200, term)
            return
        # GET /resolve —— 召回测试观测（三级召回明细，设计 §6.4）
        if len(parts) == 2 and parts[1] == "resolve":
            query = handler._query_arg(parsed, "q") or ""
            limit = int(handler._query_arg(parsed, "limit") or 10)
            handler._write_json(200, recall.resolve(query, limit))
            return
    except ValueError as exc:
        handler._write_json(400, {"error": "bad_request", "detail": str(exc)})
        return
    except Exception as exc:  # noqa: BLE001
        handler._write_json(500, {"error": "internal_error", "detail": str(exc)})
        return
    handler._write_json(404, {"error": "not_found"})


def handle_post(handler, parsed) -> None:
    parts = _split(parsed.path)
    body = _read_body(handler)
    if body is None:
        handler._write_json(400, {"error": "invalid_json"})
        return
    try:
        # POST /terms —— 新建（带消歧开关；方案 §3.2.1）
        if len(parts) == 2 and parts[1] == "terms":
            _create_term(handler, body)
            return
        # POST /terms/import —— 批量导入
        if len(parts) == 3 and parts[1] == "terms" and parts[2] == "import":
            items = body.get("items")
            if not isinstance(items, list) or not items:
                handler._write_json(400, {"error": "bad_request", "detail": "items 必须是非空数组"})
                return
            result = db.import_terms(items)
            result["sync"] = sync.reconcile()
            handler._write_json(200, result)
            return
        # POST /reindex | /reconcile —— 运维兜底
        if len(parts) == 2 and parts[1] == "reindex":
            handler._write_json(200, sync.reindex())
            return
        if len(parts) == 2 and parts[1] == "reconcile":
            handler._write_json(200, sync.reconcile())
            return
        # POST /terms/{term_id}/update | /delete
        if len(parts) == 4 and parts[1] == "terms" and parts[3] in {"update", "delete"}:
            term_id = unquote(parts[2])
            if parts[3] == "update":
                updated = db.update_term(term_id, body)
                if not updated:
                    handler._write_json(404, {"error": "not_found"})
                    return
                handler._write_json(200, {"term": updated, "sync": sync.publish_term(updated)})
                return
            removed = db.delete_term(term_id)
            if not removed:
                handler._write_json(404, {"error": "not_found"})
                return
            handler._write_json(200, {"term": removed, "sync": sync.publish_term(removed, deleted=True)})
            return
    except ValueError as exc:
        handler._write_json(400, {"error": "bad_request", "detail": str(exc)})
        return
    except Exception as exc:  # noqa: BLE001
        handler._write_json(500, {"error": "internal_error", "detail": str(exc)})
        return
    handler._write_json(404, {"error": "not_found"})
