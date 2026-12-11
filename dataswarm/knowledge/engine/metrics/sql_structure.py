"""SQL syntax features shared by metric examples and analysis consumers."""
from __future__ import annotations

import sqlglot
from sqlglot import exp

def features(sql: str, dialect: str = "mysql") -> dict:
    """Describe structural characteristics without guessing a business metric."""
    tree = sqlglot.parse_one(sql, read=dialect)
    if not isinstance(tree, exp.Query):
        raise ValueError("examples must be read-only queries")
    return {
        "group_by": sorted(g.sql(dialect=dialect) for group in tree.find_all(exp.Group) for g in group.expressions),
        "aggregates": sorted({type(a).__name__ for a in tree.find_all(exp.AggFunc)}),
        "tables": sorted({t.name for t in tree.find_all(exp.Table)}),
        "window": bool(list(tree.find_all(exp.Window))),
        "ratio": bool(list(tree.find_all(exp.Div))),
        "predicates": sorted(w.sql(dialect=dialect) for w in tree.find_all(exp.Where)),
    }


def signature(sql: str, dialect: str = "mysql") -> dict:
    """Simple explainable example keys; no canonical SQL supplied by a model."""
    tree = sqlglot.parse_one(sql, read=dialect)
    if not isinstance(tree, exp.Select) or list(tree.find_all(exp.Join)) or list(tree.find_all(exp.Window)):
        raise ValueError("complex SQL examples require explicit structural proof")
    groups = []
    for item in (tree.args.get("group").expressions if tree.args.get("group") else []):
        if not isinstance(item, exp.Column):
            raise ValueError("example grouping must be direct columns")
        groups.append(item.name)
    predicates = []
    clause = tree.args.get("where")
    for item in clause.this.flatten() if clause and isinstance(clause.this, exp.And) else [clause.this] if clause else []:
        if not isinstance(item, (exp.EQ, exp.NEQ, exp.GT, exp.GTE, exp.LT, exp.LTE, exp.In)):
            raise ValueError("unsupported example predicate")
        col = item.this
        if not isinstance(col, exp.Column):
            raise ValueError("example predicate requires a column")
        op = {exp.EQ: "=", exp.NEQ: "!=", exp.GT: ">", exp.GTE: ">=", exp.LT: "<", exp.LTE: "<=", exp.In: "IN"}[type(item)]
        predicates.append([col.name, op])
    return {"tables": sorted({t.name for t in tree.find_all(exp.Table)}), "group_by": sorted(groups),
            "aggregates": sorted({type(a).__name__.upper() for a in tree.find_all(exp.AggFunc)}),
            "predicates": sorted(predicates), "ratio": bool(list(tree.find_all(exp.Div)))}
