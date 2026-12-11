# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""本地数据文件路径沙箱。"""

from __future__ import annotations

import os
from pathlib import Path

from .errors import FileAccessError


def allowed_roots() -> list[Path]:
    raw = os.environ.get("JIUWENSWARM_DATA_ROOTS", "").strip()
    if raw:
        values = raw.split(os.pathsep)
    else:
        values = [str(Path.cwd() / "data")]
    return [Path(value).expanduser().resolve() for value in values if value.strip()]


def staged_cache_root() -> Path:
    """返回远端文件的受控本地缓存根目录。

    FTP/SFTP/HDFS 下载后交给 DuckDB 查询。缓存路径不能由用户指定的远端路径
    直接决定，以避免目录穿越。
    """
    raw = os.environ.get("JIUWENSWARM_STAGED_CACHE", "").strip()
    root = Path(raw).expanduser() if raw else (allowed_roots()[0] / ".staged")
    root = root.resolve()
    root.mkdir(parents=True, exist_ok=True)
    return root


def staged_cache_quota_bytes() -> int:
    """暂存目录总配额（字节）。默认 2 GiB，超限时按最旧优先清理。"""
    raw = os.environ.get("JIUWENSWARM_STAGED_CACHE_QUOTA", "").strip()
    try:
        value = int(raw) if raw else 0
    except ValueError:
        value = 0
    return value if value > 0 else 2 * 1024 * 1024 * 1024


def staged_cache_ttl_seconds() -> int:
    """暂存文件的最大保留时长（秒）。默认 7 天。"""
    raw = os.environ.get("JIUWENSWARM_STAGED_CACHE_TTL", "").strip()
    try:
        value = int(raw) if raw else 0
    except ValueError:
        value = 0
    return value if value > 0 else 7 * 24 * 3600


def resolve_staged_path(value: str) -> Path:
    """校验一个路径确实落在暂存根目录内（防目录穿越）。"""
    root = staged_cache_root()
    resolved = Path(value).expanduser().resolve()
    if resolved != root and root not in resolved.parents:
        raise FileAccessError(f"staged path escapes cache root: {value}")
    return resolved


_GLOB_CHARS = ("*", "?", "[")


def _is_glob(value: str) -> bool:
    return any(ch in value for ch in _GLOB_CHARS)


def _within(path: Path, roots: list[Path]) -> bool:
    return any(path == root or root in path.parents for root in roots)


def _glob_base(path: Path) -> Path:
    """通配模式里第一个通配段之前的目录（``/data/2024/*.parquet`` → ``/data/2024``）。"""
    parts = []
    for part in path.parts:
        if _is_glob(part):
            break
        parts.append(part)
    return Path(*parts) if parts else path


def resolve_local_path(value: str, must_exist: bool = True) -> Path:
    """校验并解析本地数据文件路径（文件、目录或 ``*.parquet`` 这类通配模式）。

    相对路径相对第一个数据根目录解析，且必须落在根目录内；绝对路径是用户显式注册的
    位置，不受根目录限制（见 test_local_path_allows_absolute_paths_outside_data_roots）。
    通配模式按其所在目录校验，并要求至少匹配到一个文件。
    """
    if not value or "://" in value:
        raise FileAccessError("a local relative path is required")
    candidate = Path(value).expanduser()
    roots = allowed_roots()
    if candidate.is_absolute():
        resolved = candidate.resolve()
    else:
        resolved = (roots[0] / candidate).resolve()
        if not _within(_glob_base(resolved) if _is_glob(value) else resolved, roots):
            raise FileAccessError("relative file path is outside allowed data roots")
    if must_exist:
        if _is_glob(value):
            base = _glob_base(resolved)
            if not base.is_dir() or not any(base.glob(str(resolved.relative_to(base)))):
                raise FileAccessError(f"no files match: {value}")
        elif not resolved.exists():
            raise FileAccessError(f"file not found: {value}")
    return resolved
