# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Plan-aware selection; mandatory rules are never truncated by similarity."""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone

from . import store

TARGET_KEYS = ("metric_keys", "term_ids", "entity_ids", "column_ids", "table_ids", "dimensions", "scenarios")


def target_refs(scope: dict) -> set[str]:
    return {str(ref) for key in TARGET_KEYS for ref in scope.get(key) or []}


def visible_assets(*, source_ids: list[str] | None = None, versions: dict | None = None) -> list[dict]:
    """Published authority only; used by discovery, full-read and L2 completion."""
    from ..semantic.eligibility import resolve

    return [result.view for asset in store.list_assets(status="published")
            if asset["asset_type"] in {"mapping", "rule"}
            and (result := resolve(store._workspace(), asset["asset_type"], asset["asset_id"],
                                   source_ids=source_ids, versions=versions)).eligible]


def rules_for_context(
    refs: set[str],
    *,
    source_ids: list[str] | None = None,
    versions: dict | None = None,
    assets: list[dict] | None = None,
) -> dict:
    """Pre-plan applicability closure. Similarity and top-k never limit rules."""
    visible = visible_assets(source_ids=source_ids, versions=versions)
    if assets is not None:
        wanted = {asset["asset_id"] for asset in assets}
        visible = [asset for asset in visible if asset["asset_id"] in wanted]
    rules = [
        asset_view(asset)
        for asset in visible
        if asset["asset_type"] == "rule"
        and (
            target_refs(asset["scope"]).intersection(refs)
            # An unbound rule loads globally only when the reviewer marked
            # it workspace-wide; a missing binding is a governance debt,
            # not an implicit "applies to everything".
            or (not target_refs(asset["scope"]) and asset["scope"].get("workspace_wide") is True)
        )
    ]
    return {
        "rules": rules,
        "trace": {
            "stage": "pre_plan",
            "rule_policy": "all_applicable",
            "status": "ok",
            "rules_selected": len(rules),
            "path": "metadata_applies_to+scope",
            "refs": sorted(refs),
        },
    }


def bind_plan_refs(plan: dict, workspace_id: str, snapshots: dict) -> None:
    """Add server-derived physical refs for final rule applicability checks.

    A component selecting a metric need not repeat all of its bound columns in
    material_refs. Rules scoped to those columns must still survive rechecking.
    """
    from ..metrics import semantic_link, store as metric_store

    if not any(component.get("selected_metrics") for component in plan.get("components") or []):
        return
    source_map = semantic_link.resolve_source_map(workspace_id)
    selected = {item["metric_key"]: item for item in plan.get("metrics_selected") or []}
    for component in plan.get("components") or []:
        refs = set()
        for key in component.get("selected_metrics") or []:
            metric = selected.get(key) or {}
            from ..metrics.graph_projection import resolve_term, EDGE_MEASURES_CONCEPT

            for mapping in metric_store.list_concept_maps(metric.get("revision_id") or "", status="confirmed"):
                if mapping.relation_type == EDGE_MEASURES_CONCEPT:
                    term = resolve_term(mapping.target_ref)
                    if term and term.get("status") == "active":
                        refs.add(str(term["term_id"]))
            for binding in metric_store.list_bindings(metric.get("revision_id") or ""):
                sid = source_map.get(binding.datasource_ref)
                if not sid or sid not in snapshots or plan.get("source_id") and plan["source_id"] != sid:
                    continue
                candidates = [
                    table
                    for table in snapshots[sid].tables
                    if table.status == "active"
                    and (table.name == binding.source_table or table.fqn == binding.source_table)
                ]
                if len(candidates) != 1:
                    continue
                table = candidates[0]
                refs.add(table.node_id)
                bound_columns = {physical.split(".")[-1] for physical in binding.column_map.values()}
                refs.update(
                    column.node_id
                    for column in table.columns
                    if column.status == "active" and column.name in bound_columns
                )
        component["authority_refs"] = sorted(refs)


