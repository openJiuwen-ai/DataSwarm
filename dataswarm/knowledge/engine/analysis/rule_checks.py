# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Deterministically enforce typed applicable filters; prose remains advisory."""
from __future__ import annotations

import sqlglot
from sqlglot import exp

from ..knowledge import selection


def check(sql: str, spec: dict, context: dict, dialect: str) -> list[dict]:
    tree = sqlglot.parse_one(sql, read=dialect)
    tables = {t.name for t in tree.find_all(exp.Table)}
    columns = {c.name for c in tree.find_all(exp.Column)}
    refs = set(spec.get("material_refs") or []) | set(spec.get("selected_metrics") or [])
    for table in context.get("packs", {}).get("schema_tables", []):
        if table["table"].split(".")[-1] not in tables:
            continue
        refs.add(table["table_id"])
        refs.update(c["node_id"] for c in table["columns"] if c["name"] in columns)
    # 多源开放探索：知识规则可见性按工作空间全源判定（当前授权范围）
    from ..datasource import store as source_store
    from dataswarm.knowledge.engine.common import workspace_context

    all_sources = [str(row.get("source_id")) for row in source_store.list_sources_readonly(
        workspace_id=workspace_context.current_workspace().workspace_id or None) if row.get("source_id")]
    assets = selection.visible_assets(source_ids=all_sources, versions=context.get("semantic_versions"))
    applicable = [a for a in assets if a["asset_type"] == "rule" and (
        selection.target_refs(a["scope"]) & refs or a["scope"].get("workspace_wide") is True)]
    checks = []
    for rule in applicable:
        payload = rule.get("payload") or {}
        if payload.get("mode") != "fixed_filter":
            checks.append({"name": "knowledge_rule", "status": "unknown", "asset_id": rule["asset_id"],
                           "detail": "文字规则由模型解释，未声明为机器校验通过"})
            continue
        passed = _filter_present(tree, payload, dialect)
        checks.append({"name": "knowledge_rule", "status": "pass" if passed else "fail",
                       "asset_id": rule["asset_id"], "detail": "" if passed else (
                           f"缺少规则要求的实际过滤条件：field={payload['field']}，"
                           f"operator={payload['operator']}，value={payload['value']!r}；"
                           "在WHERE/HAVING的有效合取条件中应用，不以列名出现或OR代替")})
    return checks


def _filter_present(tree: exp.Expression, rule: dict, dialect: str) -> bool:
    """Require a real WHERE/HAVING conjunction; mentioning a field/OR is insufficient."""
    field = str(rule["field"])
    field_parts = sqlglot.parse_one(field, read=dialect)
    if not isinstance(field_parts, exp.Column):
        return False
    target_table = field_parts.table
    target_column = field_parts.name
    column = exp.column(field.split(".")[-1])
    value = rule["value"]
    def literal(value):
        return exp.convert(value)
    operators = {"=": exp.EQ, "!=": exp.NEQ, ">": exp.GT, ">=": exp.GTE, "<": exp.LT, "<=": exp.LTE}
    operator = rule["operator"]
    if operator in {"IN", "NOT IN"}:
        if not isinstance(value, list):
            return False
        expected = exp.In(this=column, expressions=[literal(v) for v in value])
        if operator == "NOT IN":
            expected = exp.Not(this=expected)
    else:
        expected = operators[operator](this=column, expression=literal(value))

    def canonical(node):
        node = node.copy()
        for col in node.find_all(exp.Column):
            col.set("table", None)
        return node.sql(dialect=dialect, normalize=True)

    expected_sql = canonical(expected)
    from sqlglot.optimizer.scope import Scope, build_scope

    root = build_scope(tree)
    if root is None:
        return False

    def origins(scope, col, visited=None):
        """Resolve only identity projections, never equate same-name join columns."""
        visited = set(visited or ())
        if id(scope) in visited:
            return set()
        visited.add(id(scope))
        sources = {alias: pair[1] for alias, pair in scope.selected_sources.items()}
        aliases = [col.table] if col.table else list(sources) if len(sources) == 1 else []
        found = set()
        for alias in aliases:
            source = sources.get(alias)
            if isinstance(source, exp.Table):
                if col.name == target_column and (not target_table or source.name == target_table):
                    found.add((alias,))
            elif isinstance(source, Scope) and isinstance(source.expression, exp.Select):
                if any(source.expression.args.get(key) is not None for key in ("group", "limit", "offset", "distinct")):
                    continue
                outputs = [p for p in source.expression.selects if p.alias_or_name == col.name]
                direct = outputs[0].unalias() if len(outputs) == 1 else None
                if isinstance(direct, exp.Column):
                    found.update((alias, *path) for path in origins(source, direct, visited))
                elif not outputs and any(p.is_star for p in source.expression.selects):
                    found.update((alias, *path) for path in origins(source, exp.column(col.name), visited))
        return found

    def conjunctions(node):
        if isinstance(node, exp.Paren):
            yield from conjunctions(node.this)
        elif isinstance(node, exp.And):
            yield from conjunctions(node.this)
            yield from conjunctions(node.expression)
        else:
            yield node

    def visit(scope, inherited):
        protected = set(inherited)
        for clause in (scope.expression.args.get("where"), scope.expression.args.get("having")):
            if clause:
                if any(join.side.upper() in {"LEFT", "RIGHT", "FULL"} for join in
                       scope.expression.args.get("joins", [])):
                    # Outer-join WHERE can filter the nullable side while leaving
                    # unfiltered preserved rows; do not propagate that inference.
                    safe_outer_propagation = False
                else:
                    safe_outer_propagation = True
                for predicate in conjunctions(clause.this):
                    if canonical(predicate) == expected_sql:
                        cols = list(predicate.find_all(exp.Column))
                        if len(cols) == 1:
                            candidates = origins(scope, cols[0])
                            protected.update(candidates if safe_outer_propagation else
                                             {p for p in candidates if len(p) == 1})
        for alias, (_node, source) in scope.selected_sources.items():
            if isinstance(source, exp.Table):
                if (not target_table or source.name == target_table) and (alias,) not in protected:
                    return False
            elif isinstance(source, Scope) and not visit(source, {p[1:] for p in protected if p[0] == alias}):
                return False
        for branch in scope.union_scopes:
            if not visit(branch, protected):
                return False
        # Scalar subqueries are independently checked, never used to satisfy an outer rule.
        for subquery in scope.subquery_scopes:
            if not visit(subquery, set()):
                return False
        return True

    try:
        return visit(root, set())
    except (ValueError, sqlglot.errors.OptimizeError):
        return False
