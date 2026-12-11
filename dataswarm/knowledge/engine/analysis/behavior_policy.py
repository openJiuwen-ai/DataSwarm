# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Versioned analysis guidance shared by tool receipts and isolated workers."""
from __future__ import annotations

from functools import lru_cache
from pathlib import Path

VERSION = "effort-behavior-v1"
_REFERENCES = {VERSION: "effort-v1.md"}
_REFERENCE_DIR = Path(__file__).resolve().parent / "references"


@lru_cache(maxsize=None)
def rules(version: str) -> str:
    """Read immutable, packaged skill guidance; unversioned analyses stay legacy.

    Raises:
        ValueError: The saved policy version is not supported by this runtime.
        OSError: The packaged policy resource is missing or unreadable.
    """
    if not version:
        return ""
    if version not in _REFERENCES:
        raise ValueError(f"unsupported analysis behavior policy: {version}")
    return (_REFERENCE_DIR / _REFERENCES[version]).read_text(encoding="utf-8").strip()


def receipt(state: dict) -> dict:
    """Return all three rules once in a new receipt, never select a static prefix."""
    version = state.get("behavior_policy_version", "")
    return {"version": version, "rules": rules(version)}


def selection(state: dict) -> dict:
    """Expose only the server-owned choice in volatile request-tail state."""
    return {"analysis_effort": state.get("analysis_effort", "standard"),
            "behavior_policy_version": state.get("behavior_policy_version", "")}


def decision_hint(state: dict) -> str:
    """Point volatile feedback to the selected policy without repeating its rules."""
    if state.get("phase") == "closing":
        return "全局收尾：仅整理已有证据并finish，不再规划或取证。"
    return ("综合已有答案，按behavior_policy中所选analysis_effort的验证与停止标准判断是否充分；"
            "充分则finish，需补证或有价值的验证则沿用review-core及其回执继续，不能仅因任务已返回而结束。")
