# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""JSON 文件原子写：先写同目录的 ``<文件名>.tmp``，再 ``replace`` 覆盖目标。

读方要么读到旧文件、要么读到新文件，不会读到写了一半的内容（巡检 manifest、巡检结果、
向量缓存都靠这一点）。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any


def write_json_atomic(path: str | Path, payload: Any, *, indent: int | None = 2) -> None:
    """把 ``payload`` 以 UTF-8 JSON（``ensure_ascii=False``）原子写到 ``path``。

    Args:
        path: 目标文件；父目录不存在时创建。
        payload: 可 JSON 序列化的对象。
        indent: 缩进；``None`` 写紧凑格式（体积敏感的缓存用）。

    Raises:
        OSError: 写盘或替换失败，由调用方决定是否降级。
    """
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = target.with_suffix(target.suffix + ".tmp")
    temp.write_text(json.dumps(payload, ensure_ascii=False, indent=indent), encoding="utf-8")
    temp.replace(target)
