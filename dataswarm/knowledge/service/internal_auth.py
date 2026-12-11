# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Shared authentication secrets for loopback-only internal HTTP calls."""

from __future__ import annotations

import os
import secrets
import time
from pathlib import Path

from dataswarm.knowledge.engine.common.paths import get_user_workspace_dir

_STRUCT_CHANGE_ENV = "JIUWENSWARM_STRUCT_CHANGE_TOKEN"
_STRUCT_CHANGE_FILE = "internal-struct-change.token"


def get_struct_change_token() -> str:
    """Return the per-instance token, creating it atomically when needed."""
    configured = os.environ.get(_STRUCT_CHANGE_ENV, "").strip()
    if configured:
        return configured

    token_path = Path(get_user_workspace_dir()) / "config" / _STRUCT_CHANGE_FILE
    token_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        existing = token_path.read_text(encoding="utf-8").strip()
        if existing:
            return existing
    except FileNotFoundError:
        pass

    generated = secrets.token_urlsafe(32)
    try:
        fd = os.open(token_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError as exc:
        # Another process may have won O_EXCL but not flushed its token yet.
        for _ in range(20):
            existing = token_path.read_text(encoding="utf-8").strip()
            if existing:
                return existing
            time.sleep(0.01)
        raise RuntimeError(f"internal token file is empty: {token_path}") from exc
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        stream.write(generated)
        stream.flush()
        os.fsync(stream.fileno())
    return generated


__all__ = ["get_struct_change_token"]
