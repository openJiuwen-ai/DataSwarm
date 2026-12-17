# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Protected keys and atomic JSON snapshots for knowledge service settings."""
from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path

from cryptography.fernet import Fernet


class Conflict(ValueError):
    """The form was based on an older revision."""


class ConnectionFailed(ValueError):
    """A sanitized connectivity diagnostic."""


def credential_cipher(key: Path, *, create: bool = False) -> Fernet:
    """Keep credentials out of configuration exports. Both files require a protected data directory."""
    if create and not key.exists():
        # The caller holds the instance writer lock.
        with os.fdopen(os.open(key, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as stream:
            stream.write(Fernet.generate_key())
            stream.flush()
            os.fsync(stream.fileno())
    try:
        return Fernet(key.read_bytes())
    except (ValueError, FileNotFoundError):
        raise ValueError("无法读取凭据密钥，请核对配置和密钥备份") from None


def store_snapshot(target: Path, data: dict) -> None:
    """Replace a complete configuration after writing and flushing a private file."""
    fd, name = tempfile.mkstemp(dir=target.parent, prefix=f".{target.stem}-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(data, stream, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, target)
    finally:
        Path(name).unlink(missing_ok=True)
