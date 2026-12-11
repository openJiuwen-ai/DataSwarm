# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""目录文件源注册校验（F-083 P1）：空目录在 create 即拒，不再拖到语义采集。

实测教训：`any(gen of glob)` 的 generator-of-generator 陷阱让校验恒真、
静默失效——本组测试直接锁行为（空目录抛 / 有文件过 / csv 同款）。
"""
from __future__ import annotations

import pytest

from dataswarm.knowledge.engine.datasource.registry import get_source_type


def test_excel_empty_dir_rejected(tmp_path):
    adapter = get_source_type("excel")
    with pytest.raises(ValueError, match="no Excel workbooks"):
        adapter.validate({"path": str(tmp_path)})


def test_excel_dir_with_workbook_passes(tmp_path):
    (tmp_path / "orders.xlsx").write_bytes(b"placeholder")
    get_source_type("excel").validate({"path": str(tmp_path)})


def test_excel_nonexistent_path_still_allowed():
    # must_exist=False 语义保留：先注册后落盘的单文件场景不受目录校验收紧
    get_source_type("excel").validate({"path": "D:/no/such/file.xlsx"})


def test_csv_empty_dir_rejected(tmp_path):
    adapter = get_source_type("csv")
    with pytest.raises(ValueError, match="no CSV"):
        adapter.validate({"path": str(tmp_path)})


def test_csv_dir_with_files_passes(tmp_path):
    (tmp_path / "orders.csv").write_text("a,b\n1,2\n", encoding="utf-8")
    get_source_type("csv").validate({"path": str(tmp_path)})
