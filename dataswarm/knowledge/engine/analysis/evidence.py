"""One evidence validity policy for collection, coverage and live delivery."""
from __future__ import annotations

from copy import deepcopy

from ..semantic.model import MetadataSnapshot


def owners(state: dict) -> dict[str, dict]:
    """Project computation ownership separately from real task state and counts."""
    values = dict(state.get("tasks", {}))
    for key, computation in state.get("computations", {}).items():
        values[key] = {**computation, "spec": {"task_id": key, "source_id": computation["source_id"],
            "query_text": computation["reason"], "goal_ids": [], "perspective_ids": [], "constraints": []},
            "completion": {"status": "completed"}, "result": {}}
    return values


def lineage_refs(refs: set[str], records: dict[str, dict]) -> set[str]:
    """Expand explicit citations to their valid inputs for coverage, without copying ownership."""
    expanded = set(refs)
    pending = list(refs)
    while pending:
        record = records.get(pending.pop(), {}).get("result", {})
        for ref in record.get("input_evidence_refs", []):
            if ref in records and ref not in expanded:
                expanded.add(ref)
                pending.append(ref)
    return expanded


def results(task: dict) -> list[dict]:
    """Return durable query evidence, including the single-result projection."""
    return task.get("results") or ([task["result"]] if task.get("result") else [])


def valid(result: dict) -> bool:
    """Query validity is independent of business-task completion."""
    return bool(result.get("evidence_id")
                and result.get("quality", "usable") in {"usable", "qualified", "valid_empty"}
                and not result.get("truncated")
                and not any(c.get("status") == "fail" for c in result.get("checks", [])))


def available(state: dict) -> dict[str, dict]:
    """Project each usable query with its owning task for reporting and coverage."""
    candidates = {r["evidence_id"]: {**task, "result": r} for task in owners(state).values()
            if task.get("status") != "planned"
            if (task.get("last_error") or {}).get("reason") not in {"authorization", "revocation", "read_only"}
            for r in results(task) if valid(r)}
    # A derived artifact cannot outlive any input, even when its own file exists.
    while True:
        invalid = {eid for eid, owner in candidates.items()
                   if not set(owner["result"].get("input_evidence_refs", [])) <= candidates.keys()}
        if not invalid:
            return candidates
        for eid in invalid:
            candidates.pop(eid)


def usable(task: dict) -> bool:
    """A completed business task needs valid evidence for its completion claim."""
    records = {r["evidence_id"]: r for r in results(task) if valid(r)}
    completion = task.get("completion") or {}
    refs = completion.get("evidence_refs") or list(records)
    return bool(task.get("status") in {"succeeded", "qualified"} and records
                and completion.get("status", "completed") == "completed" and set(refs) <= records.keys())


def replaced(state: dict, task_id: str) -> bool:
    """Only a usable, explicitly validated replacement satisfies an old task."""
    old = state.get("tasks", {}).get(task_id, {})
    seen = {task_id}
    while old.get("replacement_id"):
        key = old["replacement_id"]
        if key in seen:
            return False
        seen.add(key)
        old = state["tasks"].get(key, {})
        if usable(old):
            return True
    return False


def _same_semantics(previous: MetadataSnapshot | None, current: MetadataSnapshot) -> bool:
    """Allow observation-only refreshes while retaining structure, source and relationship checks."""
    from ..semantic.fingerprint import table_fingerprint

    if previous is None or previous.source != current.source:
        return False
    if (previous.collector_version, previous.rule_version) != (current.collector_version, current.rule_version):
        return False
    current_columns = {c.node_id: c for t in current.tables for c in t.columns}
    for table in previous.tables:
        for column in table.columns:
            other = current_columns.get(column.node_id)
            if other is None:
                return False
            # Numeric observations may have supplied query thresholds.
            # Top-k sampling/order is observational and cannot redefine SQL.
            if column.numeric_profile and column.numeric_profile != other.numeric_profile:
                return False

    def content(snapshot):
        from .explore import _table_sql

        tables = {t.node_id: (t.status, t.table_role, _table_sql(snapshot, t, "duckdb"), table_fingerprint(t), tuple(sorted(
            (c.node_id, c.status, c.is_sensitive, c.sensitivity_class) for c in t.columns)))
            for t in snapshot.tables}
        # Sample overlaps and inferred confidence can change on identical data.
        # Relationship identity, status, cardinality and declared meaning cannot.
        joins = {j.node_id: (j.status, j.cardinality, j.level, tuple(sorted(j.source)),
                            {k: v for k, v in j.evidence.items() if k != "overlap_ratio"})
                 for j in snapshot.joins}
        return tables, joins, snapshot.lineages, snapshot.databases

    try:
        return content(previous) == content(current)
    except ValueError:
        return False


