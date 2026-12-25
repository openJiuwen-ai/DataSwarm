# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""跨业务子包共用的小工具。

目前只有 :func:`ref_is_sqlite`（库表浏览判断连接串是不是 SQLite）。各子包的接口都在 ``/v1`` 的
业务域里读请求和写响应，不再共用读写 HTTP 的帮助函数。
"""

from __future__ import annotations


def ref_is_sqlite(db_ref: str) -> bool:
    """判定 db_ref 是否指向 SQLite。

    sqlite://... 或无 :// 且后缀 .db 视为 SQLite；其他视为 Doris/MySQL。
    """
    return db_ref.startswith("sqlite://") or (
        "://" not in db_ref and db_ref.lower().endswith(".db")
    )
