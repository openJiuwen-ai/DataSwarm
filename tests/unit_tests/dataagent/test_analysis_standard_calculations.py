"""Generic table operations must preserve identifiers and survive column renaming."""
import importlib.util
import json
from pathlib import Path
import sqlite3
import subprocess
import sys

import pandas as pd
import pytest

from dataswarm.knowledge.engine.analysis import algorithm_tools

SKILL = Path(__file__).resolve().parents[3] / "dataswarm/skills/data-insight"


@pytest.fixture
def calculator(monkeypatch):
    monkeypatch.setattr(algorithm_tools, "directory", lambda: SKILL)
    spec = importlib.util.spec_from_file_location("table_calculation_tests", SKILL / "scripts/table_ops.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_computation_discovery_preserves_inputs_without_loading_all_parameters(calculator):
    catalog = json.dumps(algorithm_tools.capabilities(), ensure_ascii=False)
    assert "formula_breakdown" in catalog and "distribution" in catalog and "custom_code" in catalog
    assert "两期全部因子值" in catalog and "完整范围" in catalog
    assert "validate=" not in catalog and "params.steps" not in catalog
    assert len(catalog) < 2000
    table = algorithm_tools.describe("table_ops")["documentation"]
    assert "many_to_one" in table and "join.input" in table and "null" in table
    assert "控制后" not in table
    formula = algorithm_tools.describe("formula_breakdown")["documentation"]
    assert "baseline_period" in formula and "每个期间须恰好一行" in formula
    assert "net_share_pct" in formula and "gross_share_pct" in formula
    with pytest.raises(ValueError, match="unknown computation"):
        algorithm_tools.describe("../../config")


@pytest.mark.parametrize("name", ["table_ops", "trend_profile", "outlier_scan", "dim_breakdown", "dim_rank",
                                  "formula_breakdown", "driver_correlation", "custom_code", "aggregate", "distribution"])
def test_each_computation_topic_has_an_isolated_reproducible_contract(calculator, name):
    import hashlib

    answer = algorithm_tools.describe(name)
    assert answer["algorithm"] == name
    assert answer["sha256"] == hashlib.sha256(answer["documentation"].encode("utf-8")).hexdigest()
    assert answer["documentation"] == (SKILL / "references" / f"{name}.md").read_text("utf-8")
    if name in {"custom_code", "aggregate", "distribution"}:
        assert "inputs" in answer["documentation"] and "output" in answer["documentation"]


def test_describe_reads_only_selected_file_and_does_not_follow_links(calculator, monkeypatch):
    original = Path.read_text
    opened = []

    def read(path, *args, **kwargs):
        opened.append(path)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read)
    result = algorithm_tools.describe("dim_breakdown")
    assert opened == [SKILL / "references/dim_breakdown.md"]
    assert "metric-types.md" in result["documentation"]  # Optional link is not eagerly loaded.


def test_discovery_reads_only_catalog_and_exposes_direct_operator_links(calculator, monkeypatch):
    original = Path.read_text
    opened = []

    def read(path, *args, **kwargs):
        opened.append(path)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read)
    value = algorithm_tools.capabilities()
    assert opened == [SKILL / "references/computation-catalog.md"]
    assert "[formula_breakdown](formula_breakdown.md)" in value["catalog"]
    assert "[distribution](distribution.md)" in value["catalog"]


@pytest.mark.parametrize("names", [["category", "latency", "sum"], ["kind id", "time ms", "total"],
                                    ["分类", "耗时 毫秒", "合计"],
                                    ["rank", "value", "delta"]])
def test_renamed_columns_group_sum_share_top_n_and_cumulative(calculator, names):
    group, value, total = names
    frame = pd.DataFrame([["001", "6"], ["002", "3"], ["001", "1"]], columns=[group, value])
    answer = calculator.run(frame, {"steps": [
        {"op": "cast", "column": value, "type": "number"},
        {"op": "aggregate", "group_by": [group], "measures": [
            {"column": value, "function": "sum", "as": total}], "emit": "all"},
        {"op": "derive", "as": "fraction", "expression": {"op": "divide",
            "left": {"column": total}, "right": {"op": "sum", "column": total}}},
        {"op": "cumulative", "group_by": [], "order_by": [{"column": total, "direction": "desc"}],
         "measures": [{"column": total, "as": "running"}]},
        {"op": "limit", "n": 1, "emit": "top"}]})
    assert answer["status"] == "ok", answer
    assert answer["tables"]["all"]["rows"] == [["001", 7], ["002", 3]]
    assert answer["tables"]["top"]["rows"] == [["001", 7, .7, 7]]
    assert set(answer["tables"]) == {"all", "top"}


