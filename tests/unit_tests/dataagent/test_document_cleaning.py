# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
from __future__ import annotations

from pathlib import Path
from urllib.parse import urlparse

import pytest

from dataswarm.knowledge.engine.knowledge.document_cleaning import DocumentQualityError, clean_parsed_document


def _clean(parsed: dict, suffix: str = ".pdf", raw_bytes: bytes | None = None):
    return clean_parsed_document(
        parsed,
        file_path=Path(f"fixture{suffix}"),
        raw_bytes=raw_bytes,
    )


def test_compacts_large_whitespace_runs_and_is_idempotent():
    raw = "标题            正文\n\n\n\n\n下一段"
    cleaned = _clean({"full_text": raw}, ".html")

    assert cleaned.text == "标题 正文\n\n\n下一段"
    assert cleaned.cleaning["transforms"]["horizontal_whitespace_removed"] == 11
    assert cleaned.cleaning["transforms"]["blank_lines_removed"] == 2

    repeated = _clean({"full_text": cleaned.text}, ".html")
    assert repeated.text == cleaned.text
    assert not any(repeated.cleaning["transforms"].values())


def test_markdown_fenced_code_preserves_preformatted_whitespace():
    raw = "正文            内容\n```python\nvalue =            1\n```"
    cleaned = _clean({}, ".md", raw.encode())

    assert "正文 内容" in cleaned.text
    assert "value =            1" in cleaned.text


def test_pdf_records_blank_pages_and_reassembles_from_usable_pages():
    cleaned = _clean(
        {
            "pages": [
                {"page_number": 1, "text": "第一页正文"},
                {"page_number": 2, "text": "  \n\t"},
                {"page_number": 3, "text": "第三页正文"},
            ],
            "full_text": "不应采用的另一份全文",
        }
    )

    assert cleaned.text == "第一页正文\n\n第三页正文"
    assert cleaned.quality["empty_units"] == [{"kind": "page", "number": 2}]
    assert cleaned.quality["status"] == "warn"
    assert cleaned.parsed_structure["pages"][1]["cleaning_status"] == "empty"
    assert cleaned.parsed_structure["pages"][1]["text"] == ""


def test_single_corrupted_page_below_document_coverage_is_skipped_with_warning():
    good = "可" * 1000
    corrupted = "\ufffd" * 20 + "坏" * 380
    cleaned = _clean(
        {"pages": [{"page_number": 1, "text": good}, {"page_number": 100, "text": corrupted}]}
    )

    assert cleaned.text == good
    assert cleaned.quality["status"] == "warn"
    assert cleaned.quality["corrupted_character_ratio"] < 0.30
    assert cleaned.quality["corrupted_units"][0]["number"] == 100
    assert cleaned.parsed_structure["pages"][1]["text"] == ""


def test_corrupted_units_covering_thirty_percent_blocks_document():
    good = "可" * 600
    corrupted = "\ufffd" * 20 + "坏" * 380

    with pytest.raises(DocumentQualityError) as captured:
        _clean({"pages": [{"page_number": 1, "text": good}, {"page_number": 2, "text": corrupted}]})

    assert captured.value.code == "document_text_corrupted"
    assert captured.value.quality["status"] == "block"
    assert captured.value.quality["corrupted_character_ratio"] == 0.4


def test_short_text_is_not_blocked_by_suspicious_ratio_alone():
    cleaned = _clean({"full_text": "正常\ufffd\ufffd"}, ".html")

    assert cleaned.text == "正常\ufffd\ufffd"
    assert cleaned.decision == "warn"


def test_unit_requires_count_and_ratio_to_be_corrupted():
    with pytest.raises(DocumentQualityError) as captured:
        _clean({"full_text": "\ufffd" * 20 + "正文" * 190}, ".html")

    assert captured.value.code == "document_text_corrupted"


@pytest.mark.parametrize(
    ("text", "encoding"),
    [
        ("简体中文编码识别段落。" * 20, "gb18030"),
        ("繁體中文編碼識別段落。" * 20, "big5"),
    ],
)
def test_text_decoding_supports_common_chinese_encodings(text: str, encoding: str):
    cleaned = _clean({}, ".txt", text.encode(encoding))

    assert cleaned.text == text
    assert cleaned.metadata["encoding"].lower().replace("-", "_") == encoding
    assert cleaned.metadata["encoding_source"] == "charset_normalizer"


@pytest.mark.parametrize(
    ("raw", "expected_encoding_source"),
    [
        ("严格 UTF-8".encode(), "strict_utf8"),
        ("带 BOM 的 UTF-16".encode("utf-16"), "bom"),
    ],
)
def test_text_decoding_prefers_strict_utf8_and_bom(raw: bytes, expected_encoding_source: str):
    cleaned = _clean({}, ".txt", raw)

    assert cleaned.metadata["encoding_source"] == expected_encoding_source
    assert "UTF" in cleaned.text


def test_unreliable_text_encoding_is_rejected():
    with pytest.raises(DocumentQualityError) as captured:
        _clean({}, ".txt", b"\x81\x81\x81")

    assert captured.value.code == "document_encoding_ambiguous"


def test_document_api_returns_structured_quality_error(monkeypatch):
    from dataswarm.knowledge.engine.knowledge import api, documents

    class _Handler:
        def __init__(self):
            self.headers = {}
            self.response = None

        def _write_json(self, status, payload):
            self.response = (status, payload)

    monkeypatch.setattr(api, "_body", lambda _handler: {"file_name": "broken.txt", "content_base64": "AA=="})
    monkeypatch.setattr(
        documents,
        "upload_and_parse",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            DocumentQualityError(
                "document_encoding_ambiguous",
                "无法可靠识别文档编码",
                {"status": "block"},
            )
        ),
    )
    handler = _Handler()

    api.handle_post(handler, urlparse("/api/dataagent/knowledge/documents/upload"))

    assert handler.response == (
        422,
        {
            "error": "document_encoding_ambiguous",
            "detail": "无法可靠识别文档编码",
            "quality": {"status": "block"},
        },
    )
