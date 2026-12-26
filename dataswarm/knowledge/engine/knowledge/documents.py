# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Document versions and evidence extraction.

Parsing/chunking reuse Semantica 0.7 modules; the distillation LLM call goes
through the project-owned provider in ``extraction_llm`` (gateway protocol
aware, local typed validation), not Semantica's provider layer.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import base64
import uuid
from dataclasses import asdict
from pathlib import Path
from typing import Any

from dataswarm.knowledge.engine.common.meta_db import _connect, _exec, _fetch_dicts, _fetch_one_dict, _now
from dataswarm.knowledge.engine.common import workspace_context
from dataswarm.knowledge.engine.common.paths import get_user_workspace_dir

from . import store
from .document_cleaning import (
    DEFAULT_POLICY,
    DocumentQualityError,
    clean_parsed_document,
    processing_fingerprint,
)

logger = logging.getLogger(__name__)

_MD_LINE_PREFIX = re.compile(r"(?:#{1,6}|[-*+]|\d{1,3}\.)[ \t]+")
_HEADING_LINE = re.compile(r"^#{1,6}[ \t]+(.+?)\s*$", re.MULTILINE)
# Typographic quotes the model tends to emit when quoting ASCII-quoted source
# text; fold them so both sides compare equal without changing the span.
_QUOTE_FOLDS = {
    "\u2018": "'", "\u2019": "'", "\u201a": "'", "\u201b": "'", "\u2032": "'", "\uff07": "'",
    "\u201c": '"', "\u201d": '"', "\u201e": '"', "\u201f": '"', "\u2033": '"', "\uff02": '"',
}


def _normalized_with_positions(value: str) -> tuple[str, list[int]]:
    """Strip markdown marks (emphasis/inline code/heading and list prefixes),
    collapse whitespace, and fold typographic quotes to ASCII, keeping each
    output character's original-text offset."""
    out: list[str] = []
    positions: list[int] = []
    pending_space = False
    at_line_start = True
    i, length = 0, len(value)
    while i < length:
        ch = value[i]
        if ch == "\n":
            at_line_start = True
            pending_space = bool(out)
            i += 1
            continue
        if at_line_start:
            match = _MD_LINE_PREFIX.match(value, i)
            if match:
                i = match.end()
                continue
            at_line_start = False
        if ch in "*`~":
            i += 1
            continue
        if ch.isspace():
            pending_space = bool(out)
            i += 1
            continue
        if pending_space and out:
            out.append(" ")
            positions.append(i)
            pending_space = False
        out.append(_QUOTE_FOLDS.get(ch, ch))
        positions.append(i)
        i += 1
    return "".join(out), positions


def _locate_quote(text: str, quote: str) -> tuple[int, int]:
    """Byte-exact ``find`` first; then markdown-insensitive fallback.

    LLMs routinely drop markdown marks (``**``/backticks/list numbering) when
    quoting "verbatim", so bolded definitions — usually the most important
    ones — fail a byte-exact search. They also normalize ASCII quotes to
    typographic ``“”``/``‘’``. The fallback normalizes both sides (markdown,
    whitespace, quote forms) and maps the hit back onto original-text offsets.
    Returns ``(-1, -1)`` when unmatched; quotes normalizing to under 2
    characters are treated as unmatched (too short to trust a fuzzy hit).
    """
    pos = text.find(quote)
    if pos >= 0:
        return pos, pos + len(quote)
    normalized_text, positions = _normalized_with_positions(text)
    normalized_quote, _ = _normalized_with_positions(quote)
    if len(normalized_quote) < 2:
        return -1, -1
    hit = normalized_text.find(normalized_quote)
    if hit < 0 or hit + len(normalized_quote) > len(positions):
        return -1, -1
    return positions[hit], positions[hit + len(normalized_quote) - 1] + 1


def _heading_sections(text: str) -> list[tuple[int, str]]:
    """Markdown heading anchors ``[(offset, title)]``.

    Semantica's StructuralChunker emits no ``section`` metadata, so sections
    are derived here from the parsed text itself.
    """
    return [(match.start(), match.group(1).strip()) for match in _HEADING_LINE.finditer(text)]


def _section_at(sections: list[tuple[int, str]], position: int) -> str:
    current = ""
    for start, title in sections:
        if start > position:
            break
        current = title
    return current


def _import_root() -> Path:
    """Allowed import root: explicit JIUWENSWARM_KNOWLEDGE_IMPORT_DIR first,
    else ``<runtime data root>/knowledge-imports`` (JIUWENSWARM_DATA_DIR-aware).

    The fallback follows ``get_user_workspace_dir`` like db_connector: a hardcoded
    ``~/.jiuwenswarm`` would route isolated dataswarm uploads to the base directory.
    An empty/blank env value is ignored (Path("") would resolve to the CWD).
    """
    explicit = os.environ.get("JIUWENSWARM_KNOWLEDGE_IMPORT_DIR", "").strip()
    if explicit:
        return Path(explicit).expanduser().resolve()
    return (get_user_workspace_dir() / "knowledge-imports").expanduser().resolve()


