# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Resolve source types for analysis checks and execution."""

from __future__ import annotations

from ..datasource.access import resolve_source


def source_type_of(source_id: str, db_ref: str) -> str:
    """Resolve the same authorized execution environment used for every business read."""
    context = resolve_source(source_id, db_ref).public_context()
    if not context["sql_dialect"]:
        from ..access.connectors.errors import CapabilityUnsupportedError

        raise CapabilityUnsupportedError("source provides structure only")
    return context["sql_dialect"]
