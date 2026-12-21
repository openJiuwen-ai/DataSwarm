# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Expose the installed data-insight implementation as optional evidence computations."""
from __future__ import annotations

from functools import lru_cache
import hashlib
import importlib.util
import json
from pathlib import Path

from dataswarm.knowledge.engine.common.paths import AGENT_SKILLS_PARTS, get_user_workspace_dir


def directory() -> Path:
    """Resolve the same deployed skill used by the conversation channel."""
    runtime = Path(get_user_workspace_dir()).joinpath(*AGENT_SKILLS_PARTS, "data-insight")
    if (runtime / "scripts/analyzer.py").is_file() and (runtime / "references/computation-catalog.md").is_file():
        return runtime
    # Source checkout tests/dev can use the packaged resource directly.
    # 仓库根下的 jiuwenswarm 包：parents[4] 是仓库根（dataswarm/knowledge/engine/<本文件所在包>）
    return Path(__file__).resolve().parents[4] / "dataswarm/skills/data-insight"


def capabilities() -> dict:
    """Expose planning inputs first; detailed contracts are read on demand."""
    return {"catalog": (directory() / "references/computation-catalog.md").read_text(encoding="utf-8"),
            "details": {"action": "describe_compute", "algorithm": "目录中的名称"},
            "usage": "选定方法后、写SQL或准备CSV前即可获取契约；不执行查询或计算，不占取数轮次。"}


def describe(name: str) -> dict:
    """Read exactly one operator file, never a mixed manual or linked siblings.

    Args:
        name: A computation topic from the discovery catalog.
    Returns:
        The operator file text and its audit content hash.
    Raises:
        ValueError: The name is not a supported computation topic.
        OSError: The selected reference file cannot be read.
    """
    topics = {"table_ops", "trend_profile", "outlier_scan", "dim_breakdown", "dim_rank",
              "formula_breakdown", "driver_correlation", "custom_code", "aggregate", "distribution"}
    if name not in topics:
        raise ValueError("unknown computation topic; choose a name from the computation catalog")
    documentation = (directory() / "references" / f"{name}.md").read_text(encoding="utf-8")
    return {"algorithm": name, "documentation": documentation,
            "sha256": hashlib.sha256(documentation.encode("utf-8")).hexdigest()}