def parse(path: str | Path, *, source_id: str = "") -> dict[str, Any]:
    if source_id:
        from ..datasource import store as datasource_store

        source = datasource_store.get_source(source_id, store._workspace())
        if not source or not source.get("enabled", True):
            raise ValueError("source_id is not enabled in the current workspace")
    file_path = Path(path).expanduser().resolve()
    if not file_path.is_file():
        raise ValueError("document path must point to an existing file")
    allowed_root = _import_root()
    allowed_root.mkdir(parents=True, exist_ok=True)
    try:
        file_path.relative_to(allowed_root)
    except ValueError as exc:
        raise ValueError(f"document must be inside configured import directory: {allowed_root}") from exc
    suffix = file_path.suffix.lower()
    if suffix not in {
        ".pdf",
        ".docx",
        ".html",
        ".htm",
        ".txt",
        ".text",
        ".md",
        ".markdown",
    }:
        raise ValueError(f"unsupported document type '{file_path.suffix}'")
    if file_path.stat().st_size > 30 * 1024 * 1024:
        raise ValueError("document exceeds 30 MiB import limit")
    from .document_limits import check_container, check_texts, parse_bounded_pdf

    check_container(file_path)
    raw_bytes = file_path.read_bytes()
    if not raw_bytes:
        raise DocumentQualityError("document_text_empty", "文档没有可识别的文字内容", {})
    digest = hashlib.sha256(raw_bytes).hexdigest()
    # PDF 必须先解析文字层，保证扫描件的质量错误不被存储前置条件遮蔽。
    if suffix != ".pdf":
        existing = _find_version_by_hash(digest, source_id)
        if existing:
            return existing
    try:
        from semantica.parse import DocumentParser
        from semantica.split import StructuralChunker
    except ImportError as exc:
        raise RuntimeError("Semantica is required for document parsing") from exc
    if suffix in {".txt", ".text", ".md", ".markdown"}:
        parsed: dict[str, Any] = {}
    elif suffix == ".pdf":
        parsed = parse_bounded_pdf(file_path)
    else:
        parsed = DocumentParser().parse_document(file_path)
    # semantica 0.7 返回类型不一致：PDF/DOCX/text 是 dict，HTML 是 HTMLData dataclass。
    # 统一转成 dict，后续按映射取正文/结构才不抛 'HTMLData' object has no attribute 'get'。
    if not isinstance(parsed, dict):
        parsed = asdict(parsed)
    cleaned = clean_parsed_document(
        parsed,
        file_path=file_path,
        raw_bytes=raw_bytes if suffix in {".txt", ".text", ".md", ".markdown"} else None,
        policy=DEFAULT_POLICY,
    )
    if suffix == ".pdf":
        existing = _find_version_by_hash(digest, source_id)
        if existing:
            return existing
    text = cleaned.text
    check_texts([text])
    doc_id = f"doc_{hashlib.sha256((store._workspace() + ':' + str(file_path)).encode()).hexdigest()[:16]}"
    chunks = StructuralChunker(respect_headers=True, respect_sections=True, max_chunk_size=1800).chunk(text)
    sections = _heading_sections(text)
    evidence = []
    for chunk in chunks:
        start, end = max(0, int(chunk.start_index)), min(len(text), int(chunk.end_index))
        chunk_text = text[start:end]
        left_trim = len(chunk_text) - len(chunk_text.lstrip())
        right_trim = len(chunk_text) - len(chunk_text.rstrip())
        start += left_trim
        end -= right_trim
        chunk_text = text[start:end]
        if not chunk_text.strip():
            continue
        index = len(evidence)
        # A chunk may open with the newline before its heading line, so section
        # attribution anchors on the first non-whitespace character.
        body_offset = start
        evidence.append(
            {
                "evidence_id": f"ev_{digest[:12]}_{index:04d}",
                "start": start,
                "end": end,
                "text": chunk_text,
                "section": chunk.metadata.get("section") or _section_at(sections, body_offset),
                "chunk_index": index,
            }
        )
    if not evidence:
        raise DocumentQualityError("document_chunking_empty", "文档清洗后没有可用于抽取的正文片段", cleaned.quality)
    parsed_structure = cleaned.parsed_structure
    if len(json.dumps(parsed_structure, ensure_ascii=False, default=str)) > 12 * 1024 * 1024:
        parsed_structure = {
            "metadata": parsed.get("metadata") or {},
            "structure_truncated": True,
        }
    payload = {
        "document_id": doc_id,
        "version_id": f"dv_{uuid.uuid4().hex[:24]}",
        "text": text,
        "metadata": parsed.get("metadata") or {},
        "parsed_structure": parsed_structure,
        "evidence": evidence,
        "source": {
            "path": str(file_path),
            "name": file_path.name,
            "sha256": digest,
            "source_id": source_id,
            "parser": "semantica.DocumentParser@0.7",
            "chunker": "semantica.StructuralChunker@0.7",
            "processing_fingerprint": processing_fingerprint(DEFAULT_POLICY),
        },
        "cleaning": cleaned.cleaning,
        "quality": {**cleaned.quality, "chunk_count": len(evidence)},
    }
    _persist_document(payload)
    return payload


def upload_and_parse(file_name: str, content_base64: str, *, source_id: str = "") -> dict[str, Any]:
    """Write a browser upload beneath the configured import root, then invoke Semantica."""
    name = Path(file_name).name
    if not name or name in {".", ".."}:
        raise ValueError("file_name is invalid")
    try:
        content = base64.b64decode(content_base64, validate=True)
    except (ValueError, TypeError) as exc:
        raise ValueError("content_base64 is invalid") from exc
    if not content or len(content) > 30 * 1024 * 1024:
        raise ValueError("upload must be between 1 byte and 30 MiB")
    root = _import_root()
    upload_dir = root / "uploads"
    upload_dir.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(content).hexdigest()
    destination = upload_dir / f"{digest[:20]}-{name}"
    if not destination.exists():
        destination.write_bytes(content)
    return parse(destination, source_id=source_id)


def _find_version_by_hash(digest: str, source_id: str = "") -> dict | None:
    """Return an existing version only when bytes and processing policy match."""
    store._ensure()
    conn = _connect()
    try:
        rows = _fetch_dicts(
            conn,
            "SELECT payload_json FROM dw_knowledge_documents "
            "WHERE workspace_id=? AND sha256=? AND source_id=? ORDER BY created_at DESC LIMIT 20",
            (store._workspace(), digest, source_id),
        )
        expected = processing_fingerprint(DEFAULT_POLICY)
        for row in rows:
            payload = json.loads(row["payload_json"])
            if (payload.get("source") or {}).get("processing_fingerprint") == expected:
                return payload
        return None
    finally:
        conn.close()


