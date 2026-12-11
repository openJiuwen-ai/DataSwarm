# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Durable worker messages; model projections never replace source evidence."""
from __future__ import annotations

from copy import deepcopy
import hashlib
import json
import uuid

from . import budget_service as budget, task_store
from .contracts import FetchAction
from .handoff import model_feedback


def _json(value) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)


def _hash(value) -> str:
    return hashlib.sha256(_json(value).encode()).hexdigest()


def model_materials(materials: dict) -> dict:
    """Remove structural duplicates from a new model projection, before publication."""
    value = deepcopy(model_feedback(materials))
    basis = value.get("business_basis", {})
    basis.pop("user", None)  # Original question and conditions live in request.
    basis["user_ref"] = "request"
    coordinator = basis.get("coordinator", {})
    coordinator["task_ref"] = "task"
    coordinator.pop("proposed_goals", None)  # request.goals retains the full intent.
    for key in ("constraints", "expected_output", "acceptance", "required_outputs", "exploration_authority",
                "scope", "requirement_basis"):
        coordinator.pop(key, None)  # These retain their coordinator origin in task.
    for key in ("defaults", "assumptions"):
        basis.pop(key, None)
    value.get("task", {}).pop("required_outputs", None)
    value.get("completion_contract", {}).pop("required", None)
    records = value.setdefault("query_results", [])
    seen = {r["evidence_id"] for r in records}
    for key in ("result", "results"):
        extra = value.pop(key, [])
        for record in extra if isinstance(extra, list) else [extra]:
            if record.get("evidence_id") and record["evidence_id"] not in seen:
                records.append(record)
                seen.add(record["evidence_id"])
    for dependency in value.get("dependencies", {}).values():
        extra = dependency.pop("results", [])
        dependency["evidence_refs"] = [r["evidence_id"] for r in extra]
        for record in extra:
            if record["evidence_id"] not in seen:
                records.append(record)
                seen.add(record["evidence_id"])
    return value


