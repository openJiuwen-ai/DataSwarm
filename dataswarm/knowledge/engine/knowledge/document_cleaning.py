# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Deterministic document cleaning and quality decisions before knowledge extraction."""

from __future__ import annotations

import copy
import hashlib
import json
import re
import unicodedata
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Literal, cast


_TEXT_SUFFIXES = {".txt", ".text", ".md", ".markdown"}
_ZERO_WIDTH = {"\ufeff", "\u200b", "\u2060"}
_MOJIBAKE_MARKERS = ("Ã", "Â", "â€", "â€™", "â€œ", "â€\x9d", "ðŸ")
_ALLOWED_DETECTED_ENCODINGS = {
    "utf_8",
    "gb18030",
    "big5",
    "shift_jis",
    "shift_jis_2004",
    "euc_kr",
    "cp1252",
    "windows_1252",
    "latin_1",
    "iso8859_1",
}


@dataclass(frozen=True)
class CleaningPolicy:
    """Versioned thresholds that make cleaning results reproducible."""

    version: str = "document-cleaning-v1"
    max_blank_lines: int = 2
    max_horizontal_run: int = 8
    min_effective_chars: int = 2
    warn_blank_ratio: float = 0.60
    warn_strong_count: int = 3
    warn_strong_ratio: float = 0.005
    block_unit_strong_count: int = 20
    block_unit_strong_ratio: float = 0.05
    block_document_corrupted_ratio: float = 0.30


DEFAULT_POLICY = CleaningPolicy()


class DocumentQualityError(ValueError):
    """A stable, user-actionable rejection raised before a document is persisted."""

    def __init__(self, code: str, detail: str, quality: dict[str, Any]) -> None:
        super().__init__(code)
        self.code = code
        self.detail = detail
        self.quality = quality


@dataclass(frozen=True)
class CleanedDocument:
    """Canonical document text plus synchronized structure and quality audit."""

    text: str
    parsed_structure: dict[str, Any]
    metadata: dict[str, Any]
    quality: dict[str, Any]
    cleaning: dict[str, Any]
    decision: Literal["pass", "warn"]


@dataclass(frozen=True)
class _TextUnit:
    kind: str
    number: int
    text: str


@dataclass
class _UnitResult:
    unit: _TextUnit
    text: str
    status: Literal["pass", "warn", "corrupted", "empty"]
    non_whitespace_count: int
    strong_count: int
    strong_ratio: float
    issue_codes: list[str] = field(default_factory=list)
    transforms: dict[str, int] = field(default_factory=dict)