def _persist_document(payload: dict) -> None:
    from dataswarm.knowledge.engine.common.schema.ensure import ensure_system_schema

    workspace = workspace_context.current_workspace()
    ensure_system_schema(workspace.metadata_db_ref)
    conn = _connect()
    try:
        _exec(
            conn,
            "INSERT INTO dw_knowledge_documents "
            "(version_id,workspace_id,document_id,source_id,name,sha256,status,payload_json,created_at,updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                payload["version_id"],
                store._workspace(),
                payload["document_id"],
                payload["source"]["source_id"],
                payload["source"]["name"],
                payload["source"]["sha256"],
                "candidate",
                json.dumps(payload, ensure_ascii=False),
                _now(),
                _now(),
            ),
        )
        conn.commit()
    finally:
        conn.close()


def _extraction_status(version_id: str, payload: dict) -> str | None:
    """读取抽取状态；把服务重启后残留的 queued/running 收敛为 failed。

    后台任务只存在于当前进程的内存队列：列表读到排队/执行中、但内存里已无
    对应任务时，说明进程重启把它丢了，落 failed 让用户重跑，避免永远转圈。
    """
    extraction = payload.get("extraction") or {}
    status = extraction.get("status")
    if status in {"queued", "running"}:
        from .extraction_jobs import is_pending

        if not is_pending(store._workspace(), version_id):
            extraction["status"] = "failed"
            extraction["error"] = "服务重启导致后台抽取中断，请重跑"
            payload["extraction"] = extraction
            _save_extraction(payload)
            return "failed"
    return status


def _project_document_summary(row: dict[str, Any], payload: dict[str, Any]) -> None:
    """Attach bounded list fields without exposing document text or parser structure."""
    quality = payload.get("quality") or {}
    extraction = payload.get("extraction") or {}
    row["path"] = str((payload.get("source") or {}).get("path") or "")
    row["chunk_count"] = quality.get("chunk_count")
    row["character_count"] = quality.get("character_count")
    row["extraction_status"] = _extraction_status(row["version_id"], payload)
    row["extraction_error"] = (payload.get("extraction") or {}).get("error") or ""
    row["extraction_failed_batches"] = (
        len(extraction.get("batches") or {})
        and sum(
            1
            for batch in (extraction.get("batches") or {}).values()
            if isinstance(batch, dict) and batch.get("status") == "failed"
        )
        or None
    )


def list_documents() -> list[dict]:
    """文档列表行 + 摘要字段（证据片段数/抽取状态），供前端文档管理表格直接消费。"""
    store._ensure()
    conn = _connect()
    try:
        rows = _fetch_dicts(
            conn,
            "SELECT version_id,document_id,source_id,name,sha256,"
            "status,created_at,updated_at,payload_json "
            "FROM dw_knowledge_documents WHERE workspace_id=? ORDER BY created_at DESC",
            (store._workspace(),),
        )
    finally:
        conn.close()
    out = []
    for row in rows:
        try:
            payload = json.loads(row.pop("payload_json") or "{}")
        except (TypeError, ValueError):
            payload = {}
        _project_document_summary(row, payload)
        out.append(row)
    return out


def list_documents_page(*, page: int = 0, page_size: int = 0) -> dict:
    """分页版文档列表（摘要字段同 list_documents）。

    Args:
        page: 从 1 开始；<=0 表示不分页（全量，兼容旧调用方）。
        page_size: 每页条数；<=0 表示不分页。

    Returns:
        {documents, total, page, page_size}。
    """
    store._ensure()
    limit_clause = ""
    args: list[Any] = [store._workspace()]
    if page > 0 and page_size > 0:
        limit_clause = " LIMIT ? OFFSET ?"
        args = args + [int(page_size), (int(page) - 1) * int(page_size)]
    conn = _connect()
    try:
        rows = _fetch_dicts(
            conn,
            "SELECT version_id,document_id,source_id,name,sha256,"
            "status,created_at,updated_at,payload_json "
            "FROM dw_knowledge_documents WHERE workspace_id=? ORDER BY created_at DESC" + limit_clause,
            tuple(args),
        )
        total_row = _fetch_one_dict(
            conn,
            "SELECT COUNT(*) AS n FROM dw_knowledge_documents WHERE workspace_id=?",
            (store._workspace(),),
        )
        total = int((total_row or {"n": 0})["n"])
    finally:
        conn.close()
    out = []
    for row in rows:
        try:
            payload = json.loads(row.pop("payload_json") or "{}")
        except (TypeError, ValueError):
            payload = {}
        _project_document_summary(row, payload)
        out.append(row)
    return {
        "documents": out,
        "total": total,
        "page": int(page),
        "page_size": int(page_size),
    }


def get_document(version_id: str) -> dict | None:
    store._ensure()
    conn = _connect()
    try:
        row = _fetch_one_dict(
            conn,
            "SELECT payload_json FROM dw_knowledge_documents WHERE workspace_id=? AND version_id=?",
            (store._workspace(), version_id),
        )
        return json.loads(row["payload_json"]) if row else None
    finally:
        conn.close()


