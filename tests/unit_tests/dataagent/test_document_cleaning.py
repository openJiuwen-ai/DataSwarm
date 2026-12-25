# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
from __future__ import annotations

from pathlib import Path

import pytest

from dataswarm.knowledge.engine.common import workspace_context
from dataswarm.knowledge.engine.knowledge.document_cleaning import DocumentQualityError, clean_parsed_document
from dataswarm.knowledge.service.v1.domains import knowledge  # noqa: F401  登记 /v1 知识接口
from tests.unit_tests.knowledge_engine.v1.edke_helpers import call, memory_store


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
    """文档质量拒绝走稳定错误：对外的码是业务层码的大写形式，说明和质量结论分开给。"""
    from types import SimpleNamespace

    from dataswarm.knowledge.engine.knowledge import documents

    def reject(*_args, **_kwargs):
        raise DocumentQualityError("document_encoding_ambiguous", "无法可靠识别文档编码", {"status": "block"})

    monkeypatch.setattr(documents, "upload_and_parse", reject)
    # /v1 的地址里带工作空间，路由会先解析它；这里只需要它解析得出编号
    monkeypatch.setattr(workspace_context, "resolve",
                        lambda _workspace_id=None: SimpleNamespace(workspace_id="ws-test"))
    monkeypatch.setattr(workspace_context, "set_current", lambda _workspace_id=None: None)
    monkeypatch.setattr(workspace_context, "reset", lambda _token: None)

    with memory_store():
        status, payload = call("POST", "/v1/workspaces/ws-test/knowledge/documents:upload",
                               {"file_name": "broken.txt", "content_base64": "AA=="},
                               {"Idempotency-Key": "upload-broken"})

    assert status == 422
    assert payload["error"] == {
        "code": "DOCUMENT_ENCODING_AMBIGUOUS",
        "message": "无法可靠识别文档编码",
        "retryable": False,
        "details": {"quality": {"status": "block"}},
    }
