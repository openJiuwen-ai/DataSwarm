# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""JSON 原子写：巡检 manifest、巡检结果、向量缓存共用的一处实现。"""

from __future__ import annotations

import json

import pytest

from dataswarm.knowledge.engine.common import atomic_json


def test_writes_utf8_json_and_creates_parent(tmp_path):
    target = tmp_path / "runs" / "r1" / "manifest.json"
    atomic_json.write_json_atomic(target, {"维度": "完整性", "n": 1})
    text = target.read_text(encoding="utf-8")
    assert text == json.dumps({"维度": "完整性", "n": 1}, ensure_ascii=False, indent=2)
    assert not (target.parent / "manifest.json.tmp").exists()


def test_compact_format_for_caches(tmp_path):
    target = tmp_path / "cache.json"
    atomic_json.write_json_atomic(target, {"a": [1, 2]}, indent=None)
    assert target.read_text(encoding="utf-8") == '{"a": [1, 2]}'


def test_failed_write_keeps_previous_content(monkeypatch, tmp_path):
    """序列化失败时目标文件保持原样：读方不会看到写了一半的内容。"""
    target = tmp_path / "manifest.json"
    atomic_json.write_json_atomic(target, {"status": "running"})
    with pytest.raises(TypeError):
        atomic_json.write_json_atomic(target, {"bad": object()})
    assert json.loads(target.read_text(encoding="utf-8")) == {"status": "running"}

    def fail_replace(self, _target):
        raise OSError("disk full")

    monkeypatch.setattr(type(target), "replace", fail_replace)
    with pytest.raises(OSError):
        atomic_json.write_json_atomic(target, {"status": "done"})
    assert json.loads(target.read_text(encoding="utf-8")) == {"status": "running"}