def delete_document(version_id: str) -> dict:
    """删除文档版本：其产出的候选先全部退役（保留审计事件），再删文档行。

    Args:
        version_id: 文档版本 id。

    Returns:
        {version_id, retired_candidates, retire_failed}。

    Raises:
        ValueError: 文档版本不存在。
    """
    if get_document(version_id) is None:
        raise ValueError("document version not found")
    retired: list[str] = []
    failed: list[str] = []
    for asset in store.list_assets():
        if (asset.get("source") or {}).get("document_version_id") != version_id or asset["status"] == "retired":
            continue
        try:
            store.transition(asset["asset_id"], "retire")
            retired.append(asset["asset_id"])
        except Exception:  # noqa: BLE001 — 单个候选退役失败不阻塞文档删除
            failed.append(asset["asset_id"])
    conn = _connect()
    try:
        _exec(
            conn,
            "DELETE FROM dw_knowledge_documents WHERE workspace_id=? AND version_id=?",
            (store._workspace(), version_id),
        )
        conn.commit()
    finally:
        conn.close()
    return {
        "version_id": version_id,
        "retired_candidates": retired,
        "retire_failed": failed,
    }


_TERM_INJECT_LIMIT_ENV = "KNOWLEDGE_EXTRACT_TERM_INJECT_LIMIT"


def _active_glossary_terms() -> list[dict[str, Any]]:
    """glossary active terms 只读快照，L0 注入与别名冲突校验共用。

    失败隔离：术语库不可用时按空术语库处理——注入是增强不是门禁（A1b），抽取照常。
    """
    try:
        from ..glossary import db as glossary_db

        return glossary_db.list_terms(status="active")
    except Exception as exc:  # noqa: BLE001 — 术语库不可用不阻断抽取
        logger.warning("术语库读取失败，抽取注入降级为空清单: %s: %s", type(exc).__name__, exc)
        return []


def _char_bigrams(text: str) -> set[str]:
    """字符 bigram 集合（去空白），确定性词面重叠打分的底座。"""
    compact = re.sub(r"\s+", "", str(text or ""))
    return {compact[i : i + 2] for i in range(len(compact) - 1)}


def _term_relevance(term: dict[str, Any], evidence_text: str) -> int:
    """术语（name+synonyms+definition）与证据文本的字符 bigram 交集大小。

    设计 §4-L0 的便宜召回：确定性、零成本、不引入 embedding。分数只用于排序，
    无业务阈值。
    """
    synonyms = [str(s) for s in term.get("synonyms_list") or []]
    blob = " ".join([str(term.get("name") or ""), *synonyms, str(term.get("definition") or "")])
    return len(_char_bigrams(blob) & _char_bigrams(evidence_text))


def _term_injection_limit() -> int | None:
    """注入条数上限：env ``KNOWLEDGE_EXTRACT_TERM_INJECT_LIMIT``，未设/非法=不截断。

    数值不预设（设计 §4-L0：具体上限由评测校准）；代码只认显式设置。
    """
    raw = os.environ.get(_TERM_INJECT_LIMIT_ENV, "").strip()
    if not raw:
        return None
    try:
        return max(0, int(raw))
    except ValueError:
        return None


def _term_injection_block(terms: list[dict[str, Any]], evidence_text: str) -> str:
    """L0 术语摘要注入块：相似召回选材 + 体积预算截断标注（设计 §4-L0）。

    选材按确定性词面重叠打分（相关术语优先、同分保持术语库序——stable sort）；
    上限来自 ``_term_injection_limit``，发生截断时注明「清单可能不全」（漏网概念
    由 L1 判定兜底）。每条携带 term_id / name / definition / aliases 四项，模型
    据此引用既有术语。空术语库返回空串，抽取照常。
    """
    if not terms:
        return ""
    ordered = sorted(terms, key=lambda term: -_term_relevance(term, evidence_text))
    limit = _term_injection_limit()
    truncated = limit is not None and len(ordered) > limit
    if limit is not None:
        ordered = ordered[:limit]
    if not ordered:
        return ""
    header = "Existing glossary terms (term_id | name | definition | aliases); use them for alignment:"
    if truncated:
        header += (
            " the list is truncated and may be incomplete（清单可能不全），"
            "missing concepts are caught by review-stage judgment"
        )
    lines = [header]
    for term in ordered:
        aliases = "、".join(str(s) for s in term.get("synonyms_list") or [])
        lines.append(
            f"- term_id={term.get('term_id')} | name={term.get('name')} "
            f"| definition={term.get('definition')} | aliases={aliases or '-'}"
        )
    return "\n" + "\n".join(lines) + "\n"


