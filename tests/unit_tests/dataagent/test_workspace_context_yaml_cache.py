# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""datasource.yaml 解析缓存：内容不变不重复解析，内容一变立即生效，调用方拿到的是互不影响的副本。"""

from __future__ import annotations

import pytest

from dataswarm.knowledge.engine.common import workspace_context


@pytest.fixture
def datasource_yaml(monkeypatch, tmp_path):
    path = tmp_path / "datasource.yaml"
    monkeypatch.setattr(workspace_context, "_config_path", lambda: path)
    monkeypatch.setattr(workspace_context, "_YAML_CACHE", {})
    return path


def _count_parses(monkeypatch) -> list[str]:
    parsed: list[str] = []
    real = workspace_context.yaml.safe_load

    def counting(text):
        parsed.append(text)
        return real(text)

    monkeypatch.setattr(workspace_context.yaml, "safe_load", counting)
    return parsed


def test_unchanged_file_is_parsed_once(monkeypatch, datasource_yaml):
    datasource_yaml.write_text("default_db: sqlite:///a.db\n", encoding="utf-8")
    parsed = _count_parses(monkeypatch)
    for _ in range(3):
        assert workspace_context._load_yaml() == {"default_db": "sqlite:///a.db"}
    assert len(parsed) == 1


def test_same_size_rewrite_is_picked_up_immediately(monkeypatch, datasource_yaml):
    """同尺寸快速改写（文件时间可能不变）也要读到新内容：缓存按内容判定。"""
    datasource_yaml.write_text("default_db: sqlite:///a.db\n", encoding="utf-8")
    assert workspace_context._load_yaml()["default_db"] == "sqlite:///a.db"
    datasource_yaml.write_text("default_db: sqlite:///b.db\n", encoding="utf-8")
    assert workspace_context._load_yaml()["default_db"] == "sqlite:///b.db"
    assert workspace_context.resolve().business_db_ref == "sqlite:///b.db"


def test_callers_get_independent_copies(datasource_yaml):
    datasource_yaml.write_text("workspaces:\n  ws1:\n    default_db: sqlite:///a.db\n", encoding="utf-8")
    first = workspace_context._load_yaml()
    first["workspaces"]["ws1"]["default_db"] = "mutated"
    assert workspace_context._load_yaml()["workspaces"]["ws1"]["default_db"] == "sqlite:///a.db"


def test_missing_and_invalid_files_behave_as_before(datasource_yaml):
    assert workspace_context._load_yaml() == {}
    datasource_yaml.write_text("default_db: [unclosed\n", encoding="utf-8")
    with pytest.raises(workspace_context.WorkspaceContextError):
        workspace_context._load_yaml()
