# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""规则/映射候选的作用范围建议（确定性词法匹配，零 LLM）。

文档蒸馏出的规则常为通用约束（未绑定具体指标/术语），发布门禁要求适用范围
或显式全空间声明。这里用候选标题+内容对工作空间的指标名/术语名做确定性匹配，
产出可一键采纳的建议——不引入 LLM 成本，也不会产生不存在的 key（建议均来自
真实目录）。
"""
from __future__ import annotations

import unicodedata
from difflib import SequenceMatcher
from typing import Any

_MAX_SUGGESTIONS = 3
_SUBSTRING_SCORE = 0.9
_FUZZY_FLOOR = 0.72


def _normal(text: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", str(text)).casefold().split())


def _score(text_norm: str, title_norm: str, name_norm: str) -> float:
    if len(name_norm) < 2:
        return 0.0
    if name_norm in text_norm:
        return _SUBSTRING_SCORE
    if title_norm:
        ratio = SequenceMatcher(None, title_norm, name_norm).ratio()
        return round(ratio, 3) if ratio >= _FUZZY_FLOOR else 0.0
    return 0.0


def suggest_scope(title: str, content: str, *, metric_names: list[tuple[str, str]],
                  term_names: list[tuple[str, list[str]]]) -> list[dict[str, Any]]:
    """为候选推荐可绑定的指标/术语。

    Args:
        title: 候选标题。
        content: 候选内容。
        metric_names: [(metric_key, name)]。
        term_names: [(term_id, [name, *synonyms])]。

    Returns:
        [{kind: metric|term, key, name, score}]，按分数降序、至多 3 条。
    """
    text_norm, title_norm = _normal(f"{title} {content}"), _normal(title)
    out: list[dict[str, Any]] = []
    for key, name in metric_names:
        score = _score(text_norm, title_norm, _normal(name))
        if score:
            out.append({"kind": "metric", "key": key, "name": name, "score": score})
    for term_id, names in term_names:
        best = max((_score(text_norm, title_norm, _normal(name)) for name in names if name), default=0.0)
        if term_id and best:
            out.append({"kind": "term", "key": term_id, "name": names[0], "score": best})
    out.sort(key=lambda item: -float(item["score"]))
    seen: set[tuple[str, str]] = set()
    unique: list[dict[str, Any]] = []
    for item in out:
        sig = (str(item["kind"]), str(item["key"]))
        if sig not in seen:
            seen.add(sig)
            unique.append(item)
    return unique[:_MAX_SUGGESTIONS]


def load_catalog(workspace_id: str) -> dict[str, Any]:
    """读取一次指标/术语目录供整批蒸馏共享；目录不可用返回空集（不影响抽取）。"""
    metric_names: list[tuple[str, str]] = []
    term_names: list[tuple[str, list[str]]] = []
    try:
        from ..metrics import store as metrics_store
        metric_names = [(item.metric_key, item.name) for item in metrics_store.list_defs(workspace_id)]
    except Exception:  # noqa: BLE001 — 建议是增强项，目录失败不阻塞蒸馏
        pass
    try:
        from ..glossary import db as glossary_db
        for term in glossary_db.list_terms(status="active"):
            names = [str(term.get("name") or "")] + [str(alias) for alias in (term.get("synonyms_list") or [])]
            term_names.append((str(term.get("term_id") or ""), [name for name in names if name]))
    except Exception:  # noqa: BLE001
        pass
    return {"metric_names": metric_names, "term_names": term_names}