def test_grouped_cumulative_null_count_size_and_distinct(calculator):
    frame = pd.DataFrame([["A", 2, 5], ["B", 1, -3], ["A", 1, 2], ["A", 3, None]],
                         columns=["g", "sequence", "v"])
    answer = calculator.run(frame, {"steps": [{"op": "cumulative", "group_by": ["g"],
        "order_by": [{"column": "sequence", "direction": "asc"}],
        "measures": [{"column": "v", "as": "running"}], "emit": "cumulative"},
        {"op": "aggregate", "group_by": ["g"], "measures": [
            {"column": "v", "function": "count", "as": "count"},
            {"function": "size", "as": "size"},
            {"column": "v", "function": "nunique", "include_null": True, "as": "distinct"},
            {"column": "v", "function": "mean", "as": "mean"}], "emit": "aggregates"}]})
    assert answer["status"] == "ok", answer
    rows = answer["tables"]["cumulative"]["rows"]
    assert [r[-1] for r in rows if r[0] == "A"] == [2, 7, None]
    groups = {r[0]: r[1:] for r in answer["tables"]["aggregates"]["rows"]}
    assert groups == {"B": [1, 1, 1, -3], "A": [2, 3, 3, 3.5]}


def test_all_null_sum_and_empty_table_do_not_invent_zero(calculator):
    step = {"op": "aggregate", "measures": [{"column": "v", "function": "sum", "as": "sum"}]}
    answer = calculator.run(pd.DataFrame({"v": [None, None]}), {"steps": [step]})
    assert answer["tables"]["result"]["rows"] == [[None]]
    step["measures"][0]["nulls"] = "zero"
    assert calculator.run(pd.DataFrame({"v": [None]}), {"steps": [step]})["tables"]["result"]["rows"] == [[0]]
    answer = calculator.run(pd.DataFrame(columns=["id", "v"]), {"steps": [{"op": "aggregate",
        "group_by": ["id"], "measures": [{"function": "size", "as": "n"}]}]})
    assert answer["tables"]["result"] == {"columns": ["id", "n"], "rows": []}


@pytest.mark.parametrize("step", [
    {"op": "cast", "column": "missing", "type": "number"},
    {"op": "aggregate", "measures": [{"column": "v", "function": "sum", "as": "s"}]},
    {"op": "cast", "column": "v", "type": "number"},
    {"op": "derive", "as": "v", "expression": {"constant": 3}},
    {"op": "derive", "as": "x", "expression": {"op": "__import__"}},
    {"op": "limit", "n": -1},
    {"op": "cumulative", "measures": [{"column": "v", "as": "n"}]},
])
def test_invalid_steps_return_local_errors_without_partial_outputs(calculator, step):
    answer = calculator.run(pd.DataFrame({"v": ["oops"]}), {"steps": [
        {"op": "select", "columns": ["v"], "emit": "before"}, step]})
    assert answer["status"] == "invalid_request"
    assert answer["step_index"] == 1 and "tables" not in answer


def test_filter_rename_zero_denominator_and_group_sum_expression(calculator):
    frame = pd.DataFrame({"g": ["a", "a", "b"], "v": [0, 0, 10]})
    answer = calculator.run(frame, {"steps": [
        {"op": "derive", "as": "share", "expression": {"op": "divide", "left": {"column": "v"},
            "right": {"op": "sum", "column": "v", "group_by": ["g"]}}},
        {"op": "filter", "column": "g", "operator": "in", "value": ["a"]},
        {"op": "select", "columns": ["g", "share"], "rename": {"share": "fraction"}}]})
    assert answer["tables"]["result"]["rows"] == [["a", None], ["a", None]]
    assert answer["warnings"] and answer["self_check"]["confidence"] == "medium"