def version_issues(result: dict, workspace_id: str) -> list[str]:
    """Read current publication metadata; callers must stay outside state write locks."""
    from ..metrics import store as metric_store
    from ..datasource import store as source_store
    from ..semantic import repository

    issues = []
    bindings = result.get("source_bindings", [])
    for binding in bindings:
        source_id = binding["source_id"]
        source = source_store.find_local_source(source_id, workspace_id=workspace_id)
        if not source or not source.get("enabled") or int(source.get("binding_generation") or 1) != int(
                binding["binding_generation"]):
            issues.append(f"证据源已删除或改址：{result['evidence_id']} ({source_id})")
    if not bindings:
        for version in result.get("semantic_versions", {}).get("snapshots", []):
            source_id = version["source_id"]
            source = source_store.find_local_source(source_id, workspace_id=workspace_id)
            if not source or not source.get("enabled"):
                issues.append(f"证据源已删除：{result['evidence_id']} ({source_id})")
    for key, revision in result.get("metric_versions", {}).items():
        published = metric_store.published_revision_of(workspace_id, key)
        if published is None or published.revision_id != revision:
            issues.append(f"证据指标口径已撤销或变更：{result['evidence_id']} ({key})；"
                          f"recorded_revision={revision}, current_revision={published.revision_id if published else None}；"
                          "不能修改证据版本字段冒充有效；使用当前有效证据，确需补取由父Agent决定")
    for version in result.get("semantic_versions", {}).get("snapshots", []):
        current = repository.latest_published_snapshot(version["source_id"])
        if current is None or current.snapshot_id != version["snapshot_id"]:
            previous = repository.published_snapshot(version["snapshot_id"]) if current is not None else None
            if current is not None and _same_semantics(previous, current):
                continue
            issues.append(f"证据语义版本已撤销或变更：{result['evidence_id']} ({version['source_id']})；"
                          f"recorded_snapshot={version['snapshot_id']}, current_snapshot={current.snapshot_id if current else None}；"
                          "不能修改证据版本字段；使用有效证据或保留缺口，补取由父Agent决定")
    return issues


def lineage_issues(result: dict, available_records: dict[str, dict], seen: set[str] | None = None) -> list[str]:
    """Validate recorded input hashes transitively without running business queries."""
    import hashlib
    from pathlib import Path

    visited = set(seen or ())
    eid = result["evidence_id"]
    if eid in visited:
        return ["证据输入引用存在循环：" + eid]
    visited.add(eid)
    issues = []
    hashes = result.get("computation", {}).get("input_hashes", {})
    for ref in result.get("input_evidence_refs", []):
        source = available_records.get(ref, {}).get("result")
        if not source:
            issues.append("输入证据已失效或不可用：" + ref)
            continue
        try:
            actual = hashlib.sha256(Path(source["artifact"]).read_bytes()).hexdigest()
        except OSError:
            actual = None
        if hashes.get(ref) != source.get("artifact_hash") or actual != hashes.get(ref):
            issues.append("输入证据文件已变更：" + ref)
        issues.extend(lineage_issues(source, available_records, visited))
    return issues


def refresh(analysis_id: str) -> bool:
    """Persist stale evidence before finishing/rendering, without business SQL or model work.

    Only publication metadata is read. Compare the result again under the short
    transaction so a late check cannot invalidate a different execution result.
    """
    from . import budget_service as budget, task_store

    snapshot = task_store.get(analysis_id)
    available_records = available(snapshot)
    invalid = {}
    for key, task in owners(snapshot).items():
        for result in results(task):
            if not valid(result):
                continue
            issues = version_issues(result, snapshot["workspace_id"])
            issues.extend(lineage_issues(result, available_records))
            if issues:
                invalid[(key, result["evidence_id"])] = (deepcopy(result), issues)
    available_ids = set(available(snapshot))
    while True:
        rejected = {eid for _, eid in invalid}
        added = False
        for key, task in owners(snapshot).items():
            for result in results(task):
                refs = set(result.get("input_evidence_refs", []))
                if (valid(result) and (key, result["evidence_id"]) not in invalid
                        and refs and (refs & rejected or refs - available_ids)):
                    invalid[(key, result["evidence_id"])] = (deepcopy(result), ["输入证据已失效或不可用"])
                    added = True
        if not added:
            break
    if not invalid:
        return False
    changed = False
    with task_store.mutate(analysis_id) as state:
        for (key, eid), (expected, issues) in invalid.items():
            task = state["tasks"].get(key) or state.get("computations", {}).get(key)
            result = next((r for r in results(task or {}) if r.get("evidence_id") == eid), None)
            if result != expected or not valid(result or {}):
                continue
            result.update(quality="stale", invalidation_reasons=issues)
            if task.get("result", {}).get("evidence_id") == eid:
                task["result"].update(quality="stale", invalidation_reasons=issues)
            task["last_error"] = {"reason": "evidence_stale", "detail": issues}
            budget.event(state, "quality", "evidence_invalidated", key,
                         evidence_id=expected["evidence_id"], reasons=issues)
            changed = True
        if changed and isinstance(state.get("report"), dict):
            state["report"]["validation"] = "invalidated"
            state["report"]["delivery_status"] = "invalidated"
            # Existing files remain historical artifacts, never a new delivery.
            for field in ("html_path", "md_path", "delivered_paths"):
                state["report"].pop(field, None)
    return changed
