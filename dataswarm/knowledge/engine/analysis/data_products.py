# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Explicit common fetch outputs, completed before dependent tasks are dispatched."""
from __future__ import annotations

from copy import deepcopy
import hashlib

from . import evidence
from .contracts import DataProduct, FetchAction, TaskResult, TaskSpec


def product_key(product_id: str, version: int) -> str:
    """Return the stable identity of a declared output version."""
    return f"{product_id}:{version}"


def plan(state: dict, body: dict, tasks: list[TaskSpec]) -> None:
    """Add immutable product declarations and derive ordinary task dependencies."""
    products = state.setdefault("data_products", {})
    declared = set()
    new_producers = set()
    for raw in body.get("data_products", []):
        spec = DataProduct.model_validate(raw)
        key = product_key(spec.product_id, spec.version)
        if key in declared:
            raise ValueError("duplicate data product version: " + key)
        declared.add(key)
        previous = products.get(key)
        if previous and previous["spec"] != spec.model_dump():
            raise ValueError("data product is immutable; declare a new version: " + key)
        products.setdefault(key, {"spec": spec.model_dump(), "evidence_id": ""})
        if previous is None:
            new_producers.add(spec.producer_task_id)
    specs = {key: task["spec"] for key, task in state["tasks"].items()}
    specs.update({task.task_id: task.model_dump() for task in tasks})
    for product in products.values():
        spec = product["spec"]
        producer = specs.get(spec["producer_task_id"])
        if not producer:
            raise ValueError("data product references an unknown producer")
        # 多源开放探索：任务不再声明源，产物归属由完成时的证据 source_bindings 实测回填
        if (spec["producer_task_id"] in new_producers and spec["producer_task_id"] in state["tasks"]
                and state["tasks"][spec["producer_task_id"]]["status"] != "planned"):
            raise ValueError("cannot add an output requirement to an executed producer")
    for task in tasks:
        keys = [product_key(required.product_id, required.version) for required in task.required_inputs]
        if len(keys) != len(set(keys)):
            raise ValueError("required input versions must be unique")
        for required in task.required_inputs:
            key = product_key(required.product_id, required.version)
            product = products.get(key)
            if not product:
                raise ValueError(f"tasks[{task.task_id}].required_inputs: unknown required data product: {key}；"
                                 f"available={sorted(products)}；引用已声明产物，或在同批data_products声明生产者，不猜造ID")
            spec = product["spec"]
            if spec["producer_task_id"] not in task.depends_on:
                task.depends_on.append(spec["producer_task_id"])


def validate_plan(state: dict) -> None:
    """Check final sources after source inference and task deduplication."""
    # 多源开放探索：产物/生产者/消费者的源一致性不再在计划期静态校验——
    # 产物归属在 complete 时由证据 source_bindings 实测决定并回填 spec.source_id


def complete(state: dict, task_id: str, action: FetchAction, records: dict) -> None:
    """Atomically bind named outputs while completing their producing task."""
    expected = {key: product for key, product in state.get("data_products", {}).items()
                if product["spec"]["producer_task_id"] == task_id}
    provided = {product_key(item.product_id, item.product_version): item for item in action.output_bindings}
    if len(provided) != len(action.output_bindings) or set(provided) - expected.keys():
        raise ValueError(f"output_bindings: must be unique products owned by this producer；"
                         f"expected={sorted(expected)}，actual={list(provided)}")
    if action.completion_status != "completed":
        if provided:
            raise ValueError("partial producers cannot publish common outputs")
        return
    if set(provided) != set(expected):
        raise ValueError(f"complete_task.output_bindings: missing={sorted(set(expected) - set(provided))}；"
                         "为已有产物补{product_id,product_version,evidence_id}，不重复查询；无法产出则partial返回父Agent")
    for key, item in provided.items():
        record = records.get(item.evidence_id)
        spec = expected[key]["spec"]
        if not record or item.evidence_id not in action.evidence_refs:
            raise ValueError(f"output_bindings[{key}].evidence_id={item.evidence_id}: "
                             f"must reference this task's completion evidence；available={sorted(records)}；"
                             "同时在complete_task.evidence_refs引用")
        if not set(spec["required_columns"]) <= set(record["columns"]):
            raise ValueError(f"output_bindings[{key}]: common output is missing required columns；"
                             f"missing={sorted(set(spec['required_columns']) - set(record['columns']))}，"
                             f"actual_columns={record['columns']}；核对已有证据绑定，真实数据缺口交父Agent决定")
        if spec["require_complete"] and (any("truncat" in value or value.startswith("input_scope_")
                                             for value in record.get("limitations", []))
                                         or (record.get("data_scope") and record["data_scope"].get("complete") is not True)):
            raise ValueError("common output must not be truncated")
        expected[key]["evidence_id"] = item.evidence_id
        resolved = sorted({binding.get("source_id") for binding in record.get("source_bindings") or []
                           if binding.get("source_id")})
        if resolved:
            expected[key]["spec"]["source_id"] = resolved[0] if len(resolved) == 1 else ",".join(resolved)


def ready(state: dict, task: dict) -> bool:
    """Required inputs are ready only after their producer completes successfully."""
    available = evidence.available(state)
    for required in task["spec"].get("required_inputs", []):
        product = state.get("data_products", {}).get(product_key(required["product_id"], required["version"]))
        if (not product or product["evidence_id"] not in available
                or not evidence.usable(state["tasks"][product["spec"]["producer_task_id"]])):
            return False
    return True


def bind_inputs(body: dict) -> list[dict]:
    """Validate full upstream files outside locks and inject idempotent owned evidence."""
    from . import budget_service as budget, result_tools, task_store

    state = task_store.get(body["analysis_id"])
    task = state["tasks"][body["task_id"]]
    if not task["spec"].get("required_inputs"):
        return []
    if not ready(state, task):
        raise ValueError("common input producer has not completed with valid outputs")
    bindings, aliases = [], []
    for required in task["spec"]["required_inputs"]:
        key = product_key(required["product_id"], required["version"])
        ref = state["data_products"][key]["evidence_id"]
        source = result_tools.load_inputs(state, None, [ref])[0]["record"]
        alias = deepcopy(source)
        alias_id = task["spec"]["task_id"] + "-input-" + hashlib.sha256((key + ref).encode()).hexdigest()[:24]
        alias.update(evidence_id=alias_id, kind="reuse", input_evidence_refs=[ref],
                     computation={"method": "required_input", "input_hashes": {ref: source["artifact_hash"]}},
                     note="Bound common input " + key)
        aliases.append(TaskResult.model_validate(alias).model_dump())
        bindings.append({**required, "source_evidence_id": ref, "evidence_id": alias_id})
    with task_store.mutate(body["analysis_id"]) as current:
        owned = budget.active(current, body["task_id"], body["lease"])
        if not ready(current, owned):
            raise ValueError("common input changed during binding")
        for binding in bindings:
            key = product_key(binding["product_id"], binding["version"])
            if current["data_products"][key]["evidence_id"] != binding["source_evidence_id"]:
                raise ValueError("common input version changed during binding")
        ids = {r["evidence_id"] for r in evidence.results(owned)}
        for alias in aliases:
            if alias["evidence_id"] not in ids:
                owned.setdefault("results", []).append(alias)
                owned["result"] = alias
        owned["input_bindings"] = bindings
        if aliases and any(alias["evidence_id"] not in ids for alias in aliases):
            budget.event(current, "fetch", "common_inputs_bound", body["task_id"], bindings=bindings)
    return bindings
