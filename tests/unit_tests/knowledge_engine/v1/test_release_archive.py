# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Release ZIP 包安全边界：固定条目、路径穿越/重复/未知条目与 digest 校验。"""

from __future__ import annotations

import io
import json
import warnings
import zipfile
from typing import Any

import pytest

from dataswarm.knowledge.engine.release import archive, content, protocol


def _document() -> dict[str, Any]:
    return protocol.new_document(terms=[{"term_id": "t1", "name": "GMV"}])


def _manifest(document: dict[str, Any], **overrides: Any) -> dict[str, Any]:
    manifest = {
        "format_version": protocol.FORMAT_VERSION,
        "package_kind": archive.PACKAGE_KIND,
        "content_digest": content.logical_digest(document),
        "release_id": document["release_id"],
    }
    manifest.update(overrides)
    return manifest


def _zip_entries(entries: dict[str, bytes] | list[tuple[str, bytes]]) -> bytes:
    buffer = io.BytesIO()
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)  # 构造重复条目时 zipfile 只警告
        with zipfile.ZipFile(buffer, "w") as package:
            for name, data in (entries.items() if isinstance(entries, dict) else entries):
                package.writestr(name, data)
    return buffer.getvalue()


def _package_bytes(document: dict[str, Any], manifest: dict[str, Any] | None = None) -> bytes:
    return _zip_entries({
        archive.CONTENT_NAME: content.canonical_bytes(document),
        archive.MANIFEST_NAME: json.dumps(manifest or _manifest(document), ensure_ascii=False,
                                          sort_keys=True, separators=(",", ":")).encode("utf-8"),
    })


def test_package_and_unpack_round_trip_is_deterministic() -> None:
    document = _document()
    first = archive.package_release(document)
    second = archive.package_release(document)
    assert first == second
    package = archive.unpack_release(first)
    assert package == document
    assert package["terms"][0]["term_id"] == "t1"
    assert content.logical_digest(package) == content.logical_digest(document)


def test_unpack_rejects_unsafe_and_unknown_entries() -> None:
    document = _document()
    manifest = json.dumps(_manifest(document), ensure_ascii=False).encode("utf-8")
    body = content.canonical_bytes(document)
    with pytest.raises(archive.PackageFormatError, match="路径穿越"):
        archive.unpack_release(_zip_entries({archive.CONTENT_NAME: body, archive.MANIFEST_NAME: manifest,
                                             "../evil.txt": b"x"}))
    with pytest.raises(archive.PackageFormatError, match="未知条目"):
        archive.unpack_release(_zip_entries({archive.CONTENT_NAME: body, archive.MANIFEST_NAME: manifest,
                                             "extra.txt": b"x"}))
    with pytest.raises(archive.PackageFormatError, match="重复条目"):
        archive.unpack_release(_zip_entries([(archive.CONTENT_NAME, body), (archive.MANIFEST_NAME, manifest),
                                             (archive.CONTENT_NAME, body)]))
    with pytest.raises(archive.PackageFormatError, match="目录条目"):
        archive.unpack_release(_zip_entries({archive.CONTENT_NAME: body, archive.MANIFEST_NAME: manifest,
                                             "folder/": b""}))


def test_unpack_rejects_missing_entries_and_bad_zip() -> None:
    document = _document()
    with pytest.raises(archive.PackageFormatError, match="缺少必要条目"):
        archive.unpack_release(_zip_entries({archive.CONTENT_NAME: content.canonical_bytes(document)}))
    with pytest.raises(archive.PackageFormatError, match="不是合法的 ZIP"):
        archive.unpack_release(b"plain-text")


def test_unpack_rejects_digest_and_manifest_mismatch() -> None:
    document = _document()
    bad_digest = _package_bytes(document, _manifest(document, content_digest="0" * 64))
    with pytest.raises(archive.PackageFormatError, match="content_digest"):
        archive.unpack_release(bad_digest)
    bad_source = _package_bytes(document, _manifest(document, release_id="0" * 64))
    with pytest.raises(archive.PackageFormatError, match="release_id"):
        archive.unpack_release(bad_source)
    bad_kind = _package_bytes(document, _manifest(document, package_kind="other"))
    with pytest.raises(archive.PackageFormatError, match="package_kind"):
        archive.unpack_release(bad_kind)


def test_unpack_rejects_oversized_package(monkeypatch: pytest.MonkeyPatch) -> None:
    document = _document()
    data = _package_bytes(document)
    monkeypatch.setattr(archive, "MAX_PACKAGE_BYTES", max(1, len(data) - 1))
    with pytest.raises(archive.PackageFormatError, match="大小上限"):
        archive.unpack_release(data)