def extract_candidates(version_id: str, *, provider=None, estimate_fingerprint: str = "") -> dict:
    document = get_document(version_id)
    if not document:
        raise ValueError("document version not found")
    from .extraction_admission import admit, build_batches

    admit([document], estimate_fingerprint)
    if (document.get("quality") or {}).get("status") == "block":
        raise ValueError("document_quality_blocked")
    from pydantic import BaseModel, Field

    class ExtractedAsset(BaseModel):
        asset_type: str
        title: str
        content: str
        scope: dict = Field(default_factory=dict)
        payload: dict = Field(default_factory=dict)
        evidence_index: int
        evidence_quote: str
        # Offsets are optional: asking the model to count characters inflates
        # reasoning past the completion budget. The quote is the anchor; the
        # server locates the span and rejects quotes absent from the evidence.
        evidence_start: int = -1
        evidence_end: int = -1
        confidence: float = Field(ge=0, le=1)
        # L0 抽取时对齐（设计 §4-L0）：命中注入清单里的既有术语时复用其 term_id，
        # 文档新写法登记为别名提案；服务端投影进候选 source（alignment_ref /
        # alias_proposals / alignment_suggestion），确属新概念时留缺省值。
        aligned_term_id: str = Field(
            default="",
            description="term_id of the existing glossary term (from the injected term list) "
            "this asset aligns to; empty when the concept is genuinely new",
        )
        alias_proposals: list[dict] = Field(
            default_factory=list,
            description="document-specific phrasings of the aligned term; each item is "
            "{'alias': the phrasing, 'evidence_quote': verbatim quote from the evidence}",
        )

    class ExtractionResult(BaseModel):
        assets: list[ExtractedAsset]

    ExtractionResult.model_rebuild(_types_namespace={"ExtractedAsset": ExtractedAsset})

    if provider is None:
        from .extraction_llm import build_default_provider

        provider = build_default_provider()
    candidates: list[dict] = []
    invalid: list[dict] = []
    # Keep batches small enough that reasoning cannot consume the whole output
    # budget before the JSON body is emitted.
    batches = build_batches(document)
    failed_batches, completed = [], 0
    # Persist per-batch progress in the document version payload. Retrying the
    # same version skips completed batches; candidate fingerprints also close
    # the gap between inserting a candidate and saving its checkpoint.
    checkpoint = document.setdefault("extraction", {}).setdefault("batches", {})
    completion_start = len(getattr(provider, "completions", []))
    # 语义目录只读一次（批次共享）：为无作用范围的规则/映射生成可采纳的绑定建议
    from .scope_suggestions import load_catalog

    scope_catalog = load_catalog(store._workspace())
    # 术语库只读一次（批次共享）：L0 抽取时对齐的注入源（空库=不注入，抽取照常）
    glossary_terms = _active_glossary_terms()
    from .payload import MappingPayload, RulePayload
    existing = {
        a["source"].get("extraction_key"): a
        for a in store.list_assets()
        if a["source"].get("document_version_id") == version_id
    }
    prompt_head = (
        "Extract proposed business knowledge from the document evidence below. "
        "Use asset_type in [term,rule,mapping,example]. Never propose asset_type=metric: "
        "metric candidates are no longer extracted from documents (model them in the "
        "metric system instead) — drop any metric-like proposal. "
        "Never guess alignment or publish. "
        "When the evidence matches an existing glossary term from the injected term list below, "
        "set aligned_term_id to that term's term_id and register document-specific phrasings of the concept "
        "in alias_proposals (each item: {'alias': the phrasing, 'evidence_quote': verbatim quote}) instead of "
        "proposing a new term; only propose a new term when the concept is genuinely absent from the list. "
        "Business entities, people segments, organizations and concept definitions go under "
        "asset_type=term (not a separate entity type). "
        "Return evidence_index and an evidence_quote copied VERBATIM from that evidence item. "
        "Preserve scope limitations and exceptions. "
        "Preserve subject qualifiers (限定词/qualifier): keep department/product/system qualifiers from the "
        "evidence quote in the candidate title or content (e.g. 「市场部的营收」 stays 「营收（市场部口径）」) — "
        "do not wash them out of the definition; reviewers need them to restore who uses the term. "
        "Keep titles and definitions concise. "
        "Extract explicit code-to-label lists and region memberships as mappings, preserving every stated "
        "code and label in content (not only a general instruction to use the mapping). "
        "For mappings, payload may contain field_refs and entries with typed code,label,evidence_ref; "
        "each entry is one literal code mapped to one label, never a label mapped to an array of codes. "
        "field_refs must be actual table.column names, not bare columns. "
        "Use the supplied evidence_id as evidence_ref. Only include literal codes and labels explicitly "
        "stated in evidence. If physical alignment is unknown, retain the mapping candidate with empty "
        "scope/payload for human review rather than inventing a table or dropping the mapping. "
        "For rules, payload may contain mode=fixed_filter,field,operator,value,evidence_ref only when "
        "the field and exact predicate are explicit; otherwise leave payload empty (advisory). "
        "Quote only the shortest exact supporting passage. Do not explain your reasoning; output ONLY JSON. "
        "scope must use ONLY standard keys: metric_keys, term_ids, entity_ids, column_ids, table_ids, "
        "dimensions, scenarios, workspace_wide. column_ids and table_ids hold logical names like "
        "'orders.customer_state' (the server pins them to schema node IDs at publication); "
        "workspace_wide=true only for rules that apply to the entire workspace. "
        "Only put explicitly grounded physical target columns in column_ids; publication requires reviewed alignment. "
        "Nonempty mapping payload schema:\n" + json.dumps(MappingPayload.model_json_schema()) + "\n"
        "Nonempty rule payload schema:\n" + json.dumps(RulePayload.model_json_schema()) + "\n"
        "JSON schema:\n" + json.dumps(ExtractionResult.model_json_schema(), ensure_ascii=False)
    )

    def _absorb(result_batch, result, failure, top_key=None) -> None:
        """主线程串行吸收一个叶子批次：checkpoint 写入 + 候选落库（线程安全边界）。

        checkpoint 键恒为顶层批次键（top_key）：截断分裂只改变 LLM 调用粒度，
        不改变批次身份——否则叶子键与重跑 pending 判断的顶层键永不匹配，
        分裂过的批次重跑必重打 LLM 并落语义重复资产（kbi-02 幂等断言实证）。
        """
        nonlocal completed
        batch_key = top_key or _batch_key(result_batch)
        if failure:
            failure["evidence_ids"] = [row["evidence_id"] for row in result_batch]
            failed_batches.append(failure)
            entry = checkpoint.setdefault(batch_key, {"status": "complete", "asset_ids": [], "invalid_count": 0})
            entry["status"] = "failed"
            entry.update({k: v for k, v in failure.items() if k != "evidence_ids"})
            _save_extraction(document)
        elif result is None:  # Already completed in a previous request.
            candidates.extend(
                a
                for aid in checkpoint[batch_key].get("asset_ids", [])
                if (a := store.get_asset(aid, active_only=True)) is not None
            )
            completed += 1
        else:
            batch_candidates, batch_invalid = _save_candidates(
                result,
                result_batch,
                document,
                existing,
                version_id,
                catalog=scope_catalog,
                glossary_terms=glossary_terms,
            )
            candidates.extend(batch_candidates)
            invalid.extend(batch_invalid)
            # 顶层批次可含多个叶子：asset_ids 累加，禁止整键覆盖丢前序叶子的落库；
            # 批级状态由 _absorb_batch 统一结算（叶子全部吸收完才记 complete），
            # 此处不得提前改写 status——多叶子一败一成时会把失败记录掩盖成 complete。
            entry = checkpoint.setdefault(batch_key, {"status": "complete", "asset_ids": [], "invalid_count": 0})
            entry["asset_ids"].extend(a["asset_id"] for a in batch_candidates)
            entry["asset_ids"] = list(dict.fromkeys(entry["asset_ids"]))
            entry["invalid_count"] = entry.get("invalid_count", 0) + len(batch_invalid)
            entry.setdefault("invalid_candidates", []).extend(batch_invalid)
            completed += 1
            _save_extraction(document)
            # L1 落库即判定（设计 §4-L1）：本批新建 term 候选判定一次并随 source
            # 缓存（判定明细 + 对齐建议），评审界面直接呈现原因；失败隔离——判定
            # 异常留候选原状（无判定=留评审），不阻断抽取流程。
            try:
                from . import landing

                landing.judge_landed([item["asset_id"] for item in batch_candidates])
            except Exception as exc:  # noqa: BLE001 — 落库判定是增强，失败不阻断抽取
                logger.warning("落库判定未完成: %s: %s", type(exc).__name__, exc)

    def _absorb_batch(batch_key, leaves) -> None:
        # 每次重跑独立结算状态/错误，已落库候选保留；所有叶子吸收完之前
        # 不记 complete，避免中途重启后把尚未处理的叶子当作已完成。
        previous = checkpoint.get(batch_key) or {}
        checkpoint[batch_key] = {
            "status": "running",
            "asset_ids": list(dict.fromkeys(previous.get("asset_ids", []))),
            "invalid_count": 0,
            "invalid_candidates": [],
        }
        for leaf_batch, leaf_result, leaf_failure in leaves:
            _absorb(leaf_batch, leaf_result, leaf_failure, top_key=batch_key)
        if checkpoint[batch_key]["status"] != "failed":
            checkpoint[batch_key]["status"] = "complete"
        _save_extraction(document)

    # 幂等重跑：已完成批次直接吸收，其余批次并行跑 LLM（叶子无副作用，
    # checkpoint 与落库只在主线程 _absorb 中发生，无并发写竞争）。
    for batch in batches:
        if checkpoint.get(_batch_key(batch), {}).get("status") == "complete":
            _absorb(batch, None, None)
    pending = [batch for batch in batches if checkpoint.get(_batch_key(batch), {}).get("status") != "complete"]
    workers = max(1, min(4, int(os.environ.get("KNOWLEDGE_EXTRACT_PARALLELISM", "3"))))
    if len(pending) <= 1 or workers == 1:
        for batch in pending:
            leaves = _run_batch_leaves(
                provider, prompt_head, ExtractionResult, batch, glossary_terms=glossary_terms
            )
            _absorb_batch(_batch_key(batch), leaves)
    else:
        from concurrent.futures import ThreadPoolExecutor, as_completed

        with ThreadPoolExecutor(max_workers=workers) as pool:
            future_to_batch = {
                pool.submit(
                    _run_batch_leaves, provider, prompt_head, ExtractionResult, batch, glossary_terms=glossary_terms
                ): batch
                for batch in pending
            }
            for future in as_completed(future_to_batch):
                top_key = _batch_key(future_to_batch[future])
                _absorb_batch(top_key, future.result())
    status = "partial" if failed_batches and completed else "failed" if failed_batches else "complete"
    run_meta = [asdict(info) for info in getattr(provider, "completions", [])[completion_start:][-20:]]
    # 跨 run 追加保留（上限 20）：续传 run 零 LLM 调用时若整键覆盖，会把前次 run
    # 的思考遥测（thinking_mode/thinking_chars）抹掉，截断归因链断——追加不改写。
    completion_meta = ((document["extraction"].get("completion_meta") or []) + run_meta)[-20:]
    document["extraction"].update(status=status, completion_meta=completion_meta)
    _save_extraction(document)
    candidates = [a for a in candidates if a.get("active", 1)]
    return {
        "version_id": version_id,
        "candidates": candidates,
        "invalid_candidates": invalid,
        "status": status,
        "failed_batches": failed_batches,
        "extractor": "project.extraction_llm.generate_typed",
        "candidate_count": len(candidates),
        "completion_meta": completion_meta,
        "retry_hint": (
            "蒸馏缺省走默认 LLM（请求低档思考：effort=minimal + 预算上限，网关侧可能不严格执行），失败原因见各批次 error 字段；"
            "需要专用通道时经 env KNOWLEDGE_EXTRACT_* 或 config knowledge_extraction "
            "节点整通道配置（model+api_key+api_base 三键配全才生效）；"
            "当前批次仍可通过再次导入继续处理"
            if failed_batches
            else ""
        ),
    }


