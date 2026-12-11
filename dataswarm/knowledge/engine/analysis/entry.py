# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Thin analysis-tool admission contract, independent of business execution."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .contracts import AnalysisRequest


class EntryDecision(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    answer_goal: Literal["interpretation", "diagnosis", "overview", "exploration"]
    evidence_text: str = Field(min_length=1, max_length=500)
    remaining_work: str = Field(min_length=1, max_length=1000)
    input_basis: Literal["needs_data", "existing_analysis_evidence", "external_file"]


class EntryRejected(ValueError):
    """An actionable rejection before any analysis state is created."""

    def __init__(self, reason: str, detail: str):
        super().__init__(detail)
        self.reason = reason


def validate_analysis_entry(
    decision: object, question_raw: object, *, source_text: str = ""
) -> EntryDecision | None:
    """Validate actual inputs; routing labels are guidance, not admission policy."""
    try:
        AnalysisRequest.model_validate({"question_raw": question_raw})
        entry = EntryDecision.model_validate(decision) if decision is not None else None
    except ValidationError as exc:
        raise EntryRejected("ENTRY_DECISION_INVALID", str(exc)) from exc
    if entry is None:
        return None
    if entry.input_basis == "external_file":
        raise EntryRejected(
            "ENTRY_CAPABILITY_UNSUPPORTED",
            "完整外部文件分析尚未接入分析证据链；明确计算或已有结论排版使用专业能力，不自行查库",
        )
    # The optional rationale is explanatory text, not an authorization token.
    # Paraphrasing the user's request must not block otherwise valid execution.
    return entry
