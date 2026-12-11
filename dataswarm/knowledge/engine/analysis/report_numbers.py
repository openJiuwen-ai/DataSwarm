"""Bind report numbers to owned CSV cells and bounded arithmetic, without inference."""

from __future__ import annotations

import ast
from copy import deepcopy
import csv
from decimal import Decimal, InvalidOperation, localcontext
import hashlib
import io
from pathlib import Path
import re

from .evidence import available
from .report_contract import EVIDENCE_FIELDS

_TOKEN = re.compile(r"\{\{([A-Za-z][A-Za-z0-9_]*)\}\}")


def _number(value: object) -> Decimal:
    if isinstance(value, bool):
        raise ValueError("数值不能为布尔值")
    try:
        number = Decimal(str(value))
    except InvalidOperation as exc:
        raise ValueError(f"不是有效数值：{value!r}") from exc
    if not number.is_finite():
        raise ValueError("数值为空或非有限值")
    return number


def _calculate(expression: object, inputs: dict[str, Decimal]) -> Decimal:
    if not isinstance(expression, str) or len(expression) > 500:
        raise ValueError("expression必须为不超过500字符的算术表达式")
    try:
        tree = ast.parse(expression, mode="eval")
    except SyntaxError as exc:
        raise ValueError("expression算术语法错误") from exc
    if len(list(ast.walk(tree))) > 64:
        raise ValueError("expression过长")

    def evaluate(node: ast.AST) -> Decimal:
        if isinstance(node, ast.Name) and node.id in inputs:
            return inputs[node.id]
        if isinstance(node, ast.Constant) and type(node.value) in (int, float):
            return _number(node.value)
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
            value = evaluate(node.operand)
            return -value if isinstance(node.op, ast.USub) else value
        if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.Sub, ast.Mult, ast.Div)):
            left, right = evaluate(node.left), evaluate(node.right)
            if isinstance(node.op, ast.Add):
                return left + right
            if isinstance(node.op, ast.Sub):
                return left - right
            if isinstance(node.op, ast.Mult):
                return left * right
            if not right:
                raise ValueError("分母为零，不能生成确定数值")
            return left / right
        raise ValueError("expression只允许已绑定变量、数值常量和加减乘除")

    with localcontext() as context:
        context.prec = 40
        result = evaluate(tree.body)
    return _number(result)