_APPLICABILITY_KEYS = (
    "metric_keys",
    "term_ids",
    "entity_ids",
    "column_ids",
    "table_ids",
    "dimensions",
    "scenarios",
)


def _has_resolvable_target(scope: dict, catalog: dict) -> bool:
    """scope 是否带有真正能生效的适用目标（与读侧契约对齐：解析不到 = 没绑）。

    蒸馏常自填"看似已绑"的键：幻觉 metric key（目录里不存在）、裸列名
    （无表前缀，发布钉扎匹配不上 table.column 形态）。这类键不该挡住
    绑定建议——E2E 实测确认它们会静默短路建议生成。

    - metric/term：值必须命中当前语义目录（已发布的指标 key / 术语 id）
    - column：table.column 形态或已钉扎节点 id（col:/tbl:/view:）才算
    - 其余键（table/entity/dimension/scenario）与 workspace_wide：非空即认
    """
    if scope.get("workspace_wide"):
        return True
    if any(scope.get(key) for key in ("entity_ids", "table_ids", "dimensions", "scenarios")):
        return True
    metric_keys = {str(value) for value in scope.get("metric_keys") or []}
    if metric_keys & {key for key, _name in catalog.get("metric_names") or []}:
        return True
    term_ids = {str(value) for value in scope.get("term_ids") or []}
    if term_ids & {term_id for term_id, _names in catalog.get("term_names") or []}:
        return True
    return any(
        "." in str(value) or str(value).startswith(("col:", "tbl:", "view:")) for value in scope.get("column_ids") or []
    )


