# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Report analysis-tool argument errors without echoing the submitted plan."""
from __future__ import annotations

from typing import Any

from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.common.exception.errors import ValidationError as ToolValidationError
from openjiuwen.core.foundation.tool import LocalFunction
from pydantic import ValidationError

from dataswarm.knowledge.engine.common.validation_feedback import validation_errors


class AnalysisTaskFunction(LocalFunction):
    """Keep SDK validation and expose its field diagnostics to the model."""

    async def invoke(self, inputs: Any, **kwargs: Any) -> Any:
        """Return the original result or all argument errors, without request values."""
        try:
            return await super().invoke(inputs, **kwargs)
        except ToolValidationError as exc:
            if exc.status not in {StatusCode.SCHEMA_FORMAT_INVALID, StatusCode.SCHEMA_VALIDATE_INVALID}:
                raise
            cause = exc.__cause__
            # Unrecognized framework errors must retain their original diagnostics.
            if not isinstance(cause, ValidationError):
                raise
            issues = validation_errors(cause)
            payload_fields = self.card.input_params["properties"]["payload"]["properties"]
            action = inputs.get("action") if isinstance(inputs, dict) else None
            for issue in issues:
                path = issue["path"]
                if path == "entry_decision" and action != "start":
                    issue["message"] = "entry_decision仅用于start，本次调用请移除"
                elif issue.get("code") == "extra_forbidden" and path in payload_fields:
                    issue["message"] = f"应放在payload.{path}内"
            return {"ok": False, "reason": "validation", "errors": [
                {"path": issue["path"], "message": issue["message"]} for issue in issues]}