def check_numbers(spec: dict, state: dict, evidence_root: Path | None = None) -> dict:
    """Check explicit numeric bindings; return replacement values and per-item errors.

    This does not infer what arbitrary prose means or certify a chosen business scope.
    """
    records = {key: owner["result"] for key, owner in available(state).items()}
    # Exported snapshots can carry artifact metadata separately from task records.
    for record in state.get("evidence") or []:
        if isinstance(record, dict) and record.get("evidence_id") in records:
            key = record["evidence_id"]
            records[key] = {**record, **records[key]}
    frames: dict[str, tuple[list[str], list[dict]]] = {}
    errors, values, kpis = [], {}, {}

    def scalar(binding: dict, refs: list[str]) -> Decimal:
        if not isinstance(binding, dict):
            raise ValueError("取值绑定必须为对象")
        ref = binding.get("evidence_ref")
        if ref is None and len(refs) == 1:
            ref = refs[0]
        if not isinstance(ref, str) or ref not in refs or ref not in records:
            raise ValueError("evidence_ref必须明确引用本条目的有效证据")
        if ref not in frames:
            record = records[ref]
            raw, expected = record.get("artifact"), record.get("artifact_hash")
            if not raw or not expected:
                raise ValueError("数字证据缺少文件或校验摘要")
            root = evidence_root
            if root is None:
                from dataswarm.knowledge.engine.common.paths import get_user_workspace_dir

                root = Path(get_user_workspace_dir()) / "artifact" / "analysis" / state["analysis_id"]
            root = root.resolve()
            path = Path(raw)
            path = (path if path.is_absolute() else root / path).resolve()
            if not path.is_relative_to(root):
                raise PermissionError("数字证据不属于本次分析")
            try:
                payload = path.read_bytes()
            except OSError as exc:
                raise ValueError("数字证据文件无法读取") from exc
            if hashlib.sha256(payload).hexdigest() != expected:
                raise PermissionError("数字证据哈希不符")
            # Parse the exact bytes that were verified, without a second read.
            reader = csv.DictReader(io.StringIO(payload.decode("utf-8-sig")))
            rows = list(reader)
            frames[ref] = (list(reader.fieldnames or []), rows)
        columns, rows = frames[ref]
        column = binding.get("column")
        if not isinstance(column, str) or column not in columns:
            raise ValueError(f"取值列不存在：{column!r}")
        selector = binding.get("row")
        if isinstance(selector, dict):
            if not set(selector) <= set(columns):
                raise ValueError("行筛选列不存在")
            rows = [row for row in rows if all(str(row[key]) == str(value) for key, value in selector.items())]
        elif type(selector) is int:
            if selector < 0 or selector >= len(rows):
                raise ValueError("行号超出范围")
            rows = [rows[selector]]
        elif selector is not None:
            raise ValueError("row必须为行号或等值筛选对象")
        if not rows:
            raise ValueError("没有匹配的证据行")
        aggregate = binding.get("aggregate")
        if aggregate not in (None, "sum"):
            raise ValueError("aggregate只支持sum；其他计算使用已有计算结果")
        if aggregate == "sum":
            if records[ref].get("data_scope", {}).get("complete") is not True:
                raise ValueError("合计输入范围完整性未确认；使用已有完整结果，不能将样本合计当作完整分母")
            return sum((_number(row[column]) for row in rows), Decimal(0))
        if len(rows) != 1:
            raise ValueError("证据匹配多行；请用row明确定位，或显式aggregate=sum")
        return _number(rows[0][column])

    for field in EVIDENCE_FIELDS:
        items = spec.get(field, [])
        for index, item in enumerate(items if isinstance(items, list) else []):
            if not isinstance(item, dict):
                continue
            from .report_recovery import authorized_item

            if authorized_item(item, state):
                continue
            prefix = f"{field}[{index}]"
            refs = item.get("evidence_refs") or []
            facts = item.get("numeric_facts", {})
            if not isinstance(facts, dict) or len(facts) > 50:
                errors.append(f"{prefix}.numeric_facts: 必须为最多50项的对象")
                continue
            replacements = {}
            for name, fact in facts.items():
                try:
                    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", name) or not isinstance(fact, dict):
                        raise ValueError("数值名称必须为字母开头的标识符，定义必须为对象")
                    inputs = fact.get("inputs")
                    if not isinstance(inputs, dict) or not inputs or len(inputs) > 20:
                        raise ValueError("inputs必须为1到20项证据取值绑定")
                    if any(
                        not isinstance(key, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", key) for key in inputs
                    ):
                        raise ValueError("inputs名称必须为字母开头的标识符")
                    bound = {key: scalar(binding, refs) for key, binding in inputs.items()}
                    number = _calculate(fact.get("expression"), bound)
                    digits = fact.get("digits", 2)
                    if type(digits) is not int or not 0 <= digits <= 10:
                        raise ValueError("digits必须为0到10的整数")
                    style = fact.get("format", "number")
                    if style not in ("number", "percent"):
                        raise ValueError("format只支持number/percent")
                    if style == "percent":
                        number *= 100
                    if "value" in fact and abs(_number(fact["value"]) - number) > Decimal(5).scaleb(-digits - 1):
                        raise ValueError(f"声明数值与证据计算不符，计算结果={number}")
                    replacements[name] = f"{number:.{digits}f}" + ("%" if style == "percent" else "")
                except (ValueError, ArithmeticError) as exc:
                    errors.append(f"{prefix}.numeric_facts.{name}: {exc}")
            if replacements:
                values[prefix] = replacements

            # Fail on unbound placeholders instead of exposing template syntax.
            def tokens(value: object) -> set[str]:
                if isinstance(value, str):
                    return set(_TOKEN.findall(value))
                if isinstance(value, list):
                    return set().union(*(tokens(v) for v in value))
                if isinstance(value, dict):
                    return set().union(*(tokens(v) for k, v in value.items() if k != "numeric_facts"))
                return set()

            missing = tokens(item) - facts.keys()
            if missing:
                errors.append(f"{prefix}.numeric_facts: 占位符缺少绑定：{sorted(missing)}")
            if field == "kpis" and item.get("value_column"):
                try:
                    number = scalar(
                        {
                            "evidence_ref": item.get("data_evidence_ref"),
                            "column": item["value_column"],
                            "row": item.get("row"),
                        },
                        refs,
                    )
                    kpis[prefix] = str(number)
                except (ValueError, ArithmeticError) as exc:
                    errors.append(f"{prefix}.value_column: {exc}")
    return {"errors": errors, "values": values, "kpis": kpis}


def fill_numbers(spec: dict, checked: dict) -> dict:
    """Fill explicit placeholders in all display fields from checked values only."""
    resolved = deepcopy(spec)

    def fill(value: object, replacements: dict) -> object:
        if isinstance(value, str):
            return _TOKEN.sub(lambda match: replacements.get(match[1], match[0]), value)
        if isinstance(value, list):
            return [fill(item, replacements) for item in value]
        if isinstance(value, dict):
            return {key: entry if key == "numeric_facts" else fill(entry, replacements) for key, entry in value.items()}
        return value

    for field in EVIDENCE_FIELDS:
        for index, item in enumerate(resolved.get(field, [])):
            replacements = checked.get("values", {}).get(f"{field}[{index}]", {})
            if replacements:
                resolved[field][index] = fill(item, replacements)
            if f"{field}[{index}]" in checked.get("kpis", {}):
                resolved[field][index]["value"] = checked["kpis"][f"{field}[{index}]"]
    return resolved