def processing_fingerprint(policy: CleaningPolicy = DEFAULT_POLICY) -> str:
    """Return the content-processing identity used by import idempotency."""
    payload = {
        "parser": "semantica.DocumentParser@0.7",
        "chunker": "semantica.StructuralChunker@0.7",
        "policy": asdict(policy),
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def clean_parsed_document(
    parsed: dict[str, Any],
    *,
    file_path: Path,
    raw_bytes: bytes | None,
    policy: CleaningPolicy = DEFAULT_POLICY,
) -> CleanedDocument:
    """Build one canonical, quality-checked text view from a parser result.

    Args:
        parsed: Format parser output. Text files may pass an empty mapping because
            their bytes are decoded here without Semantica's lossy ``errors=ignore``.
        file_path: Source path; its suffix selects the stable unit strategy.
        raw_bytes: Original bytes, required for TXT and Markdown decoding.
        policy: Versioned deterministic thresholds.

    Returns:
        Cleaned canonical text and synchronized parser structure.

    Raises:
        DocumentQualityError: The document is empty, ambiguously encoded, or too
            corrupted to extract safely.
    """
    suffix = file_path.suffix.lower()
    metadata = dict(parsed.get("metadata") or {})
    if suffix in _TEXT_SUFFIXES:
        decoded, encoding_meta = _decode_text_bytes(raw_bytes or b"")
        metadata.update(encoding_meta)
        parsed = {**parsed, "text": decoded, "full_text": decoded, "metadata": metadata}

    units = _extract_units(parsed, suffix)
    from .document_limits import check_texts

    check_texts(unit.text for unit in units)
    results = [_clean_unit(unit, policy) for unit in units]
    raw_text = "\n\n".join(unit.text for unit in units)
    raw_character_count = len(raw_text)
    raw_blank_count = sum(character.isspace() for character in raw_text)
    raw_non_whitespace = sum(not character.isspace() for character in raw_text)
    max_blank_run = _max_blank_run(raw_text)

    empty = [result for result in results if result.status == "empty"]
    corrupted = [result for result in results if result.status == "corrupted"]
    usable = [result for result in results if result.status in {"pass", "warn"}]
    corrupted_characters = sum(result.non_whitespace_count for result in corrupted)
    corrupted_ratio = corrupted_characters / max(1, raw_non_whitespace)

    transforms = _merge_counts(result.transforms for result in results)
    issue_codes = _ordered_unique(code for result in results for code in result.issue_codes)
    if suffix == ".pdf" and empty:
        issue_codes.append("empty_pages")
    blank_ratio = raw_blank_count / max(1, raw_character_count)
    if blank_ratio >= policy.warn_blank_ratio:
        issue_codes.append("high_blank_ratio")
    if max_blank_run >= 256:
        issue_codes.append("long_blank_run")
    issue_codes = _ordered_unique(issue_codes)

    quality = {
        "status": "pass",
        "issue_codes": issue_codes,
        "raw_character_count": raw_character_count,
        "character_count": 0,
        "effective_character_count": 0,
        "removed_character_count": 0,
        "blank_ratio": round(blank_ratio, 6),
        "max_blank_run": max_blank_run,
        "unit_count": len(results),
        "empty_unit_count": len(empty),
        "empty_units": [_unit_reference(result) for result in empty],
        "corrupted_unit_count": len(corrupted),
        "corrupted_character_ratio": round(corrupted_ratio, 6),
        "corrupted_units": [_unit_reference(result, include_quality=True) for result in corrupted],
        "strong_suspicious_count": sum(result.strong_count for result in results),
        "strong_suspicious_ratio": round(
            sum(result.strong_count for result in results) / max(1, raw_non_whitespace), 6
        ),
    }

    if not usable:
        if suffix == ".pdf" and not corrupted:
            _raise_quality("pdf_has_no_text_layer", "该 PDF 无文字层，请先进行 OCR", quality)
        if corrupted:
            _raise_quality("document_text_corrupted", "文档文本疑似乱码，无法可靠抽取", quality)
        _raise_quality("document_text_empty", "文档没有可识别的文字内容", quality)
    if corrupted_ratio >= policy.block_document_corrupted_ratio:
        _raise_quality("document_text_corrupted", "文档中无法可靠识别的文字比例过高", quality)

    canonical_text = "\n\n".join(result.text for result in usable if result.text).strip()
    effective_count = sum(not character.isspace() for character in canonical_text)
    if effective_count < policy.min_effective_chars:
        code = "pdf_has_no_text_layer" if suffix == ".pdf" else "document_text_empty"
        _raise_quality(code, "文档没有足够的可识别文字内容", quality)

    quality.update(
        status="warn" if issue_codes else "pass",
        character_count=len(canonical_text),
        effective_character_count=effective_count,
        removed_character_count=max(0, raw_character_count - len(canonical_text)),
    )
    structure = _synchronize_structure(parsed, suffix, results)
    cleaning = {
        "version": policy.version,
        "policy_fingerprint": hashlib.sha256(json.dumps(asdict(policy), sort_keys=True).encode()).hexdigest(),
        "transforms": transforms,
    }
    return CleanedDocument(
        text=canonical_text,
        parsed_structure=structure,
        metadata=metadata,
        quality=quality,
        cleaning=cleaning,
        decision=cast(Literal["pass", "warn"], quality["status"]),
    )


def _decode_text_bytes(raw: bytes) -> tuple[str, dict[str, Any]]:
    if not raw:
        raise DocumentQualityError("document_text_empty", "文档没有可识别的文字内容", {})
    bom_decoders = (
        (b"\x00\x00\xfe\xff", "utf-32"),
        (b"\xff\xfe\x00\x00", "utf-32"),
        (b"\xef\xbb\xbf", "utf-8-sig"),
        (b"\xfe\xff", "utf-16"),
        (b"\xff\xfe", "utf-16"),
    )
    for bom, encoding in bom_decoders:
        if raw.startswith(bom):
            return raw.decode(encoding, errors="strict"), {
                "encoding": encoding,
                "encoding_source": "bom",
                "encoding_confidence": 1.0,
            }
    try:
        return raw.decode("utf-8", errors="strict"), {
            "encoding": "utf-8",
            "encoding_source": "strict_utf8",
            "encoding_confidence": 1.0,
        }
    except UnicodeDecodeError:
        pass

    from charset_normalizer import from_bytes

    candidates: list[tuple[float, str, str]] = []
    for match in from_bytes(raw):
        encoding = str(match.encoding or "").lower().replace("-", "_")
        if encoding not in _ALLOWED_DETECTED_ENCODINGS or float(match.chaos) > 0.10:
            continue
        try:
            decoded = raw.decode(str(match.encoding), errors="strict")
        except (LookupError, UnicodeDecodeError):
            continue
        candidates.append((float(match.chaos), str(match.encoding), decoded))
    if not candidates:
        raise DocumentQualityError(
            "document_encoding_ambiguous",
            "无法可靠识别文档编码，请转换为 UTF-8 后重新上传",
            {},
        )
    candidates.sort(key=lambda item: item[0])
    best = candidates[0]
    if len(candidates) > 1 and abs(candidates[1][0] - best[0]) < 0.01 and candidates[1][2] != best[2]:
        raise DocumentQualityError(
            "document_encoding_ambiguous",
            "文档存在多个可能的字符编码，请转换为 UTF-8 后重新上传",
            {},
        )
    return best[2], {
        "encoding": best[1],
        "encoding_source": "charset_normalizer",
        "encoding_confidence": round(1.0 - best[0], 4),
    }


def _extract_units(parsed: dict[str, Any], suffix: str) -> list[_TextUnit]:
    if suffix == ".pdf" and isinstance(parsed.get("pages"), list):
        return [
            _TextUnit("page", int(page.get("page_number") or index), str(page.get("text") or ""))
            for index, page in enumerate(parsed["pages"], start=1)
            if isinstance(page, dict)
        ]
    if suffix == ".docx" and isinstance(parsed.get("paragraphs"), list):
        return [
            _TextUnit("paragraph", index, str(text or ""))
            for index, text in enumerate(parsed["paragraphs"], start=1)
        ]
    text = str(parsed.get("text") or parsed.get("full_text") or parsed.get("content") or "")
    kind = "line_range" if suffix in _TEXT_SUFFIXES else "document"
    return [_TextUnit(kind, 1, text)]


def _clean_unit(unit: _TextUnit, policy: CleaningPolicy) -> _UnitResult:
    normalized, transforms = _normalize_text(unit.text, policy)
    non_whitespace = sum(not character.isspace() for character in unit.text)
    replacement = unit.text.count("\ufffd")
    illegal_control = sum(
        unicodedata.category(character) == "Cc" and character not in {"\n", "\r", "\t"}
        for character in unit.text
    )
    unassigned = sum(unicodedata.category(character) == "Cn" for character in unit.text)
    private_use = sum(unicodedata.category(character) == "Co" for character in unit.text)
    strong_count = replacement + illegal_control + unassigned
    strong_ratio = strong_count / max(1, non_whitespace)
    issues: list[str] = []
    if replacement:
        issues.append("replacement_characters")
    if illegal_control:
        issues.append("control_characters")
    if unassigned:
        issues.append("unassigned_characters")
    if private_use:
        issues.append("private_use_characters")
    if _likely_mojibake(unit.text):
        issues.append("likely_mojibake")
    if not normalized.strip():
        status: Literal["pass", "warn", "corrupted", "empty"] = "empty"
    elif strong_count >= policy.block_unit_strong_count and strong_ratio >= policy.block_unit_strong_ratio:
        status = "corrupted"
    elif (
        strong_count >= policy.warn_strong_count
        and strong_ratio >= policy.warn_strong_ratio
    ) or private_use or "likely_mojibake" in issues:
        status = "warn"
    else:
        status = "pass"
    return _UnitResult(
        unit=unit,
        text=normalized,
        status=status,
        non_whitespace_count=non_whitespace,
        strong_count=strong_count,
        strong_ratio=strong_ratio,
        issue_codes=issues,
        transforms=transforms,
    )


def _normalize_text(text: str, policy: CleaningPolicy) -> tuple[str, dict[str, int]]:
    crlf_count = text.count("\r\n")
    standalone_cr = text.count("\r") - crlf_count
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    counters = {
        "line_endings_normalized": crlf_count + standalone_cr,
        "blank_lines_removed": 0,
        "horizontal_whitespace_removed": 0,
        "control_characters_replaced": 0,
        "zero_width_characters_removed": 0,
    }
    characters: list[str] = []
    for character in text:
        if character in _ZERO_WIDTH:
            counters["zero_width_characters_removed"] += 1
            continue
        if unicodedata.category(character) == "Cc" and character not in {"\n", "\t"}:
            counters["control_characters_replaced"] += 1
            characters.append(" ")
            continue
        characters.append(character)

    output: list[str] = []
    blank_lines = 0
    in_fence = False
    fence_marker = ""
    horizontal_run = re.compile(rf"[^\S\r\n]{{{policy.max_horizontal_run + 1},}}")
    for raw_line in "".join(characters).split("\n"):
        stripped = raw_line.lstrip()
        marker = stripped[:3] if stripped.startswith(("```", "~~~")) else ""
        if not in_fence:
            matches = list(horizontal_run.finditer(raw_line))
            line = horizontal_run.sub(" ", raw_line).rstrip()
            counters["horizontal_whitespace_removed"] += sum(len(match.group()) - 1 for match in matches)
        else:
            line = raw_line.rstrip()
        if marker and not in_fence:
            in_fence, fence_marker = True, marker
        elif marker and in_fence and marker == fence_marker:
            in_fence, fence_marker = False, ""
        if not line.strip():
            blank_lines += 1
            if blank_lines > policy.max_blank_lines:
                counters["blank_lines_removed"] += 1
                continue
            output.append("")
        else:
            blank_lines = 0
            output.append(line)
    return "\n".join(output).strip(), counters


def _likely_mojibake(text: str) -> bool:
    if not any(marker in text for marker in _MOJIBAKE_MARKERS):
        return False
    before = sum(text.count(marker) for marker in _MOJIBAKE_MARKERS)
    for encoding in ("cp1252", "latin-1"):
        try:
            repaired = text.encode(encoding, errors="strict").decode("utf-8", errors="strict")
        except (UnicodeEncodeError, UnicodeDecodeError):
            continue
        after = sum(repaired.count(marker) for marker in _MOJIBAKE_MARKERS)
        if before and after <= before * 0.2:
            return True
    return False


def _synchronize_structure(parsed: dict[str, Any], suffix: str, results: list[_UnitResult]) -> dict[str, Any]:
    structure = copy.deepcopy(parsed)
    if suffix == ".pdf" and isinstance(structure.get("pages"), list):
        by_number = {result.unit.number: result for result in results}
        for index, page in enumerate(structure["pages"], start=1):
            if not isinstance(page, dict):
                continue
            number = int(page.get("page_number") or index)
            result = by_number.get(number)
            if result:
                page["text"] = result.text if result.status in {"pass", "warn"} else ""
                page["cleaning_status"] = result.status
    elif suffix == ".docx" and isinstance(structure.get("paragraphs"), list):
        structure["paragraphs"] = [
            result.text for result in results if result.status in {"pass", "warn"} and result.text
        ]
    for key in ("text", "content", "full_text"):
        structure.pop(key, None)
    return structure


def _unit_reference(result: _UnitResult, *, include_quality: bool = False) -> dict[str, Any]:
    reference: dict[str, Any] = {"kind": result.unit.kind, "number": result.unit.number}
    if include_quality:
        reference.update(
            effective_character_count=result.non_whitespace_count,
            strong_suspicious_count=result.strong_count,
            strong_suspicious_ratio=round(result.strong_ratio, 6),
            issue_codes=result.issue_codes,
        )
    return reference


def _merge_counts(groups: Iterable[Mapping[str, int]]) -> dict[str, int]:
    merged: dict[str, int] = {}
    for group in groups:
        for key, value in group.items():
            merged[key] = merged.get(key, 0) + int(value)
    return merged


def _ordered_unique(values: Iterable[str]) -> list[str]:
    return list(dict.fromkeys(value for value in values if value))


def _max_blank_run(text: str) -> int:
    longest = current = 0
    for character in text:
        current = current + 1 if character.isspace() else 0
        longest = max(longest, current)
    return longest


def _raise_quality(code: str, detail: str, quality: dict[str, Any]) -> None:
    quality["status"] = "block"
    raise DocumentQualityError(code, detail, quality)