def resolve_for_plan(plan: dict) -> dict:
    assets = visible_assets()
    assets += store.list_assets(status="published", asset_type="example")
    # Legacy published logical refs receive the same normalization as newly
    # reviewed assets, so existing rules also survive node-ID plan rechecks.
    from .publication import normalize_scope_refs

    if any(any((asset.get("scope") or {}).get(key) for key in ("column_ids", "table_ids")) for asset in assets):
        from ..metrics import semantic_link

        try:
            _refs, snapshots = semantic_link.current_snapshots([])
        except Exception:  # noqa: BLE001 — no snapshots: retain logical refs without per-asset retries
            snapshots = {}
        assets = [normalize_scope_refs(asset, snapshots=snapshots) for asset in assets]
    rules, examples, evidence, rejected, per_component = {}, {}, {}, [], {}
    for component in plan.get("components") or []:
        cid = str(component.get("component_id") or "")
        metrics = set(map(str, component.get("selected_metrics") or []))
        dimensions = set(map(str, component.get("dimensions") or []))
        refs = set(map(str, component.get("material_refs") or []))
        refs.update(map(str, component.get("authority_refs") or []))
        refs |= {ref.removeprefix("term:") for ref in refs if ref.startswith("term:")}
        refs |= {ref.removeprefix("entity:") for ref in refs if ref.startswith("entity:")}
        refs |= {ref.removeprefix("mapping:") for ref in refs if ref.startswith("mapping:")}
        refs |= {ref.removeprefix("rule:") for ref in refs if ref.startswith("rule:")}
        refs |= {ref.removeprefix("metric:") for ref in refs if ref.startswith("metric:")}
        refs |= {ref.removeprefix("dimension:") for ref in refs if ref.startswith("dimension:")}
        refs |= set(map(str, plan.get("scenario_ids") or []))
        refs |= metrics | dimensions
        # Follow reviewed knowledge links, independent of catalog ordering.
        linked_assets = {asset["asset_id"]: asset for asset in assets if asset["asset_type"] in {"mapping", "rule"}}
        queue, visited = list(refs.intersection(linked_assets)), set()
        while queue:
            asset_id = queue.pop()
            if asset_id in visited:
                continue
            visited.add(asset_id)
            linked = linked_assets[asset_id]
            if scope_reason(linked["scope"], plan, metrics):
                continue
            targets = target_refs(linked["scope"])
            refs.update(targets)
            queue.extend(targets.intersection(linked_assets).difference(visited))
        crules, cexamples = [], []
        component_evidence = {}
        example_full: dict[str, dict] = {}
        for asset in assets:
            if asset["asset_type"] not in {"rule", "example"}:
                continue
            reason = scope_reason(asset["scope"], plan, metrics)
            if reason:
                rejected.append({"component_id": cid, "asset_id": asset["asset_id"], "reason": reason})
                continue
            scope = asset["scope"]
            targets = set()
            for key in ("metric_keys", "term_ids", "entity_ids", "column_ids", "table_ids", "dimensions", "scenarios"):
                targets.update(map(str, scope.get(key) or []))
            if asset["asset_type"] == "rule":
                # Applicability edges are a union. Scope dimensions such as source,
                # version and effective time are conjunctive gates above.
                if not targets and scope.get("workspace_wide") is not True:
                    continue  # unbound and unmarked: governance debt, not a global rule
                if targets and not targets.intersection(refs):
                    continue
                # P0-1b：每成分只挂引用（asset_id+title），正文在全局 rules 区一份
                # ——同批规则按成分各复制一份曾把 plan 响应撑到 122K（2026-10-21
                # 实测信噪比 3%）。模型按 asset_id 关联同响应内的全局区。
                crules.append({"asset_id": asset["asset_id"], "title": asset["title"]})
                rules[asset["asset_id"]] = asset_view(asset)
            else:
                if targets and not targets.intersection(refs):
                    reason = "plan_incompatible"
                elif scope.get("metric_keys") and not set(scope["metric_keys"]).issubset(metrics):
                    reason = "metric_mismatch"
                elif scope.get("dimensions") and not set(scope["dimensions"]).issubset(dimensions):
                    reason = "dimension_mismatch"
                elif scope.get("dialects") and str(plan.get("dialect") or "").lower() not in {
                    x.lower() for x in scope["dialects"]
                }:
                    reason = "dialect_mismatch"
                if reason:
                    rejected.append({"component_id": cid, "asset_id": asset["asset_id"], "reason": reason})
                    continue
                # P0-1b：样例同规则处理——每成分引用（asset_id+title），全文在全局
                # examples 区；预算仍按全文大小计（下方 example_full）。
                cexamples.append({"asset_id": asset["asset_id"], "title": asset["title"]})
                example_full[asset["asset_id"]] = asset_view(asset)
            source = asset["source"]
            if source.get("evidence_id"):
                citation = {
                    "asset_id": asset["asset_id"],
                    "document_version_id": source.get("document_version_id"),
                    "evidence_id": source["evidence_id"],
                    "span": source.get("evidence_span"),
                    "quote": source.get("evidence_quote"),
                }
                evidence[asset["asset_id"]] = citation
                component_evidence[asset["asset_id"]] = citation
        # Optional examples use their own bounded budget. Rules remain complete.
        example_budget = max(0, int(os.environ.get("KNOWLEDGE_EXAMPLE_MAX_CHARS", "8000")))
        used, retained = 0, []
        for example in sorted(cexamples, key=lambda a: a["asset_id"]):
            size = len(json.dumps(example_full.get(example["asset_id"]) or example, ensure_ascii=False))
            if used + size > example_budget:
                rejected.append({"component_id": cid, "asset_id": example["asset_id"], "reason": "example_budget"})
                continue
            used += size
            retained.append(example)
            examples[example["asset_id"]] = example_full[example["asset_id"]]
        per_component[cid] = {
            "rules": crules,
            "examples": retained,
            # evidence 同 rules 处理：成分只挂 asset_id 引用，引用全文
            # 在全局 evidence 区一份（12 条 citation × N 成分的副本
            # 曾占 plan 响应 ~11K）
            "evidence": sorted(component_evidence),
            "example_chars": used,
            "g1_uses_examples": False,
        }
    return {
        "rules": list(rules.values()),
        "examples": list(examples.values()),
        "evidence": list(evidence.values()),
        "components": per_component,
        "trace": {
            "rule_policy": "all_applicable",
            "rules_selected": len(rules),
            "examples_selected": len(examples),
            "examples_rejected": rejected,
            "g1_uses_examples": False,
        },
    }


