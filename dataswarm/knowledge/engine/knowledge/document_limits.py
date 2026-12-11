# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Bound document expansion before normal parsing and extraction."""
from __future__ import annotations

import json
import subprocess
import sys
import zipfile
from xml.parsers import expat
from pathlib import Path
from typing import Iterable

from .document_cleaning import DocumentQualityError

MAX_FILE_BYTES = 30 * 1024 * 1024
MAX_EXPANDED_BYTES = 100 * 1024 * 1024
MAX_TEXT_BYTES = 20 * 1024 * 1024
MAX_ZIP_MEMBERS = 10_000


def check_size(actual: int, limit: int, kind: str) -> None:
    """Reject excess bytes with an actionable, structured error."""
    if actual > limit:
        raise DocumentQualityError("document_size_limit", f"{kind}大小 {actual} 超过上限 {limit} 字节，请拆分文档",
                                   {"kind": kind, "actual": actual, "limit": limit})


def check_texts(texts: Iterable[str]) -> None:
    """Count UTF-8 bytes incrementally before joining document units."""
    total = 0
    for index, text in enumerate(texts):
        if index:
            total += 2  # canonical separator
        # Avoid allocating a second full-sized UTF-8 representation.
        for offset in range(0, len(text), 65536):
            total += len(text[offset:offset + 65536].encode("utf-8"))
            check_size(total, MAX_TEXT_BYTES, "解析正文")
    check_size(total, MAX_TEXT_BYTES, "解析正文")


def check_container(path: Path) -> None:
    """Check declared and actual DOCX expansion without extracting to disk."""
    check_size(path.stat().st_size, MAX_FILE_BYTES, "原文件")
    if path.suffix.lower() != ".docx":
        return
    with zipfile.ZipFile(path) as archive:
        members = archive.infolist()
        check_size(len(members), MAX_ZIP_MEMBERS, "压缩成员数量")
        check_size(sum(info.file_size for info in members), MAX_EXPANDED_BYTES, "解压内容")
        total = 0
        for info in members:
            with archive.open(info) as stream:
                while block := stream.read(min(65536, MAX_EXPANDED_BYTES - total + 1)):
                    total += len(block)
                    check_size(total, MAX_EXPANDED_BYTES, "解压内容")
        # Reject an oversized main body before python-docx joins paragraphs.
        if "word/document.xml" in archive.namelist():
            parser = expat.ParserCreate(namespace_separator="}")
            text_bytes = 0
            in_text = False

            def start(name, _attrs):
                nonlocal in_text, text_bytes
                in_text = name.endswith("}t")
                if in_text:
                    text_bytes += 2

            def end(_name):
                nonlocal in_text
                in_text = False

            def content(value):
                nonlocal text_bytes
                if in_text:
                    text_bytes += len(value.encode("utf-8"))
                    check_size(text_bytes, MAX_TEXT_BYTES, "解析正文")

            parser.StartElementHandler = start
            parser.EndElementHandler = end
            parser.CharacterDataHandler = content
            with archive.open("word/document.xml") as stream:
                while block := stream.read(65536):
                    parser.Parse(block, False)
                parser.Parse(b"", True)


def parse_bounded_pdf(path: Path) -> dict:
    """Run PDF decoding in an isolated process with bounded decoded streams."""
    try:
        result = subprocess.run(
            [sys.executable, "-m", "dataswarm.knowledge.engine.knowledge.pdf_bounded_parser", str(path)],
            capture_output=True, timeout=120, check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise DocumentQualityError("document_parse_limit", "PDF 解析超时，请选择页区间或拆分文档", {}) from exc
    try:
        payload = json.loads(result.stdout)
    except (ValueError, UnicodeDecodeError) as exc:
        raise DocumentQualityError("document_parse_limit", "PDF 超出安全解析资源限制，请拆分文档", {}) from exc
    if "error" in payload:
        raise DocumentQualityError(payload["error"], payload["detail"], payload.get("quality") or {})
    return payload["parsed"]
