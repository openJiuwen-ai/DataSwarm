"""Checks on editable proposals, before tasks acquire execution history."""
from __future__ import annotations

from .contracts import TaskSpec


class PlanValidationError(ValueError):
    def __init__(self, errors: list[dict]):
        self.errors = errors
        super().__init__("; ".join(f"{e['path']}: {e['message']}" for e in errors))


def metric_parameters(task: TaskSpec, context: dict) -> None:
    if not task.selected_metrics:
        return
    from ..metrics.model import QuerySpec
    from .compile_provider import _spec_of

    QuerySpec.from_dict(_spec_of(task.component()))
    metrics = {m.get("metric_key"): m for key in ("metrics_candidates", "metrics_selected")
               for m in context.get("packs", {}).get(key, [])}
    for key in task.selected_metrics:
        definition = (metrics.get(key) or {}).get("definition") or {}
        if definition:
            dims = set(definition.get("allowed_dimensions", []))
            if set(task.dimensions) - dims:
                raise ValueError(f"{key}维度越界：{sorted(set(task.dimensions) - dims)}；允许{sorted(dims)}")
            for flt in task.filters:
                if flt.get("field") not in dims:
                    raise ValueError(f"{key}过滤字段未授权：{flt.get('field')}")
            if task.time:
                if task.time.get("dimension") != definition.get("time_dimension"):
                    raise ValueError(f"{key}的time.dimension应为{definition.get('time_dimension')}")
                grain = task.time.get("grain")
                if grain and grain not in definition.get("time_grains", []):
                    raise ValueError(f"{key}不支持时间粒度{grain}")
    valid_order = set(task.selected_metrics + task.dimensions)
    if task.time and task.time.get("grain"):
        valid_order.add("time_bucket")
    for order in task.order_by:
        if order.get("field") not in valid_order or order.get("direction") not in {"asc", "desc"}:
            raise ValueError(f"排序字段/方向无效：{order}；每一项须写成 {{\"field\": 字段, \"direction\": \"asc\"或\"desc\"}}，"
                             f"field 允许{sorted(valid_order)}")
