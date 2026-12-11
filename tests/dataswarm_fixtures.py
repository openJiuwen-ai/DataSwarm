# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
import os
from pathlib import Path
from typing import Generator
import pytest


@pytest.fixture(scope="session", autouse=True)
def engine_default_data_dir_isolated(tmp_path_factory: pytest.TempPathFactory) -> Generator[None, None, None]:
    """数据知识引擎在测试进程里默认使用临时数据目录。

    引擎没有设置 ``JIUWENSWARM_DATA_DIR`` 时默认落到 ``~/.dataswarm``，那是开发者的真实数据目录。
    没有隔离数据目录的测试一旦走到引擎代码，就会读写真实数据，所以这里把默认目录换成临时目录。
    显式设置了 ``JIUWENSWARM_DATA_DIR`` 的测试不受影响。
    """
    from dataswarm.knowledge.engine.common import paths

    original = paths.default_data_dir
    isolated = tmp_path_factory.mktemp("engine-default-data")
    paths.default_data_dir = lambda: isolated
    yield
    paths.default_data_dir = original


@pytest.fixture(scope="session", autouse=True)
def engine_schema_scripts_from_repo() -> Generator[None, None, None]:
    """测试统一使用仓库里的建表脚本 ``deploy/schema``。

    引擎建表时默认优先用数据目录里的运行时副本。开发机上的副本可能过期（缺后来新增的表），
    测试会报「no such table」。仓库里的 ``deploy/schema`` 是表结构的唯一来源，
    所以整个测试会话都指向它；显式设置过 ``JIUWENSWARM_DEPLOY_SCHEMA_DIR`` 的运行保持原样。
    """
    if os.environ.get("JIUWENSWARM_DEPLOY_SCHEMA_DIR"):
        yield
        return
    schema_dir = Path(__file__).resolve().parents[1] / "deploy" / "schema"
    assert (schema_dir / "ddl").is_dir(), f"仓库里找不到建表脚本目录：{schema_dir}"
    os.environ["JIUWENSWARM_DEPLOY_SCHEMA_DIR"] = str(schema_dir)
    yield
    os.environ.pop("JIUWENSWARM_DEPLOY_SCHEMA_DIR", None)