def _project_alias_proposals(source: dict[str, Any], proposals: Any, aligned_term_id: str) -> None:
    """别名提案投影：非冲突提案进 ``source.alias_proposals``，冲突提案转评审建议（A10）。

    设计 L2「别名提案的数据契约」：提案逐字透传（alias + evidence_quote）；并入前
    按术语库校验唯一性——别名与既有术语名/别名冲突（对齐术语自身以外）时同一写法
    挂两个概念即歧义信号，**不自动并入**，转为 ``source.alignment_suggestion`` 六字段
    建议进评审。对齐术语自身的名/别名不算冲突。glossary 全程只读。
    """
    from ..glossary import db as glossary_db

    alias_owner: dict[str, str] | None = None
    kept: list[dict[str, str]] = []
    suggestions: list[dict[str, Any]] = []
    for proposal in proposals if isinstance(proposals, list) else []:
        if not isinstance(proposal, dict):
            continue
        alias = str(proposal.get("alias") or "").strip()
        if not alias:
            continue
        if alias_owner is None:
            alias_owner = glossary_db._alias_owner_map(exclude_term_id=aligned_term_id or None)
        other_id = alias_owner.get(glossary_db.normalize_alias(alias))
        if other_id:
            other = glossary_db.get_term(other_id) or {}
            suggestions.append(
                {
                    "other_id": other_id,
                    "tier": "alias",
                    "relation": "close_match",
                    "confidence": 1.0,
                    "action": "alert",
                    "reason": (
                        f"别名提案「{alias}」与既有术语「{other.get('name') or other_id}」冲突，须人工裁决归属"
                    ),
                }
            )
        else:
            kept.append({"alias": alias, "evidence_quote": str(proposal.get("evidence_quote") or "")})
    if kept:
        source["alias_proposals"] = kept
    if suggestions:
        source["alignment_suggestion"] = suggestions


def _save_candidates(
    result,
    batch: list[dict],
    document: dict,
    existing: dict,
    version_id: str,
    *,
    catalog: dict | None = None,
    glossary_terms: list[dict[str, Any]] | None = None,
) -> tuple[list, list]:
    candidates, invalid = [], []
    for item in result.model_dump().get("assets", []):
        evidence_index = int(item.get("evidence_index", 0))
        if not 0 <= evidence_index < len(batch):
            invalid.append({"title": item.get("title"), "reason": "invalid_evidence_index"})
            continue
        evidence = batch[evidence_index]
        quote = str(item["evidence_quote"])
        start, end = (
            int(item.get("evidence_start", -1)),
            int(item.get("evidence_end", -1)),
        )
        if not (0 <= start < end <= len(evidence["text"]) and evidence["text"][start:end] == quote):
            # Model offsets are advisory: locate the quote server-side instead
            # of trusting (or asking for) character counting.
            start, end = _locate_quote(evidence["text"], quote)
        if start < 0:
            invalid.append(
                {
                    "title": item.get("title"),
                    "reason": "evidence_quote_not_found",
                    "quote": quote,
                }
            )
            continue
        if item["asset_type"] not in store.KINDS:
            invalid.append(
                {
                    "title": item.get("title"),
                    "reason": "invalid_asset_type",
                    "quote": quote,
                }
            )
            continue
        if item["asset_type"] == "metric":
            # 指标候选抽取已关闭（2026-11-02）：prompt 已禁，模型仍产出时在此丢弃，
            # 不落 invalid（路径关闭是策略而非错误，不污染批次失败计数）。
            continue
        # Anchor the stored quote on the original-text slice: the publication
        # gate re-verifies text[span] == quote, and a lenient match must not
        # leave the quote as the LLM's mark-stripped paraphrase.
        quote = evidence["text"][start:end]
        source = {
            **document["source"],
            "document_id": document["document_id"],
            "document_version_id": version_id,
            "extractor_version": "project-schema-v2",
            "evidence_id": evidence["evidence_id"],
            "evidence_span": {
                "start": start + evidence["start"],
                "end": end + evidence["start"],
            },
            "evidence_quote": quote,
            "confidence": item.get("confidence"),
        }
        scope = dict(item.get("scope") or {})
        if document["source"]["source_id"]:
            scope["source_ids"] = [document["source"]["source_id"]]
        # 规则/映射缺少"能解析到"的生效目标时，用语义目录给出可一键采纳的绑定建议
        if catalog and item["asset_type"] in {"rule", "mapping"} and not _has_resolvable_target(scope, catalog):
            from .scope_suggestions import suggest_scope

            hints = suggest_scope(item["title"], item["content"], **catalog)
            if hints:
                source["suggested_scope"] = hints
        # L0/L2 投影（设计 §4-L0 + L2 别名数据契约）：provider 资产携带的对齐引用
        # 与别名提案落进候选 source；冲突提案经 _project_alias_proposals 转评审建议。
        # aligned_term_id 先按本次注入的 active 术语清单校验：幻觉 id（清单里没有）
        # 不投影 alignment_ref——否则发布期 publish_authority_asset 校验对齐目标
        # 存在性会拒绝且评审界面无法清除，候选卡死在发布门禁。未知 id 静默丢弃
        # （候选回归正常判定链），别名提案的对齐目标同步置空。
        aligned_term_id = str(item.get("aligned_term_id") or "").strip()
        injected_ids = {str(term.get("term_id") or "") for term in glossary_terms or []}
        if aligned_term_id and aligned_term_id not in injected_ids:
            aligned_term_id = ""
        if aligned_term_id:
            source["alignment_ref"] = f"term:{aligned_term_id}"
        if item.get("alias_proposals"):
            _project_alias_proposals(source, item["alias_proposals"], aligned_term_id)
        fingerprint = hashlib.sha256(
            json.dumps(
                [
                    source["document_version_id"],
                    item["asset_type"],
                    item["title"],
                    item["content"],
                    source["evidence_span"],
                    scope,
                    item.get("payload") or {},
                ],
                sort_keys=True,
                ensure_ascii=False,
            ).encode()
        ).hexdigest()
        source["extraction_key"] = fingerprint
        if fingerprint in existing:
            candidates.append(existing[fingerprint])
            continue
        try:
            candidate = store.create_candidate(
                {
                    **item,
                    "scope": scope,
                    "source": source,
                    "owner": "document-extractor",
                }
            )
        except ValueError as exc:
            invalid.append({"title": item.get("title"), "reason": str(exc)})
            continue
        candidate["conflicts"] = store.conflicts(candidate)
        candidates.append(candidate)
        existing[fingerprint] = candidate
    return candidates, invalid


