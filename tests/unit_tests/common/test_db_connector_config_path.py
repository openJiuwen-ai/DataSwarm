# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""datasource.yaml 路径解析必须跟随 JIUWENSWARM_DATA_DIR。

多实例 / 桌面隔离 / dataswarm_boot 注入都靠该 env 隔离数据目录；
`_datasource_config_path` 硬编码 ``~/.jiuwenswarm`` 会让 workspace 配置
串到基座目录（冻结 exe 探针实测，2026-11-02）。

引擎自己定位数据目录：没有设置环境变量时用 ``~/.dataswarm``
（单元测试进程里换成临时目录，见 tests/conftest.py）。
"""
from __future__ import annotations

from dataswarm.knowledge.engine.access import db_connector


def test_config_path_follows_data_dir_env(monkeypatch, tmp_path):
    monkeypatch.setenv("JIUWENSWARM_DATA_DIR", str(tmp_path))
    path = db_connector._datasource_config_path()
    assert path == tmp_path / "config" / "datasource.yaml"


def test_config_path_env_prefers_existing_yaml(monkeypatch, tmp_path):
    data_dir = tmp_path / "iso"
    (data_dir / "config").mkdir(parents=True)
    (data_dir / "config" / "datasource.yaml").write_text(
        "mysql:\n  database: x\n", encoding="utf-8"
    )
    monkeypatch.setenv("JIUWENSWARM_DATA_DIR", str(data_dir))
    assert db_connector._datasource_config_path() == (
        data_dir / "config" / "datasource.yaml"
    )


def test_config_path_without_env_falls_back_to_engine_default_dir(monkeypatch):
    monkeypatch.delenv("JIUWENSWARM_DATA_DIR", raising=False)
    path = db_connector._datasource_config_path()
    from dataswarm.knowledge.engine.common import paths
    assert path == paths.get_user_workspace_dir() / "config" / "datasource.yaml"


def test_server_context_config_path_follows_data_dir_env(monkeypatch, tmp_path):
    from dataswarm.knowledge.engine.datasource.context import _ref_description

    config = tmp_path / "config" / "datasource.yaml"
    config.parent.mkdir(parents=True)
    config.write_text("mysql:\n  metadata_database: governance\n", encoding="utf-8")
    monkeypatch.setenv("JIUWENSWARM_DATA_DIR", str(tmp_path))
    assert _ref_description("mysql://meta")["database"] == "governance"
