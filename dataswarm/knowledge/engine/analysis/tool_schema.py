# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Stable tool schema, shared without importing database or execution modules."""
from .contracts import (IntentSpec, TaskBrief, AssumptionDecision, AnalysisPerspective,
                        FetchAction, DataProduct, CurrentAnswer, CoreReview, ResultReadBatch)
from .entry import EntryDecision


def payload_schema() -> dict:
    payload_schema = {"type": "object", "properties": {
        "analysis_id": {"type": "string"}, "attempt_id": {"type": "string"},
        "source_ids": {"type": "array", "items": {"type": "string"}},
        "read_requests": {**ResultReadBatch.model_json_schema()["properties"]["read_requests"],
                          "$defs": ResultReadBatch.model_json_schema()["$defs"]},
        "task_id": {"type": "string"}, "lease": {"type": "string"}, "summary": {"type": "string"},
        "include_optional": {"type": "boolean", "description": "dispatch显式选择继续可选探索；默认先交付必要证据"},
        "current_answer": CurrentAnswer.model_json_schema(),
        "core_review": CoreReview.model_json_schema(),
        "compile": {"type": "boolean", "description": "仅用于已选发布指标的编译重试；与proposal二选一"},
        "report_spec": {"type": "object", "description": "dw-report spec: title,sections(含title,conclusion,evidence_refs,chart{x,y,type})。finish时可直接渲染校验，返回HTML路径。"},
        "report_spec_path": {"type": "string", "description": "长报告先write_file保存为本分析artifact目录内JSON，再finish传绝对路径；与report_spec二选一"},
        "intent": IntentSpec.model_json_schema(),
        "question_raw": {"type": "string", "description": "start登记用户原问题，公共语义返回后才提交完整intent"},
        "entry_decision": EntryDecision.model_json_schema(),
        "tasks": {"type": "array", "items": TaskBrief.model_json_schema()},
        "data_products": {"type": "array", "items": DataProduct.model_json_schema()},
        "assumptions": {"type": "array", "items": AssumptionDecision.model_json_schema()},
        "perspectives": {"type": "array", "items": AnalysisPerspective.model_json_schema()},
        "proposal": FetchAction.model_json_schema()}}
    # Inline model-local references so nested schemas remain valid in a tool parameter.
    def inline_schema(value, definitions=None):
        if isinstance(value, list):
            return [inline_schema(v, definitions) for v in value]
        if not isinstance(value, dict):
            return value
        definitions = value.get("$defs", definitions or {})
        if "$ref" in value:
            return inline_schema(definitions[value["$ref"].split("/")[-1]], definitions)
        return {k: inline_schema(v, definitions) for k, v in value.items() if k != "$defs"}

    payload_schema = inline_schema(payload_schema)
    return payload_schema