class WorkerDialogue:
    """Persist one ordered message list with fenced action and projection checkpoints."""

    def __init__(self, body: dict):
        self.body = body
        state = task_store.get(body["analysis_id"])
        task = budget.active(state, body["task_id"], body["lease"])
        self.owner = (task.get("worker_execution") or {}).get("id")

    def _task(self, state: dict) -> dict:
        task = state["tasks"][self.body["task_id"]]
        if task.get("lease") != self.body["lease"] or (
                task.get("worker_execution") or {}).get("id") != self.owner:
            raise budget.BudgetExceeded("worker_execution_expired")
        return task

    def _read(self) -> dict:
        return self._task(task_store.get(self.body["analysis_id"])).get("worker_dialogue", {})

    @property
    def messages(self) -> list[dict]:
        return deepcopy(self._read().get("messages", []))

    def sync(self, instructions: str, materials: dict) -> None:
        """Append changed materials; clocks and counters alone never create a message."""
        value = model_materials(materials)
        resources = value.get("analysis_resources", {})
        control = {key: resources.get(key) for key in (
            "phase", "closing_reason", "close_optional_exploration", "analysis_effort", "behavior_policy_version")}
        indexed = {"query_results": "evidence_id", "result_catalog": "evidence_id", "computation_docs": "algorithm",
                   "physical_evidence": "evidence_id", "assumptions": "decision_id"}
        with task_store.mutate(self.body["analysis_id"]) as state:
            task = self._task(state)
            saved = task.setdefault("worker_dialogue", {"messages": [], "hashes": {}})
            messages, hashes = saved["messages"], saved["hashes"]
            if messages and messages[0] != {"role": "system", "content": instructions}:
                raise ValueError("worker dialogue contract changed; resume requires compatible rules")
            changes = {}
            for key, item in value.items():
                if key in {"analysis_resources", "remaining_seconds_for_fetch"}:
                    continue
                if key == "sql_examples" and messages:
                    continue  # prepare examples are immutable initial context.
                if key == "findings":
                    finding_hashes = [_hash(row) for row in item]
                    unseen = [row for row in item if _hash(row) not in hashes.get(key, [])]
                    if unseen:
                        changes[key] = unseen
                    hashes[key] = finding_hashes
                    continue
                if key in indexed:
                    def identity(row):
                        return str(row.get(indexed[key]) or _hash(row))
                    current = {identity(row): _hash(row) for row in item}
                    previous = hashes.get(key, {})
                    changed = [row for row in item if previous.get(identity(row)) != _hash(row)]
                    removed = [ref for ref in previous if ref not in current]
                    if changed:
                        changes[key] = changed
                    if removed:
                        changes[key + "_removed"] = removed
                    hashes[key] = current
                else:
                    digest = _hash(item)
                    if hashes.get(key) != digest:
                        changes[key] = item
                    hashes[key] = digest
            control_hash = _hash(control)
            if not messages:
                messages.extend([{"role": "system", "content": instructions},
                                 {"role": "user", "content": "任务与材料：\n" + _json(value)}])
                saved["control_hash"] = control_hash
                saved["sql_hashes"] = [_hash(row["sql"]) for row in value["query_results"] if row.get("sql")]
            elif changes or saved.get("control_hash") != control_hash:
                if saved.get("control_hash") != control_hash:
                    changes["remaining_seconds_for_fetch"] = value["remaining_seconds_for_fetch"]
                    changes["analysis_resources"] = resources
                    saved["control_hash"] = control_hash
                messages.append({"role": "user", "content": _json({
                    "material_changes": changes, "observed_at": task_store.now()})})

    def save_messages(self, messages: list[dict]) -> None:
        """Persist provider repairs/replies before execution, rejecting prefix changes."""
        with task_store.mutate(self.body["analysis_id"]) as state:
            saved = self._task(state)["worker_dialogue"]
            previous = saved["messages"]
            if messages[:len(previous)] != previous:
                raise ValueError("worker dialogue history cannot be rewritten")
            if messages == previous:
                return
            saved["messages"] = deepcopy(messages)
            # A valid final assistant reply and its stable attempt ID commit
            # together, so a crash cannot strand an untracked action.
            if len(messages) > len(previous) and messages[-1]["role"] == "assistant":
                from ..knowledge.extraction_llm import ExtractionLLMProvider
                proposal = FetchAction.model_validate(ExtractionLLMProvider._load_payload(
                    messages[-1]["content"], FetchAction))
                saved["pending"] = {"attempt_id": "worker-" + uuid.uuid4().hex,
                                    "proposal": proposal.model_dump(), "state": "prepared"}
                if proposal.sql:
                    digest = _hash(proposal.sql)
                    if digest not in saved.setdefault("sql_hashes", []):
                        saved["sql_hashes"].append(digest)

    def pending(self) -> dict | None:
        """Return the persisted action awaiting confirmed feedback."""
        return deepcopy(self._read().get("pending"))

    def execute_pending(self) -> dict:
        """Recover confirmed results; never replay an action with an unknown outcome."""
        from . import fetch_service as fetch

        with task_store.mutate(self.body["analysis_id"]) as state:
            saved = self._task(state)["worker_dialogue"]
            pending = saved["pending"]
            attempt = state.get("attempts", {}).get(pending["attempt_id"])
            if attempt:
                response = attempt.get("response") or {}
                if attempt["status"] != "completed" or response.get("reason") in {
                        "worker_interrupted", "action_error"}:
                    return {"ok": False, "status": "resume_task", "reason": "worker_action_indeterminate"}
                response = deepcopy(response)
            elif pending["state"] != "prepared":
                return {"ok": False, "status": "resume_task", "reason": "worker_action_indeterminate"}
            else:
                response = None
                pending["state"] = "executing"
            request = {**self.body, "attempt_id": pending["attempt_id"], "proposal": pending["proposal"]}
        if response is None:
            response = fetch.step(request)
        self.feedback(response)
        return response

    def feedback(self, response: dict) -> None:
        """Append bounded feedback once, retaining previews/docs and changed executed SQL."""
        feedback = model_feedback(response)
        with task_store.mutate(self.body["analysis_id"]) as state:
            saved = self._task(state)["worker_dialogue"]
            seen = saved["hashes"].get("query_results", {})
            known_sql = saved.setdefault("sql_hashes", [])

            def compact(value):
                if isinstance(value, list):
                    return [compact(item) for item in value]
                if not isinstance(value, dict):
                    return value
                if value.get("evidence_id") in seen and "preview_rows" in value:
                    return {"evidence_id": value["evidence_id"]}
                result = {key: compact(item) for key, item in value.items() if key != "materials"}
                if result.get("sql"):
                    digest = _hash(result["sql"])
                    if digest in known_sql:
                        result.pop("sql")
                    else:
                        known_sql.append(digest)
                return result

            feedback = compact(feedback)
            # Query results and loaded docs are already visible in this reply;
            # the next material synchronization must not copy them again.
            from .result_tools import model_record
            task = state["tasks"][self.body["task_id"]]
            ids = {r.get("evidence_id") for r in response.get("results", [])}
            if isinstance(response.get("result"), dict):
                ids.add(response["result"].get("evidence_id"))
            for record in task.get("results", []):
                if record["evidence_id"] in ids:
                    saved["hashes"].setdefault("query_results", {})[record["evidence_id"]] = _hash(model_record(record))
            doc = response.get("computation_doc")
            if doc:
                projected = {key: doc[key] for key in ("algorithm", "documentation")}
                saved["hashes"].setdefault("computation_docs", {})[doc["algorithm"]] = _hash(projected)
            physical_id = response.get("evidence_id")
            for record in task.get("evidence_requests", []):
                if record["evidence_id"] == physical_id:
                    saved["hashes"].setdefault("physical_evidence", {})[physical_id] = _hash(record)
            # These were emitted by the assistant action and accepted into
            # durable task state; do not echo their complete text in materials.
            saved["hashes"]["findings"] = [_hash(row) for row in task.get("findings", [])]
            if task.get("pending_computation"):
                saved["hashes"]["pending_computation"] = _hash(task["pending_computation"])
            saved["messages"].append({"role": "user", "content": _json({"action_feedback": feedback})})
            saved.pop("pending", None)

    def failure(self, failure: dict) -> None:
        """Keep a model failure visible without replacing previous exchanges."""
        messages = self.messages
        messages.append({"role": "user", "content": _json({"model_failure": failure})})
        self.save_messages(messages)
