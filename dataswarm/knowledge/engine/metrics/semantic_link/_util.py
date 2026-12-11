# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""metrics/semantic_link/_util.py —— 共用小工具（最底层，块间无循环）。"""


def _warn(warnings: list[str], code: str) -> None:
    """去重后追加一条警告。"""
    if code and code not in warnings:
        warnings.append(code)
