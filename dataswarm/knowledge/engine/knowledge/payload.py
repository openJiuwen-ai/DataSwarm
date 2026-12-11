# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Typed machine-consumed knowledge; free text is not an executable rule."""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class MappingEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")
    code: str | int | float | bool
    label: str = Field(min_length=1)
    evidence_ref: str = Field(min_length=1)


class MappingPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    field_refs: list[str] = Field(min_length=1)
    entries: list[MappingEntry] = Field(min_length=1)


class RulePayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: Literal["advisory", "fixed_filter"]
    field: str | None = None
    operator: Literal["=", "!=", "IN", "NOT IN", ">", ">=", "<", "<="] | None = None
    value: str | int | float | bool | list[str | int] | None = None
    evidence_ref: str = Field(min_length=1)


def validate(kind: str, value: object) -> dict:
    """Validate a supplied payload without inventing missing mappings."""
    if not value:
        return {}
    if kind == "mapping":
        return MappingPayload.model_validate(value).model_dump()
    if kind == "rule":
        parsed = RulePayload.model_validate(value)
        if parsed.mode == "fixed_filter" and (not parsed.field or not parsed.operator or parsed.value is None):
            raise ValueError("fixed_filter needs an actual field, operator and value")
        return parsed.model_dump()
    raise ValueError("typed payload is supported only for mappings and rules")