@lru_cache(maxsize=8)
def _module(path: str, digest: str):
    spec = importlib.util.spec_from_file_location("dataswarm_optional_insight_" + digest[:12], path)
    if spec is None or spec.loader is None:
        raise RuntimeError("data-insight implementation could not be loaded")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def calculate(name: str, params: dict, inputs: list[dict]) -> tuple[dict, dict]:
    """Run existing table/parameter algorithms; register tables and self-check metadata."""
    import pandas as pd

    script = directory() / "scripts/analyzer.py"
    implementation = {script.name: hashlib.sha256(script.read_bytes()).hexdigest()}
    if name == "table_ops":
        path = script.with_name("table_ops.py")
        implementation[path.name] = hashlib.sha256(path.read_bytes()).hexdigest()
    digest = hashlib.sha256(json.dumps(implementation, sort_keys=True).encode()).hexdigest()
    module = _module(str(script), digest)
    arguments = dict(params)
    selected = arguments.pop("input_evidence_ref", None)
    if name in module.PARAM_OPS:
        if name == "formula_breakdown" and "factors" in arguments:
            if "baseline" in arguments or "current" in arguments:
                raise ValueError("formula uses evidence-bound factors or baseline/current values, not both")
            missing_parameters = {"period_field", "baseline_period", "current_period", "expression"} - arguments.keys()
            if missing_parameters:
                raise ValueError(f"formula evidence binding requires parameters: {sorted(missing_parameters)}")
            item = next((item for item in inputs if item["record"]["evidence_id"] == selected), None)
            if item is None:
                raise ValueError("formula factors require input_evidence_ref from declared evidence_refs")
            period = arguments.pop("period_field")
            factors = arguments.pop("factors")
            if not isinstance(factors, dict) or not factors or any(
                    not isinstance(key, str) or not key or not isinstance(value, str) for key, value in factors.items()):
                raise ValueError("formula factors must map factor names to actual numeric columns")
            missing = {period, *factors.values()} - set(item["record"]["columns"])
            if missing:
                raise ValueError(f"formula columns missing: {sorted(missing)}; available={item['record']['columns']}")
            for side in ("baseline", "current"):
                value = arguments.pop(side + "_period")
                rows = [row for row in item["rows"] if str(row[period]) == str(value)]
                if len(rows) != 1:
                    raise ValueError(f"formula {side}_period={value!r} requires one row, found {len(rows)}; "
                                     "filter or aggregate the input explicitly")
                arguments[side] = {key: float(rows[0][column]) for key, column in factors.items()}
        answer = module.PARAM_OPS[name](arguments)
    elif name in module.TABLE_OPS:
        if selected is None and len(inputs) != 1:
            raise ValueError("algorithm with multiple inputs requires params.input_evidence_ref")
        item = next((item for item in inputs if item["record"]["evidence_id"] == selected), None) if selected else inputs[0]
        if item is None:
            raise ValueError("algorithm input_evidence_ref must belong to evidence_refs")
        if name == "table_ops":
            subset = any("truncated" in limitation for source in inputs
                         for limitation in source["record"].get("limitations", []))
            if subset and arguments.get("input_scope") != "subset":
                raise ValueError("input is truncated; full-data computation requires complete evidence; "
                                 "set input_scope=subset only to calculate this explicit subset")
        # load_inputs already verified the full CSV hash/shape and preserved string
        # identifiers. Use that exact snapshot instead of reading/inferencing again.
        frame = pd.DataFrame(item["rows"], columns=item["record"].get("columns"))
        if name == "table_ops":
            frames = {source["record"]["evidence_id"]: pd.DataFrame(
                source["rows"], columns=source["record"].get("columns")) for source in inputs}
            answer = module.TABLE_OPS[name](frame, arguments, inputs=frames)
        else:
            answer = module.TABLE_OPS[name](frame, arguments)
    else:
        raise ValueError("unknown installed algorithm; inspect capabilities or use custom code")
    if answer.get("status") not in {"ok", "degenerate"}:
        raise ValueError("algorithm could not calculate: " + json.dumps(answer, ensure_ascii=False, default=str))
    # A standard JSON round-trip rejects non-finite values and normalizes library scalars.
    answer = json.loads(json.dumps(answer, ensure_ascii=False, default=lambda x: x.item(), allow_nan=False))
    metadata = {"method": "data-insight", "algorithm": name, "params": params,
                "implementation_hash": digest, "implementation_files": implementation, "analysis_result": answer}
    if name == "table_ops":
        metadata["input_scope"] = arguments.get("input_scope", "provided_complete_input")
        return answer["tables"], metadata
    tables = {}
    summary = {key: value for key, value in answer.items() if not isinstance(value, (list, dict))}
    if summary:
        tables["summary"] = {"columns": ["metric", "value"], "rows": [
            [key, value] for key, value in summary.items()]}

    def collect(value, prefix=""):
        if isinstance(value, dict):
            for key, child in value.items():
                if key != "self_check":
                    collect(child, prefix + "." + key if prefix else key)
        elif isinstance(value, list) and value and all(isinstance(row, dict) for row in value):
            columns = list(dict.fromkeys(key for row in value for key in row))
            tables[prefix] = {"columns": columns, "rows": [[
                json.dumps(row.get(key), ensure_ascii=False) if isinstance(row.get(key), (list, dict)) else row.get(key)
                for key in columns] for row in value]}

    collect(answer)
    if not tables:
        tables["summary"] = {"columns": ["status"], "rows": [[answer["status"]]]}
    return tables, metadata