def scope_reason(scope: dict, plan: dict, metrics: set[str]) -> str:
    now = datetime.now(timezone.utc)
    if scope.get("valid_from") and _time(scope["valid_from"]) > now:
        return "not_yet_valid"
    if scope.get("valid_to") and _time(scope["valid_to"]) <= now:
        return "expired"
    # Scope gates are conjunctive over dimensions the plan actually declared.
    # Single-source workspaces routinely omit source_id; an undeclared source
    # must not reject assets scoped to the workspace's only source.
    sources = {plan["source_id"]} if plan.get("source_id") else set(plan.get("source_ids") or [])
    if scope.get("source_ids") and sources and not sources.intersection(scope["source_ids"]):
        return "source_scope_mismatch"
    if scope.get("release_ids") and plan.get("release_id") not in scope["release_ids"]:
        return "release_mismatch"
    snapshots = {str(s.get("snapshot_id") or "") for s in (plan.get("semantic_versions") or {}).get("snapshots", [])}
    if scope.get("snapshot_ids") and not set(scope["snapshot_ids"]).issubset(snapshots):
        return "snapshot_mismatch"
    revisions = {str(m.get("metric_key")): str(m.get("revision_id") or "") for m in plan.get("metrics_selected") or []}
    if any(
        key in metrics and revisions.get(key) != revision
        for key, revision in (scope.get("metric_revisions") or {}).items()
    ):
        return "metric_revision_mismatch"
    return ""


def asset_view(asset: dict) -> dict:
    # LLM 面视图：不带 source（path/sha256/parser/chunker 等 14 键出处约 734 字符/条，
    # 为正文的 5 倍，模型从不消费；实测 2026-10-21 会话规则 6 次重复传输 64K 字符，
    # 信噪比 3%）。溯源不依赖本视图：knowledge store 按 asset_id 持有全量出处，
    # resolve_for_plan 的 evidence 区另留紧凑引用（document_version_id/span/quote）。
    # origin 单键保留：manual/schema_auto 的证据豁免判据（评审即出处 / schema
    # 元素即出处，见 validate_publication）需随数据流进 manifest，否则下游
    # 断言只能看见「无锚点」而恒误报（2026-10-22 评测 17 例 knowledge 误判根因）。
    row = {key: asset[key] for key in ("asset_id", "title", "content", "revision", "scope", "asset_type")}
    row["origin"] = (asset.get("source") or {}).get("origin") or ""
    row["payload"] = asset.get("payload") or {}
    return row


def _time(value: str) -> datetime:
    """解析时间；naive 按本地时区（与全仓 timeutil 契约一致，2026-10-27 起）。"""
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return parsed if parsed.tzinfo else parsed.astimezone()