def test_worker_bridge_and_parent_cli_use_same_implementation(calculator, tmp_path):
    frame = pd.DataFrame({"code": ["001", "002"], "v": ["2", "10"]})
    path = tmp_path / "input.csv"
    frame.to_csv(path, index=False, encoding="utf-8")
    params = {"steps": [{"op": "cast", "column": "v", "type": "number"},
        {"op": "sort", "order_by": [{"column": "v", "direction": "desc"}]}, {"op": "limit", "n": 1}]}
    tables, metadata = algorithm_tools.calculate("table_ops", params, [
        {"record": {"evidence_id": "e", "columns": list(frame.columns)}, "rows": frame.to_dict("records")}])
    assert tables["result"]["rows"] == [["002", 10]]
    assert set(metadata["implementation_files"]) == {"analyzer.py", "table_ops.py"}
    process = subprocess.run([sys.executable, str(SKILL / "scripts/analyzer.py"), "table_ops",
        "--data", str(path), "--params", json.dumps(params)], capture_output=True, text=True, encoding="utf-8")
    assert process.returncode == 0, process.stdout + process.stderr
    assert json.loads(process.stdout)["tables"] == tables


def test_pipeline_order_and_multicolumn_grouping(calculator):
    frame = pd.DataFrame({"a": ["x", "y", "x"], "b": ["z", "z", "z"], "v": [2, 5, 10]})
    aggregate = {"op": "aggregate", "group_by": ["a", "b"], "measures": [
        {"column": "v", "function": "sum", "as": "v"}]}
    sort = {"op": "sort", "order_by": [{"column": "v", "direction": "desc"}]}
    limit = {"op": "limit", "n": 1}
    assert calculator.run(frame, {"steps": [aggregate, sort, limit]})["tables"]["result"]["rows"] == [["x", "z", 12]]
    assert calculator.run(frame, {"steps": [sort, limit, aggregate]})["tables"]["result"]["rows"] == [["x", "z", 10]]


@pytest.mark.parametrize("params", [{"max_rows": 1}, {"max_rows": "oops"}, {"max_seconds": "oops"}])
def test_execution_bounds_are_structured_errors(calculator, params):
    answer = calculator.run(pd.DataFrame({"v": [1, 2]}), {"steps": [{"op": "limit", "n": 1}], **params})
    assert answer["status"] == "invalid_request" and "tables" not in answer


def test_truncated_evidence_requires_explicit_subset_scope(calculator):
    inputs = [{"record": {"evidence_id": "e", "columns": ["v"], "limitations": ["truncated"]},
               "rows": [{"v": "3"}]}]
    params = {"steps": [{"op": "limit", "n": 1}]}
    with pytest.raises(ValueError, match="input is truncated"):
        algorithm_tools.calculate("table_ops", params, inputs)
    tables, metadata = algorithm_tools.calculate("table_ops", {**params, "input_scope": "subset"}, inputs)
    assert metadata["input_scope"] == "subset" and tables["result"]["rows"] == [["3"]]


def test_source_sql_and_existing_result_operations_agree(calculator):
    rows = [("a", 2), ("b", 5), ("a", 10), ("c", None)]
    with sqlite3.connect(":memory:") as connection:
        connection.execute("CREATE TABLE samples(label TEXT, value REAL)")
        connection.executemany("INSERT INTO samples VALUES (?,?)", rows)
        expected = connection.execute(
            "SELECT label,SUM(value) AS total FROM samples GROUP BY label "
            "ORDER BY total DESC,label ASC LIMIT 2").fetchall()
    answer = calculator.run(pd.DataFrame(rows, columns=["label", "value"]), {"steps": [
        {"op": "aggregate", "group_by": ["label"], "measures": [
            {"column": "value", "function": "sum", "as": "total"}]},
        {"op": "sort", "order_by": [{"column": "total", "direction": "desc"},
                                     {"column": "label", "direction": "asc"}]},
        {"op": "limit", "n": 2}]})
    assert answer["tables"]["result"]["rows"] == [list(row) for row in expected]


def test_original_six_algorithms_keep_working_on_validated_csv_strings(calculator):
    frame = pd.DataFrame({"day": pd.date_range("2025-01-01", periods=20).astype(str),
        "v": [str(i + 1) for i in range(20)], "driver": [str(2 * (i + 1)) for i in range(20)],
        "group": ["a", "b"] * 10, "flag": ["0"] * 19 + ["1"]})
    inputs = [{"record": {"evidence_id": "e", "columns": list(frame.columns)}, "rows": frame.to_dict("records")}]
    parameters = {
        "trend_profile": {"time_field": "day", "metric_field": "v"},
        "outlier_scan": {"metric_field": "v", "skip_flag_field": "flag"},
        "dim_breakdown": {"time_field": "day", "metric_field": "v", "dim_field": "group"},
        "dim_rank": {"time_field": "day", "metric_field": "v", "dim_fields": ["group"]},
        "formula_breakdown": {"baseline": {"a": 2, "b": 3}, "current": {"a": 4, "b": 5}, "expression": "a*b"},
        "driver_correlation": {"metric_field": "v", "driver_fields": ["driver"]},
    }
    for name, params in parameters.items():
        tables, metadata = algorithm_tools.calculate(name, params, inputs)
        assert tables and metadata["analysis_result"]["status"] in {"ok", "degenerate"}, name


