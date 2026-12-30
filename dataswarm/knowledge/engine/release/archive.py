# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Release 包 ZIP 打包与安全解包（设计《01-语义模型与Release》§3/§4）。

ZIP 只承载 manifest 与 canonical 内容文档两个固定条目；压缩方式、时间戳和条目顺序
不参与逻辑 digest（digest 仍由 ``content.logical_digest`` 计算）。解包侧对基础安全
边界做 fail-closed 校验：路径穿越、重复条目、未知条目、加密条目、异常膨胀/大小限制
与 digest 不匹配一律拒绝。
"""

from __future__ import annotations

import io
import json
import zipfile
from typing import Any

from . import content, protocol

MANIFEST_NAME = "manifest.json"
CONTENT_NAME = "content.json"
PACKAGE_KIND = "dataswarm.release"
MAX_PACKAGE_BYTES = 64 * 1024 * 1024
MAX_EXPANDED_BYTES = 256 * 1024 * 1024
_MAX_ENTRIES = 2
_ALLOWED_ENTRIES = frozenset({MANIFEST_NAME, CONTENT_NAME})


class PackageFormatError(ValueError):
    """ZIP 包结构/安全/digest 校验失败；``issues`` 是脱敏后的原因列表。"""

    def __init__(self, issues: list[str]) -> None:
        super().__init__("; ".join(issues))
        self.issues = list(issues)


def _zip_info(name: str) -> zipfile.ZipInfo:
    info = zipfile.ZipInfo(name, date_time=(2020, 1, 1, 0, 0, 0))
    info.compress_type = zipfile.ZIP_DEFLATED
    info.external_attr = 0o600 << 16
    return info


def package_release(document: dict[str, Any]) -> bytes:
    """Package only canonical content and its derived identity, never the installing environment."""
    if document.get("format_version") != protocol.FORMAT_VERSION:
        raise PackageFormatError(["只支持当前 Release 内容格式，不接受旧 Release 包"])
    protocol.validate_document(document)
    digest = protocol.logical_digest(document)
    manifest = {"format_version": protocol.FORMAT_VERSION, "package_kind": PACKAGE_KIND,
                "content_digest": digest, "release_id": protocol.RELEASE_PREFIX + digest}
    manifest_bytes = json.dumps(manifest, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    content_bytes = content.canonical_bytes(document)
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(_zip_info(CONTENT_NAME), content_bytes)
        archive.writestr(_zip_info(MANIFEST_NAME), manifest_bytes)
    return buffer.getvalue()


def _reject_entry_name(name: str) -> str:
    if not name or "\x00" in name:
        return "包内条目名非法"
    if name.startswith(("/", "\\", "../")) or "\\" in name or "/../" in name or name == "..":
        return "包内条目路径穿越被拒绝"
    if name.endswith("/"):
        return "包内不允许目录条目"
    if name not in _ALLOWED_ENTRIES:
        return f"包内包含未知条目: {name}"
    return ""


def _read_entries(data: bytes) -> tuple[dict[str, bytes], list[str]]:
    issues: list[str] = []
    if not data:
        return {}, ["Release 包为空"]
    if len(data) > MAX_PACKAGE_BYTES:
        return {}, [f"Release 包超过大小上限（{MAX_PACKAGE_BYTES} 字节）"]
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except (zipfile.BadZipFile, OSError, ValueError):
        return {}, ["Release 包不是合法的 ZIP 文件"]
    with archive:
        infos = archive.infolist()
        if len(infos) > _MAX_ENTRIES:
            issues.append(f"Release 包条目数超过上限（{_MAX_ENTRIES}）")
        seen: set[str] = set()
        expanded = 0
        for info in infos:
            problem = _reject_entry_name(info.filename)
            if problem:
                issues.append(problem)
                continue
            if info.filename in seen:
                issues.append(f"Release 包含重复条目: {info.filename}")
                continue
            seen.add(info.filename)
            if info.flag_bits & 0x1:
                issues.append(f"Release 包不允许加密条目: {info.filename}")
                continue
            if info.file_size > MAX_EXPANDED_BYTES:
                issues.append("Release 包解压后体积超过上限")
                continue
            expanded += int(info.file_size)
            if expanded > MAX_EXPANDED_BYTES:
                issues.append("Release 包解压后总体积超过上限")
                continue
        if issues:
            return {}, issues
        missing = sorted(_ALLOWED_ENTRIES - seen)
        if missing:
            return {}, [f"Release 包缺少必要条目: {', '.join(missing)}"]
        entries: dict[str, bytes] = {}
        for name in (MANIFEST_NAME, CONTENT_NAME):
            try:
                raw = archive.read(name)
            except (zipfile.BadZipFile, RuntimeError, OSError, ValueError):
                issues.append(f"Release 包条目读取失败: {name}")
                continue
            if len(raw) > MAX_EXPANDED_BYTES:
                issues.append("Release 包解压后体积超过上限")
                continue
            entries[name] = raw
    return entries, issues


def unpack_release(data: bytes) -> dict[str, Any]:
    """Validate and unpack a Release ZIP package into a package document.

    Args:
        data: Raw ZIP bytes.

    Returns:
        The validated semantic document with its derived release_id.

    Raises:
        PackageFormatError: On unsafe ZIP structure, malformed manifest/content, or digest mismatch.
    """
    entries, issues = _read_entries(data)
    if issues:
        raise PackageFormatError(issues)
    try:
        manifest = json.loads(entries[MANIFEST_NAME].decode("utf-8"))
        document = json.loads(entries[CONTENT_NAME])
        protocol.validate_document(document)
    except protocol.ProtocolError as exc:
        raise PackageFormatError([str(exc)]) from None
    except (ValueError, TypeError, UnicodeDecodeError):
        raise PackageFormatError(["Release 包的 manifest.json 或 content.json 不是合法 JSON 文档"]) from None
    if not isinstance(manifest, dict):
        raise PackageFormatError(["manifest.json 必须是对象"])
    version = manifest.get("format_version")
    if version != protocol.FORMAT_VERSION:
        raise PackageFormatError([f"不支持的包格式版本 format_version={version!r}"])
    if manifest.get("package_kind") != PACKAGE_KIND:
        raise PackageFormatError(["manifest.json 的 package_kind 不是 Release 包"])
    try:
        digest = protocol.logical_digest(document)
    except (TypeError, ValueError) as exc:
        raise PackageFormatError([str(exc)]) from None
    declared = str(manifest.get("content_digest") or "")
    if not declared or declared != digest:
        raise PackageFormatError(["manifest.json 的 content_digest 与内容重算的摘要不一致"])
    if manifest.get("release_id") != protocol.RELEASE_PREFIX + digest:
        raise PackageFormatError(["manifest.json 的 release_id 与内容摘要不一致"])
    if set(manifest) != {"format_version", "package_kind", "content_digest", "release_id"}:
        raise PackageFormatError(["manifest.json 包含未知字段"])
    return {**document, "release_id": manifest["release_id"]}


def read_manifest(data: bytes) -> dict[str, Any] | None:
    """Best-effort manifest preview of an uploaded package（导入确认用）。

    不是导入校验路径：结构上任何问题都返回 ``None``，严格的安全与 digest 校验在
    finalize 时执行。上传确认视图只展示溯源字段，让用户在 finalize 前知道「这是
    哪个版本导出的包」。
    """
    try:
        entries, issues = _read_entries(data)
        if issues:
            return None
        raw = entries.get(MANIFEST_NAME)
        if raw is None:
            return None
        manifest = json.loads(raw.decode("utf-8"))
        return manifest if isinstance(manifest, dict) else None
    except (ValueError, OSError, KeyError, TypeError, zipfile.BadZipFile):
        # 解码/JSON/ZIP 结构问题都按「预览不可读」处理；严格校验在 finalize
        return None
