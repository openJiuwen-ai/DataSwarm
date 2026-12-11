# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Optional conveniences for result calculations; callers may use any other method."""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable
from statistics import mean, median, quantiles
from typing import Any


def aggregate(rows: list[dict], by: list[str], measures: dict[str, tuple[str, str]]) -> dict:
    """Group rows with output_name: (input_column, sum/count/mean/median/min/max)."""
    groups = defaultdict(list)
    for row in rows:
        groups[tuple(row[key] for key in by)].append(row)
    reducers: dict[str, Callable[[list[Any]], Any]] = {
        "sum": sum, "count": len, "mean": mean, "median": median, "min": min, "max": max}
    if any(method not in reducers for _, method in measures.values()):
        raise ValueError("unknown aggregate helper method; use custom code for other methods")
    output = []
    for key, members in groups.items():
        values = list(key)
        for column, method in measures.values():
            present = [row[column] for row in members if row[column] not in (None, "")]
            values.append(reducers[method](present if method == "count" else [float(v) for v in present])
                          if present else (0 if method in {"count", "sum"} else None))
        output.append(values)
    return {"columns": by + list(measures), "rows": output}


def distribution(values: list[float], top_n: int = 3) -> dict:
    """Return mean, median, quartiles and concentration for nonnegative amounts."""
    amounts = sorted(float(v) for v in values)
    if not amounts or any(v < 0 for v in amounts) or top_n < 1:
        raise ValueError("distribution requires nonnegative amounts and a positive top_n")
    total = sum(amounts)
    quarters = quantiles(amounts, n=4, method="inclusive") if len(amounts) > 1 else amounts * 3
    return {"count": len(amounts), "sum": total, "mean": mean(amounts), "median": median(amounts),
            "q1": quarters[0], "q3": quarters[2],
            "top_share": sum(amounts[-top_n:]) / total if total else None,
            "hhi": sum((v / total) ** 2 for v in amounts) if total else None}