def _run_batch_leaves(provider, prompt_head, schema, batch, depth: int = 0, glossary_terms=None) -> list[tuple]:
    """Run one batch through the LLM (splitting on truncation); no side effects.

    Returns a list of ``(batch, result_or_None, failure_or_None)`` leaves. The
    caller absorbs leaves serially in the main thread — checkpoint writes and
    candidate persistence never happen here, so batches can run in parallel.

    ``glossary_terms`` is the workspace's active term list (read once per run):
    each batch gets a similarity-recalled, budget-capped injection block so the
    extractor sees the concepts that already exist (L0, 设计 §4-L0). Empty/None
    keeps the prompt unchanged.
    """
    prompt = (
        prompt_head
        + _term_injection_block(glossary_terms or [], "\n".join(row["text"] for row in batch))
        + "\nEvidence:\n"
        + "\n".join(
            f"[EVIDENCE {index}] evidence_id={row['evidence_id']}\n{row['text']}"
            for index, row in enumerate(batch)
        )
    )
    try:
        result = provider.generate_typed(prompt, schema=schema, temperature=0, max_retries=2)
    except Exception as exc:  # noqa: BLE001 — failures are explicit leaf outcomes, never empty success
        from .extraction_llm import ExtractionLLMError

        code = exc.code if isinstance(exc, ExtractionLLMError) else "provider_error"
        splittable = code in {"output_truncated", "empty_output", "invalid_output"}
        parts = _split_batch(batch) if splittable and depth < 3 else []
        if not parts:
            # error message 必须随批次失败落档（API 响应 + 文档 payload checkpoint）：
            # 只记 code/error_type 时，401/超时这类可分诊信息要本地复现才能拿到
            return [
                (
                    batch,
                    None,
                    {
                        "reason": code,
                        "error_type": type(exc).__name__,
                        "error": str(exc)[:300],
                    },
                )
            ]
        leaves: list[tuple] = []
        for part in parts:
            leaves.extend(
                _run_batch_leaves(provider, prompt_head, schema, part, depth=depth + 1, glossary_terms=glossary_terms)
            )
        return leaves
    return [(batch, result, None)]


def _split_batch(batch: list[dict]) -> list[list[dict]]:
    if len(batch) > 1:
        midpoint = len(batch) // 2
        return [batch[:midpoint], batch[midpoint:]]
    evidence = batch[0]
    text = evidence["text"]
    if len(text) < 600:
        return []
    midpoint = len(text) // 2
    # Keep boundary context in both children; spans still refer to parsed text.
    return [
        [
            {
                **evidence,
                "text": text[start:end],
                "start": evidence["start"] + start,
                "end": evidence["start"] + end,
            }
        ]
        for start, end in ((0, midpoint + 80), (midpoint - 80, len(text)))
    ]


def _bounded_evidence(evidence: list[dict], cap: int):
    for row in evidence:
        row_text = str(row.get("text") or "")
        leading = len(row_text) - len(row_text.lstrip())
        trailing = len(row_text) - len(row_text.rstrip())
        row_start = int(row["start"]) + leading
        row_end = int(row["end"]) - trailing
        row_text = row_text[leading : len(row_text) - trailing if trailing else None]
        if not row_text:
            continue
        normalized = {**row, "text": row_text, "start": row_start, "end": row_end}
        if len(row_text) <= cap:
            yield normalized
            continue
        for start in range(0, len(row_text), cap - 80):
            text = row_text[start : start + cap]
            left_trim = len(text) - len(text.lstrip())
            right_trim = len(text) - len(text.rstrip())
            text = text[left_trim : len(text) - right_trim if right_trim else None]
            if not text:
                continue
            yield {
                **normalized,
                "text": text,
                "start": row_start + start + left_trim,
                "end": row_start + start + left_trim + len(text),
            }


def _batch_key(batch: list[dict]) -> str:
    payload = [(r["evidence_id"], r["start"], r.get("end"), r["text"]) for r in batch]
    return hashlib.sha256(json.dumps(payload, ensure_ascii=False).encode()).hexdigest()


def _save_extraction(document: dict) -> None:
    conn = _connect()
    try:
        _exec(
            conn,
            "UPDATE dw_knowledge_documents SET payload_json=?,updated_at=? WHERE workspace_id=? AND version_id=?",
            (
                json.dumps(document, ensure_ascii=False),
                _now(),
                store._workspace(),
                document["version_id"],
            ),
        )
        conn.commit()
    finally:
        conn.close()
