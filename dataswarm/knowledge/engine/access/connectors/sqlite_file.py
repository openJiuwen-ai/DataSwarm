# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""以只读方式探查本地的 SQLite 文件。

数据源登记时的连通性测试用它。打开文件的动作放在接入模块里，
数据源登记模块不直接打开数据库。
"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path


def count_user_tables(path: Path) -> int:
    """Open ``path`` read-only and count the tables it holds, leaving out SQLite's internal ones.

    Read-only mode also guarantees that a missing file is never created.

    Args:
        path: The SQLite database file.

    Returns:
        The number of user tables in the file.

    Raises:
        sqlite3.Error: The file is not a readable SQLite database.
    """
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as connection:
        (count,) = connection.execute(
            "SELECT count(*) FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        ).fetchone()
        return int(count or 0)
