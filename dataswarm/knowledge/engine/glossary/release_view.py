# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""术语消费检索的 Release 视图：数据来自 Release 固定内容。

与活表检索（``recall.resolve``）的口径差异（有意为之，见 F_33）：术语与物理关
联取 Release 固定内容；数据源**启用状态**仍读活表（物理现实——停用的源连接不
上，其术语投影同样清空）；知识资产退役不回溯（版本固定的语义就是发布时的状
态）；向量通道只读取该 Release 自己的索引（与 Working Copy 索引物理分离），
索引缺失、损坏或维度漂移时降级为词法通道，绝不跨版本或跨工作空间回退。
"""

from __future__ import annotations

from typing import Any

from ..common.meta_db import _connect, _fetch_dicts
from ..release import reader
from ..semantic.associations import _project_scope
from .db import _decorate, _project_term


def _decorated_terms(workspace_id: str, release_id: str) -> list[dict]:
    assets = reader.load(workspace_id, release_id)["assets"]
    conn = _connect()
    try:
        enabled = {row["source_id"]: row["binding_generation"] for row in _fetch_dicts(
            conn, "SELECT source_id,binding_generation FROM dw_datasources WHERE workspace_id=? AND enabled=1",
            (workspace_id,))}
    finally:
        conn.close()
    by_term = {}
    for item in assets["physical_associations"]:
        if (item["asset_kind"] == "term" and item["status"] == "active" and item["target_id"]
                and item["source_id"] in enabled and item.get("binding_generation") == enabled[item["source_id"]]):
            by_term.setdefault(item["asset_id"], []).append(item)
    rows = []
    for row in assets["glossary_terms"]:
        term = _decorate(dict(row))
        scope = _project_scope(term["scope"], by_term.get(term["term_id"], []))
        rows.append(_project_term(term, scope))
    return rows


def terms(
    workspace_id: str, release_id: str, *, status: str | None = None,
    include_deprecated: bool = False, keyword: str | None = None,
) -> list[dict[str, Any]]:
    """Release 固定版本内的术语列表（带发布时物理关联投影），供分析链召回/BM25F 使用。"""
    rows = _decorated_terms(workspace_id, release_id)
    text = str(keyword or "").lower()
    out: list[dict[str, Any]] = []
    for term in rows:
        current = str(term.get("status") or "")
        if status:
            wanted = "active" if status == "inactive" else status
            if current != wanted:
                continue
        elif not include_deprecated and current == "deprecated":
            continue
        if text and text not in " ".join(str(term.get(key) or "") for key in (
                "name", "synonyms", "definition")).lower():
            continue
        out.append(term)
    out.sort(key=lambda term: str(term.get("updated_at") or ""), reverse=True)
    return out


def term(workspace_id: str, release_id: str, term_id: str) -> dict[str, Any] | None:
    """Release 固定版本内按编号取单个术语（带物理关联投影）。"""
    for item in terms(workspace_id, release_id, include_deprecated=True):
        if str(item.get("term_id") or "") == term_id:
            return item
    return None


def resolve(workspace_id: str, release_id: str, query: str, limit: int = 10,
            *, scope: dict | None = None) -> dict[str, Any]:
    """Release 版术语检索：别名精确 + 版本内向量 + 文本模糊三路，向量不可用时降级。

    Args:
        scope: 与 ``recall.resolve`` 同语义的域过滤（source_ids/table_ids/confidence）。

    Raises:
        ValueError: ``query`` 为空或全空白（与 ``recall.resolve`` 同契约）。
        objects.ObjectStoreError: Release 内容对象不可用。
    """
    from ..release import context
    from . import recall
    with context.pinned(release_id, workspace_id=workspace_id):
        return recall.resolve(query, limit, scope=scope)