def test_join_verified_evidence_preserves_keys_and_computes_without_code(calculator):
    inputs = [
        {"record": {"evidence_id": "scale", "columns": ["地区", "批次", "金额"]}, "rows": [
            {"地区": "001", "批次": "a", "金额": "12"}, {"地区": "002", "批次": "a", "金额": "8"}]},
        {"record": {"evidence_id": "counts", "columns": ["地区", "批次", "数量", "不用的列"]}, "rows": [
            {"地区": "001", "批次": "a", "数量": "3", "不用的列": "x"},
            {"地区": "002", "批次": "a", "数量": "2", "不用的列": "y"}]},
    ]
    tables, metadata = algorithm_tools.calculate("table_ops", {"input_evidence_ref": "scale", "steps": [
        {"op": "join", "input": "counts", "on": ["地区", "批次"], "columns": ["数量"], "validate": "one_to_one"},
        {"op": "cast", "column": "金额", "type": "number"},
        {"op": "cast", "column": "数量", "type": "number"},
        {"op": "derive", "as": "平均", "expression": {"op": "divide", "left": {"column": "金额"},
                                                       "right": {"column": "数量"}}}]}, inputs)
    assert tables["result"] == {"columns": ["地区", "批次", "金额", "数量", "平均"],
                                "rows": [["001", "a", 12, 3, 4], ["002", "a", 8, 2, 4]]}
    assert "code" not in metadata and inputs[0]["rows"][0]["金额"] == "12"


def test_join_nulls_cardinality_and_bounds(calculator):
    frame = pd.DataFrame({"key": ["001", None, "002"], "v": [2, 3, 4]})
    right = pd.DataFrame({"id": ["001", None], "w": [7, 99]})
    step = {"op": "join", "input": "r", "left_on": ["key"], "right_on": ["id"]}
    answer = calculator.run(frame, {"steps": [step]}, inputs={"r": right})
    assert answer["status"] == "ok", answer
    assert [r[-1] for r in answer["tables"]["result"]["rows"]] == [7, None, None]
    answer = calculator.run(frame, {"steps": [{**step, "how": "inner"}]}, inputs={"r": right})
    assert answer["tables"]["result"]["rows"] == [["001", 2, "001", 7]]
    duplicated = pd.DataFrame({"id": ["001", "001"], "w": [7, 8]})
    answer = calculator.run(frame, {"steps": [step]}, inputs={"r": duplicated})
    assert answer["status"] == "invalid_request" and "unique" in answer["error"]
    answer = calculator.run(frame, {"max_rows": 3, "steps": [{**step, "validate": "many_to_many"}]},
                            inputs={"r": duplicated})
    assert answer["status"] == "invalid_request" and "exceeding max_rows" in answer["error"]
    assert "tables" not in answer


def test_join_checks_secondary_truncation_and_input_ownership(calculator):
    inputs = [{"record": {"evidence_id": name, "columns": ["key"],
                           "limitations": ["truncated"] if name == "right" else []},
               "rows": [{"key": "001"}]} for name in ["left", "right"]]
    params = {"input_evidence_ref": "left", "steps": [{"op": "join", "input": "right", "on": ["key"]}]}
    with pytest.raises(ValueError, match="input is truncated"):
        algorithm_tools.calculate("table_ops", params, inputs)
    tables, _ = algorithm_tools.calculate("table_ops", {**params, "input_scope": "subset"}, inputs)
    assert tables["result"]["rows"] == [["001"]]
    with pytest.raises(ValueError, match="available_inputs"):
        algorithm_tools.calculate("table_ops", {**params, "input_scope": "subset",
            "steps": [{"op": "join", "input": "undeclared", "on": ["key"]}]}, inputs)


