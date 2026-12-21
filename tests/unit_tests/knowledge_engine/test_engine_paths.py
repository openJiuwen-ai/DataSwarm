# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""引擎自己定位数据目录，不再调用基座的函数。

规则和基座一致，所以引擎和基座继续共用同一个数据根目录：
环境变量 ``JIUWENSWARM_DATA_DIR`` 优先，没有设置时用 ``~/.dataswarm``。
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from dataswarm.knowledge.engine.common import paths


def test_data_dir_follows_env(monkeypatch, tmp_path):
    monkeypatch.setenv("JIUWENSWARM_DATA_DIR", str(tmp_path))
    assert paths.get_user_workspace_dir() == Path(str(tmp_path))


def test_data_dir_ignores_blank_env(monkeypatch):
    monkeypatch.setenv("JIUWENSWARM_DATA_DIR", "   ")
    # 没有有效值时走默认目录（单元测试里默认目录被换成临时目录，见 tests/conftest.py）
    assert paths.get_user_workspace_dir() == paths.default_data_dir()


def test_real_default_is_dataswarm_home():
    """在测试进程之外核对真实的默认值，避免测试写到开发者的真实数据目录。"""
    code = (
        "import os, pathlib\n"
        "os.environ.pop('JIUWENSWARM_DATA_DIR', None)\n"
        "from dataswarm.knowledge.engine.common import paths\n"
        "print(paths.get_user_workspace_dir())\n"
    )
    env = {key: value for key, value in os.environ.items() if key != "JIUWENSWARM_DATA_DIR"}
    repo = Path(__file__).resolve().parents[3]
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(repo),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == str(Path.home() / ".dataswarm")


def test_unit_tests_never_fall_back_to_the_real_data_dir(monkeypatch):
    """单元测试进程里，默认数据目录必须是临时目录。"""
    monkeypatch.delenv("JIUWENSWARM_DATA_DIR", raising=False)
    default = paths.default_data_dir()
    assert default != Path.home() / ".dataswarm"
    assert default != Path.home() / ".jiuwenswarm"


def test_product_skills_dir_prefers_the_runtime_copy(monkeypatch, tmp_path):
    """运行目录里同步过技能时，用运行目录里的副本。"""
    (tmp_path / "profile" / "agent" / "workspace" / "skills").mkdir(parents=True)
    monkeypatch.setenv("JIUWENSWARM_DATA_DIR", str(tmp_path))
    assert paths.product_skills_dir() == tmp_path / "profile" / "agent" / "workspace" / "skills"


def test_product_skills_dir_falls_back_to_the_repository(monkeypatch, tmp_path):
    """运行目录里还没有技能时（例如源码检出后第一次运行），用仓库里的技能。"""
    monkeypatch.setenv("JIUWENSWARM_DATA_DIR", str(tmp_path))
    assert (
        paths.product_skills_dir()
        == Path(__file__).resolve().parents[3] / "dataswarm/skills"
    )
    assert paths.product_skills_dir().is_dir()
