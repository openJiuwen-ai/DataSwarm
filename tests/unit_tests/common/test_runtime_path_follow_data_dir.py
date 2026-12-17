# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""运行时路径解析必须跟随 JIUWENSWARM_DATA_DIR。

dataswarm_boot 注入 JIUWENSWARM_DATA_DIR 隔离数据目录后，metrics LLM 配置、
knowledge 导入根、schema 运行时候选、personal_context 固定目录若硬编码
``~/.jiuwenswarm`` 会让隔离形态的数据读写串到基座目录（2026-11-02 方案B
同批收口的四组调用点）。

引擎（dataswarm/knowledge）自己定位数据目录：没有设置环境变量时用 ``~/.dataswarm``
（单元测试进程里换成临时目录，见 tests/conftest.py），不再跟随基座的目录。
"""
from __future__ import annotations

from pathlib import Path

import pytest

from jiuwenswarm.common import paths as common_paths


def _reset_workspace_cache(monkeypatch) -> None:
    """清基座 get_user_workspace_dir 的模块级缓存，让本条测试的 env 生效。"""
    monkeypatch.setattr(common_paths, "_workspace_base_dir", None)


def test_metrics_default_config_path_follows_data_dir(monkeypatch, tmp_path):
    monkeypatch.setenv("JIUWENSWARM_DATA_DIR", str(tmp_path))
    from dataswarm.knowledge.engine.metrics import llm as metrics_llm
    assert metrics_llm.default_config_path() == tmp_path / "config" / "knowledge.yaml"


def test_metrics_default_config_path_falls_back_without_env(monkeypatch):
    monkeypatch.delenv("JIUWENSWARM_DATA_DIR", raising=False)
    from dataswarm.knowledge.engine.common import paths
    from dataswarm.knowledge.engine.metrics import llm as metrics_llm
    default = paths.get_user_workspace_dir()
    assert default != Path.home() / ".jiuwenswarm"
    assert metrics_llm.default_config_path() == default / "config" / "knowledge.yaml"


def test_knowledge_import_root_explicit_env_wins(monkeypatch, tmp_path):
    explicit = tmp_path / "custom-imports"
    monkeypatch.setenv("JIUWENSWARM_KNOWLEDGE_IMPORT_DIR", str(explicit))
    from dataswarm.knowledge.engine.knowledge import documents
    assert documents._import_root() == explicit.resolve()


def test_knowledge_import_root_follows_data_dir(monkeypatch, tmp_path):
    monkeypatch.delenv("JIUWENSWARM_KNOWLEDGE_IMPORT_DIR", raising=False)
    monkeypatch.setenv("JIUWENSWARM_DATA_DIR", str(tmp_path))
    from dataswarm.knowledge.engine.knowledge import documents
    assert documents._import_root() == (tmp_path / "knowledge-imports").resolve()


def test_knowledge_import_root_falls_back_without_env(monkeypatch):
    monkeypatch.delenv("JIUWENSWARM_KNOWLEDGE_IMPORT_DIR", raising=False)
    monkeypatch.delenv("JIUWENSWARM_DATA_DIR", raising=False)
    from dataswarm.knowledge.engine.common import paths
    from dataswarm.knowledge.engine.knowledge import documents
    assert documents._import_root() == (paths.get_user_workspace_dir() / "knowledge-imports").resolve()


def test_ensure_runtime_schema_dir_follows_data_dir(monkeypatch, tmp_path):
    monkeypatch.setenv("JIUWENSWARM_DATA_DIR", str(tmp_path))
    from dataswarm.knowledge.engine.common.schema import ensure
    assert ensure._runtime_deploy_schema_dir() == tmp_path / "deploy-schema"


def test_ensure_runtime_schema_dir_falls_back_without_env(monkeypatch):
    monkeypatch.delenv("JIUWENSWARM_DATA_DIR", raising=False)
    from dataswarm.knowledge.engine.common import paths
    from dataswarm.knowledge.engine.common.schema import ensure
    assert ensure._runtime_deploy_schema_dir() == paths.get_user_workspace_dir() / "deploy-schema"


@pytest.mark.parametrize(("layout", "relative"), [("legacy", ".personal_context"),
                                                  ("", "profile/.personal_context")])
def test_personal_context_home_follows_data_dir(monkeypatch, tmp_path, layout, relative):
    """DataSwarm runs the flat layout (``legacy``); the profile layout nests it under ``profile/``."""
    _reset_workspace_cache(monkeypatch)
    monkeypatch.setenv("JIUWENSWARM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("JIUWENSWARM_DATA_LAYOUT", layout)
    from jiuwenswarm.common import paths
    assert paths.get_personal_context_dir() == tmp_path / relative


def test_personal_context_home_falls_back_without_env(monkeypatch):
    _reset_workspace_cache(monkeypatch)
    monkeypatch.delenv("JIUWENSWARM_DATA_DIR", raising=False)
    from jiuwenswarm.common import paths
    assert Path.home() / ".jiuwenswarm" in paths.get_personal_context_dir().parents