def test_melt_pivot_and_shift_compose_for_grouped_changes(calculator):
    frame = pd.DataFrame({"code": ["001", "001", "002", "002"],
                          "period": ["2025-03", "2025-01", "2025-03", "2025-01"],
                          "net": ["15", "10", "0", "0"], "gross": ["18", "12", "2", "1"]})
    answer = calculator.run(frame, {"steps": [
        {"op": "melt", "id_vars": ["code", "period"], "value_vars": ["net", "gross"],
         "var_name": "measure", "value_name": "amount", "emit": "long"},
        {"op": "cast", "column": "amount", "type": "number"},
        {"op": "shift", "group_by": ["code", "measure"], "order_by": [{"column": "period"}],
         "measures": [{"column": "amount", "as": "previous"}]},
        {"op": "derive", "as": "change", "expression": {"op": "subtract", "left": {"column": "amount"},
                                                        "right": {"column": "previous"}}},
        {"op": "derive", "as": "rate", "expression": {"op": "divide", "left": {"column": "change"},
                                                       "right": {"column": "previous"}}, "emit": "changes"},
        {"op": "pivot", "index": ["code", "period"], "column": "measure", "value": "amount", "emit": "wide"}]})
    assert answer["status"] == "ok", answer
    assert answer["tables"]["wide"]["columns"] == ["code", "period", "gross", "net"]
    assert answer["tables"]["wide"]["rows"] == [
        ["001", "2025-01", 12, 10], ["001", "2025-03", 18, 15],
        ["002", "2025-01", 1, 0], ["002", "2025-03", 2, 0]]
    changes = answer["tables"]["changes"]["rows"]
    assert next(r[-1] for r in changes if r[:3] == ["001", "2025-03", "net"]) == .5
    assert next(r[-1] for r in changes if r[:3] == ["002", "2025-03", "net"]) is None
    assert "zero denominator" in str(answer["warnings"])
    # January -> March is explicitly a previous observation; no February rows are invented.
    assert len(changes) == 8


def test_reshape_and_shift_reject_ambiguous_data_without_partial_tables(calculator):
    frame = pd.DataFrame({"id": ["001", "001"], "period": [1, 1], "v": [2, 3]})
    for step in [
        {"op": "pivot", "index": ["id"], "column": "period", "value": "v"},
        {"op": "shift", "group_by": ["id"], "order_by": [{"column": "period"}],
         "measures": [{"column": "v", "as": "previous"}]},
        {"op": "melt", "id_vars": ["id"], "value_vars": ["v"], "value_name": "id"},
    ]:
        answer = calculator.run(frame, {"steps": [{"op": "limit", "n": 2, "emit": "before"}, step]})
        assert answer["status"] == "invalid_request" and "tables" not in answer, answer


def test_formula_decomposition_reuses_existing_algorithm_with_evidence(calculator):
    q0, q1, g0, g1 = 3946, 4274, 578858.58, 663738.42
    tables, metadata = algorithm_tools.calculate("formula_breakdown", {
        "baseline": {"quantity": q0, "aov": g0 / q0}, "current": {"quantity": q1, "aov": g1 / q1},
        "expression": "quantity*aov"}, [{"record": {"evidence_id": "e"}, "rows": []}])
    terms = metadata["analysis_result"]["terms"]
    assert [t["net_share_pct"] for t in terms] == [58.35, 41.65]
    assert sum(t["effect"] for t in terms) == pytest.approx(g1 - g0)
    assert tables["terms"] and metadata["analysis_result"]["self_check"]["passed"]


def test_formula_binds_periods_and_factors_from_verified_rows(calculator):
    inputs = [{"record": {"evidence_id": "periods", "columns": ["期间", "人数", "均值"]}, "rows": [
        {"期间": "上期", "人数": "10", "均值": "2"}, {"期间": "本期", "人数": "12", "均值": "3"}]}]
    params = {"input_evidence_ref": "periods", "period_field": "期间", "baseline_period": "上期",
              "current_period": "本期", "factors": {"n": "人数", "v": "均值"}, "expression": "n*v"}
    _, metadata = algorithm_tools.calculate("formula_breakdown", params, inputs)
    assert {t["term"]: t["effect"] for t in metadata["analysis_result"]["terms"]} == {"n": 5, "v": 11}
    assert metadata["params"] == params and "baseline" not in metadata["params"]
    inputs[0]["rows"].append(inputs[0]["rows"][0])
    with pytest.raises(ValueError, match="requires one row, found 2"):
        algorithm_tools.calculate("formula_breakdown", params, inputs)
    with pytest.raises(ValueError, match="not both"):
        algorithm_tools.calculate("formula_breakdown", {**params, "baseline": {}}, inputs)
