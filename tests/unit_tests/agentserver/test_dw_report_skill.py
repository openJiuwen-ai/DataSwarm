# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Unit tests for the dw-report skill.

覆盖 SKILL.md 元信息、目录布局、图表 option、HTML 渲染、内联装配与产物门禁。
"""

from __future__ import annotations

import importlib
import json
import os
import re
import shutil
import subprocess
import sys
from decimal import Decimal
from pathlib import Path

import pandas as pd
import pytest
import yaml

SKILL_DIR = (
    Path(__file__).resolve().parents[3] / "dataswarm" / "skills" / "dw-report"
)
SCRIPTS = SKILL_DIR / "scripts"
ASSETS = SKILL_DIR / "assets"


def _parse_skill_md(path: Path) -> dict:
    text = path.read_text(encoding="utf-8")
    match = re.match(r"^---\s*\n(.*?)\n---\s*\n?(.*)", text, re.DOTALL)
    assert match, f"SKILL.md frontmatter not found in {path}"
    return yaml.safe_load(match.group(1)) or {}


@pytest.fixture
def modules(monkeypatch):
    """加载 dw-report 的脚本模块（charts / render / inline / verify）。"""
    monkeypatch.syspath_prepend(str(SCRIPTS))
    return {
        "options": importlib.import_module("charts.options"),
        "page": importlib.import_module("render.page"),
        "blocks": importlib.import_module("render.blocks"),
        "resolver": importlib.import_module("resolver"),
        "inline": importlib.import_module("inline_assets"),
        "verify": importlib.import_module("verify"),
    }


@pytest.mark.parametrize("content", ["chart", "table"])
def test_lite_shape_keeps_requested_visual_content(modules, tmp_path, content):
    section = {"id": "values", "title": "地区比较", "conclusion": "东部金额更高"}
    charts = {}
    if content == "chart":
        section["chart"] = {"type": "bar", "x": "region", "y": "amount"}
        charts = {"values": {"xAxis": {"data": ["east"]}, "yAxis": {},
                              "series": [{"type": "bar", "data": [42]}]}}
    else:
        section["table"] = {"columns": ["region", "amount"], "rows": [["east", 42]]}
    spec = {"shape": "lite", "title": "简报", "report_type": "standalone",
            "kpis": [{"label": "金额", "value": 42}], "sections": [section]}
    rendered = modules["page"].render_html(spec, charts, ASSETS)
    assert modules["page"].detect_page(spec) == "analysis"
    if content == "chart":
        path = tmp_path / "report.html"
        path.write_text(rendered, encoding="utf-8")
        assert "var CHARTS" in rendered
        assert not modules["verify"].verify_html(path, min_charts=1)
    else:
        assert "east" in rendered and "42" in rendered


@pytest.mark.parametrize("formats", [("html", "md"), ("html",), ("md",)])
def test_render_delivers_requested_formats_with_validation_receipt(tmp_path, formats):
    spec = {"title": "地区简报", "report_type": "standalone", "sections": [
        {"title": "地区金额", "conclusion": "东部金额30", "table": {
            "columns": ["地区", "金额"], "rows": [["east", 30]]}}]}
    source = tmp_path / "spec.json"
    source.write_text(json.dumps(spec, ensure_ascii=False), encoding="utf-8")
    command = [sys.executable, str(SCRIPTS / "dw_report.py"), "render", "--spec", str(source)]
    for format_name in formats:
        command += ["--" + format_name, str(tmp_path / ("report." + format_name))]
    process = subprocess.run(command, capture_output=True, text=True, encoding="utf-8", timeout=30)
    assert process.returncode == 0, process.stderr
    receipt = json.loads(process.stdout)
    assert receipt["validation"] == {"spec": "passed",
        "html": "passed" if "html" in formats else "not_requested",
        "markdown": "passed" if "md" in formats else "not_requested"}
    assert receipt["formats"] == list(formats)
    for format_name in formats:
        content = Path(receipt[format_name + "_path"]).read_text("utf-8")
        assert "east" in content and "30" in content


def test_render_rejects_declared_chart_that_did_not_resolve(tmp_path):
    source = tmp_path / "spec.json"
    source.write_text(json.dumps({"title": "Report", "report_type": "standalone", "sections": [
        {"title": "Missing chart", "conclusion": "No data", "chart": "missing-inline-chart"}]}), encoding="utf-8")
    process = subprocess.run([sys.executable, str(SCRIPTS / "dw_report.py"), "render", "--spec", str(source),
        "--html", str(tmp_path / "report.html"), "--md", str(tmp_path / "report.md")],
        capture_output=True, text=True, encoding="utf-8", timeout=30)
    assert process.returncode != 0
    assert "图表" in process.stderr
    assert not (tmp_path / "report.md").exists()


@pytest.mark.parametrize("value,expected", [
    (1234.00000001, "1,234"), ("1234.00000001", "1,234"),
    (Decimal("1234.565"), "1,234.57"), ("12.3456789%", "12.35%"),
    (-0.00000000123456, "-0.00000000123"), (-0.0, "0"),
    (9007199254740993, "9,007,199,254,740,993"),
    ("00123.456789", "00123.456789"), ("2025-01", "2025-01"),
])
def test_report_value_precision(modules, value, expected):
    from render.components import fmt_value

    assert fmt_value(value) == expected


def test_html_and_markdown_format_comparison_values_without_changing_source(modules):
    from copy import deepcopy
    from render.markdown import render_markdown

    spec = {"title": "报告", "kpis": [{"label": "金额", "value": "1234.00000001"}],
            "sections": [{"title": "对比", "compare": {
                "a": {"label": "本期", "value": 1234.00000001},
                "b": {"label": "基期", "value": 0}},
                "table": {"columns": ["金额"], "rows": [["1234.00000001"]]}}]}
    original = deepcopy(spec)
    for output in (modules["page"].render_html(spec, {}, ASSETS), render_markdown(spec)):
        assert "1234.00000001" not in output
        assert "1,234" in output
    assert spec["sections"][0]["compare"] == original["sections"][0]["compare"]
    assert spec["sections"][0]["table"] == original["sections"][0]["table"]
    assert "**基期**：0" in render_markdown(spec)


def test_attribution_cards_format_numbers_and_keep_explanatory_markup(modules):
    from render.components import banner, drivers

    section = {"banner": {"value": "1234.00000001"}, "drivers": [
        {"share": "12.3456789%", "value": "1234.00000001"},
        {"value": "**增长**来自多个渠道"}]}
    output = banner(section) + drivers(section)
    assert "1234.00000001" not in output and "1,234" in output and "12.35%" in output
    assert "<strong>增长</strong>来自多个渠道" in output


def test_chart_display_formatting_keeps_raw_data_and_custom_formatters(modules):
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is required to execute the generated report JavaScript")

    script = (ASSETS / "report.js").read_text(encoding="utf-8")
    script += "\n" + modules["page"].chart_script([{"id": "chart-test", "option": {
        "tooltip": {}, "yAxis": {"type": "value"},
        "series": [{"type": "bar", "label": {"show": True}, "data": [1234.00000001]}]}}])
    harness = """
var assert = require('node:assert/strict');
var captured;
var document = {querySelectorAll: function () { return []; }, getElementById: function () { return {}; }};
var window = {addEventListener: function () {}};
var echarts = {init: function () { return {setOption: function (option) { captured = option; }}; }};
"""
    assertions = """
assert.equal(captured.series[0].data[0], 1234.00000001);
assert.equal(captured.tooltip.valueFormatter(1234.00000001), '1,234');
assert.equal(captured.tooltip.valueFormatter('12.3456789%'), '12.35%');
assert.equal(captured.tooltip.valueFormatter([1234.00000001, 12.3456789]), '1,234, 12.35');
assert.equal(captured.yAxis.axisLabel.formatter(1234.00000001), '1,234');
assert.equal(captured.series[0].label.formatter({value: 1234.00000001}), '1,234');
assert.equal(dwReportFormatValue(-0.00000000123456), '-0.00000000123');
var custom = {tooltip: {valueFormatter: 'custom'}, yAxis: {axisLabel: {formatter: '{value}%'}},
              series: [{label: {formatter: '{b}: {c}'}}]};
dwReportFormatChartOption(custom);
assert.equal(custom.tooltip.valueFormatter, 'custom');
assert.equal(custom.yAxis.axisLabel.formatter, '{value}%');
assert.equal(custom.series[0].label.formatter, '{b}: {c}');
"""
    result = subprocess.run([node, "-e", harness + script + assertions], capture_output=True, text=True,
                            encoding="utf-8", check=False)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("shape,sections", [("answer", [{"title": "销售", "conclusion": "已取数"}]),
                                          ("lite", [{"title": "销售"}, {"title": "订单"}])])
def test_compact_report_pages_display_business_assumptions(modules, shape, sections):
    disclosure = "口径选择：营收；本次采用：支付金额；部分完成，尚未验证驱动因素"
    html = modules["page"].render_html(
        {"title": "报告", "shape": shape, "sections": sections, "limitations": [disclosure]}, {}, ASSETS)
    assert disclosure in html
    assert "口径与局限" in html


@pytest.mark.parametrize("count", [1, 2])
def test_default_report_pages_keep_tables_and_explanations(modules, count):
    spec = {"title": "营收表现", "sections": [
        {"title": f"营收数据{i}", "conclusion": "8月高于7月", "narrative": ["增长原因仍待核实"],
         "table": {"columns": ["month", "revenue"], "rows": [["2017-08", 120]]}} for i in range(count)]}
    html = modules["page"].render_html(spec, {}, ASSETS)
    assert "2017-08" in html and "120" in html and "增长原因仍待核实" in html


def test_markdown_keeps_business_content_without_html_or_technical_panels(modules):
    from render.markdown import render_markdown

    markdown = render_markdown({"title": "营收", "sections": [{"title": "月度表现", "conclusion": "增长20%",
        "sql": "SELECT amount FROM sales", "computation_method": "sum(amount)"}]})
    assert "增长20%" in markdown
    assert "<details>" not in markdown and "<summary>" not in markdown
    assert "SELECT" not in markdown and "sum(amount)" not in markdown and "指标说明" not in markdown


def test_partial_sections_show_explanation_chart_and_folded_supporting_data(modules):
    spec = {"title": "营收", "sections": [{"title": "月度表现", "conclusion": "增长20%",
        "narrative": ["原因尚待核实"], "chart": {"type": "line"},
        "supporting_tables": [{"columns": ["month", "amount"], "rows": [["2017-08", 120]]}]}]}
    option = {"xAxis": {"data": ["2017-07", "2017-08"]}, "yAxis": {},
              "series": [{"type": "line", "data": [100, 120]}]}
    html = modules["page"].render_html(spec, {"s1": option}, ASSETS)
    assert "增长20%" in html and "原因尚待核实" in html and "2017-08" in html
    assert "<summary>补充数据</summary>" in html and "chart-s1" in html


def test_computation_lineage_displays_independent_sql_and_method_without_query_execution(modules, monkeypatch):
    from provenance import section_lineage, methods_text
    from render.components import sql_details

    evidence = {"first": {"sql": "SELECT a FROM source"}, "second": {"sql": "SELECT b FROM source"},
        "computed": {"kind": "computation", "input_evidence_refs": ["first", "second"],
                     "computation": {"algorithm": "dim_breakdown", "params": {"metric_field": "amount"}}}}
    sql, methods = section_lineage(["computed"], evidence)
    assert sql.count("SELECT") == 2 and "first" in sql and "second" in sql
    html = sql_details(sql, "01", methods_text(methods))
    assert "SQL · 01" in html and "计算方法" not in html and "dim_breakdown" not in html
    monkeypatch.setattr(modules["resolver"], "_from_sql", lambda *_: pytest.fail("analysis SQL is display-only"))
    assert modules["resolver"]._chart_dataframe({"sql": sql}, {}, Path("/analysis"), "db", [], True) is None


def test_chart_view_excludes_totals_sorts_and_limits_without_mutating_evidence(modules):
    import pandas as pd

    frame = pd.DataFrame({"kind": ["TOTAL", "STATE", "STATE", "STATE"],
        "name": ["ALL", "A", "B", "C"], "delta": [100, 5, 20, -4]})
    original = frame.copy()
    view = {"filters": [{"field": "kind", "op": "in", "values": ["STATE"]}],
            "sort": {"field": "delta", "descending": True}, "limit": 2}
    result = modules["resolver"]._chart_view(frame, view)
    assert result["name"].tolist() == ["B", "A"] and frame.equals(original)
    assert modules["resolver"]._chart_view(frame, {
        "filters": [{"field": "name", "op": "not_in", "values": ["ALL"]}]
    })["delta"].tolist() == [5, 20, -4]
    with pytest.raises(ValueError, match="no rows"):
        modules["resolver"]._chart_view(frame, {"filters": [{"field": "kind", "op": "in", "values": ["missing"]}]})
    with pytest.raises(ValueError, match="column"):
        modules["resolver"]._chart_view(frame, {"sort": {"field": "missing"}})


def test_rendered_chart_and_markdown_share_selected_rows_and_hide_method(modules, evidence_report):
    from render.markdown import render_markdown

    spec, _, _ = evidence_report
    spec["sections"][0]["chart"]["data_view"] = {
        "filters": [{"field": "month", "op": "in", "values": ["2025-01"]}], "limit": 1}
    spec["sections"][0]["computation_method"] = "internal task t1 calculation"
    result = modules["resolver"].resolve(spec)
    markdown = render_markdown(result)
    assert "2025-01" in markdown and "100" in markdown
    assert "<details>" not in markdown and "internal task" not in markdown
    from render.components import sql_details

    html = sql_details("SELECT amount", "01", "internal task t1 calculation")
    assert "SELECT amount" in html and "internal task" not in html and "指标说明" not in html


@pytest.mark.parametrize("shape", ["answer", "lite"])
def test_compact_pages_do_not_drop_insights_actions_or_hypothesis(modules, shape):
    spec = {"title": "分析报告", "shape": shape, "sections": [{"title": "比较", "conclusion": "已取数"}],
            "summary": [{"text": "结论先行"}],
            "insights": [{"text": "渠道变化可能有关", "causal_language": "driver_hypothesis",
                          "alternative_checked": ["已排除头部效应"]}],
            "actions": [{"text": "复核尾部", "expected_impact": "待验证"}], "limitations": ["限定范围"]}
    html = modules["page"].render_html(spec, {}, ASSETS)
    for text in ("结论先行", "渠道变化可能有关", "假设", "已排除头部效应", "复核尾部", "待验证", "限定范围"):
        assert text in html
    markdown = importlib.import_module("render.markdown").render_markdown(spec)
    for text in ("假设", "已排除头部效应", "复核尾部", "待验证"):
        assert text in markdown


def test_frontmatter():
    meta = _parse_skill_md(SKILL_DIR / "SKILL.md")
    assert meta["name"] == "dw-report"
    assert meta["description"]
    assert meta["allowed_tools"] == ["code", "bash", "read_file", "write_file"]


def test_layout():
    assert (SKILL_DIR / "SKILL.md").is_file()
    for name in ("schema.md", "blocks.md", "quality.md", "themes.md"):
        assert (SKILL_DIR / "reference" / name).is_file()
    assert (SCRIPTS / "dw_report.py").is_file()
    assert (SCRIPTS / "charts" / "options.py").is_file()
    assert (SCRIPTS / "render" / "page.py").is_file()
    assert (ASSETS / "echarts.min.js").is_file()


def test_echarts_asset_present():
    content = (ASSETS / "echarts.min.js").read_text(encoding="utf-8")
    assert len(content) > 100_000
    assert "Apache" in content


def test_chart_options_smoke(modules):
    options = modules["options"]
    frame = pd.DataFrame(
        {
            "date": ["2025-01", "2025-02", "2025-03"],
            "category": ["A", "B", "A"],
            "revenue": [100.0, float("nan"), 300.0],
        }
    )
    line = options.chart_option(frame, options.ChartRequest(kind="line", category="date", measures=("revenue",)))
    assert line["series"][0]["data"] == [100.0, None, 300.0]
    assert line["xAxis"]["data"] == ["2025-01", "2025-02", "2025-03"]

    aggregated = frame.groupby("category")["revenue"].sum().reset_index()
    bar = options.chart_option(aggregated, options.ChartRequest(kind="bar", category="category", measures=("revenue",)))
    assert bar["series"][0]["type"] == "bar"
    pie = options.chart_option(frame, options.ChartRequest(kind="pie", category="category", measures=("revenue",)))
    assert pie["series"][0]["type"] == "pie"


def test_json_safe_converts_numpy_and_pandas(modules):
    options = modules["options"]
    payload = {
        "kpis": {"total": 6640000, "growth": 21.5, "ok": True},
        "matrix": [[1, 2], [3, 4]],
        "na": float("nan"),
        "nat": pd.NaT,
        "na_value": pd.NA,
    }
    cleaned = options.json_safe(payload)
    assert cleaned["na"] is None and cleaned["nat"] is None
    assert cleaned["na_value"] is None
    json.dumps(cleaned, ensure_ascii=False)


def test_inline_echarts_assembly(modules, tmp_path):
    html = tmp_path / "report.html"
    html.write_text(
        '<!DOCTYPE html><html><head><script src="__ECHARTS__"></script></head><body><h1>t</h1></body></html>',
        encoding="utf-8",
    )
    code = modules["inline"].inline_echarts(html, ASSETS / "echarts.min.js")
    assert code == 0
    output = html.read_text(encoding="utf-8")
    assert "__ECHARTS__" not in output
    assert "Apache" in output
    assert 'src="https://' not in output


def test_render_html(modules):
    page = modules["page"]
    spec = {
        "title": "2025 Q2 经营分析",
        "subtitle": "分渠道销售",
        "summary": ["线上增速高于线下"],
        "kpis": [{"label": "总销售额", "value": "6,640,000", "tone": "up"}],
        "sections": [
            {
                "title": "月度趋势",
                "conclusion": "逐月攀升",
                "narrative": ["整体 200 万→243 万。"],
                "sql": "SELECT month, SUM(sales) FROM orders GROUP BY month",
            }
        ],
        "insights": ["线上占比 61%"],
        "actions": [{"text": "线上资源倾斜", "expected_impact": "预计 +3%"}],
    }
    chart = {"series": [{"type": "line", "data": [2000000, 2210000, 2430000]}]}
    html = page.render_html(spec, {"s1": chart}, ASSETS)
    assert "__ECHARTS__" in html
    assert "echarts.init" in html and "chart-s1" in html
    assert "6,640,000" in html
    assert "SQL · 01" in html and "逐月攀升" in html


def test_summary_string_renders_as_single_item(modules):
    """summary 传字符串时按单条渲染（回归：逐字符拆条导致结论摘要只剩首字）。"""
    page = modules["page"]
    markdown = importlib.import_module("render.markdown")
    spec = {
        "title": "延迟率归因",
        "summary": "2 月延迟率显著低于上半年其他月份",
        "insights": ["延迟率口径：Delivery_Status='Late' 订单数 / 订单总数"],
        "sections": [{"title": "月度趋势", "conclusion": "2 月最低"}],
    }

    html = page.render_html(spec, {}, ASSETS)
    assert "<li>2 月延迟率显著低于上半年其他月份</li>" in html
    assert "<li>2</li>" not in html

    md = markdown.render_markdown(spec)
    assert "- 2 月延迟率显著低于上半年其他月份" in md


def test_spec_type_drift_is_tolerated(modules):
    """模型生成的 spec 类型漂移：单值按一条处理，不逐字符/逐 key 拆解。"""
    page = modules["page"]
    components = importlib.import_module("render.components")
    blocks = modules["blocks"]

    # kpis 传单对象而非数组
    html = page.render_html(
        {
            "title": "t",
            "kpis": {"label": "GMV", "value": 100},
            "insights": ["x"],
            "sections": [{"title": "a", "conclusion": "b"}],
        },
        {},
        ASSETS,
    )
    assert "GMV" in html

    # sections 传单对象而非数组
    html = page.render_html({"title": "t", "sections": {"title": "唯一一节", "conclusion": "唯一结论"}}, {}, ASSETS)
    assert "唯一结论" in html

    # compare.items / table.columns / table.rows 传字符串
    section_html, _ = blocks.render_section(
        {
            "title": "对比",
            "conclusion": "x",
            "compare": {"a": {"label": "10 月", "items": "唯一一条"}, "b": {"label": "11 月"}},
        },
        1,
        None,
    )
    assert "<li>唯一一条</li>" in section_html
    assert "<li>唯</li>" not in section_html

    table_html = components.table_html({"columns": "月份", "rows": ["2025-01"], "max_rows": "abc"})
    assert "月份" in table_html and "2025-01" in table_html


def test_spec_drift_is_reported(modules):
    """容忍不是静默的：类型漂移必须留下告警。"""
    normalize = importlib.import_module("render.normalize")
    warnings: list[str] = []
    normalize.normalize_spec(
        {"summary": "一句话总结", "sections": {"title": "唯一一节", "conclusion": "x"}},
        warnings,
    )
    assert any("summary" in item for item in warnings)
    assert any("sections" in item for item in warnings)


def test_validate_rejects_non_text_list_fields(modules):
    """无法兼容的类型在 validate 阶段大声失败。"""
    schema = importlib.import_module("plan_schema")
    errors = schema.validate(
        {
            "title": "t",
            "sections": [{"title": "a", "conclusion": "b"}],
            "summary": 123,
        }
    )
    assert any("summary" in error for error in errors)


def test_render_section_without_chart_leaves_no_empty_figure(modules):
    """无图表数据的章节不输出空 figure（.chart > div 有固定高度）。"""
    blocks = modules["blocks"]
    html, chart_item = blocks.render_section(
        {
            "title": "11 月较 10 月",
            "conclusion": "增加 12.00 USD",
            "compare": {"a": {"label": "10 月"}, "b": {"label": "11 月"}},
        },
        5,
        None,
    )
    assert chart_item is None
    assert 'class="chart' not in html
    assert "compare-head" in html


def test_verify_rejects_external(modules, tmp_path):
    verify = modules["verify"]
    path = tmp_path / "bad.html"
    path.write_text(
        '<!DOCTYPE html><html><body><script src="https://cdn.example.com/x.js"></script></body></html>',
        encoding="utf-8",
    )
    errors = verify.verify_html(path, min_charts=0)
    assert any("外链" in error for error in errors)


def test_block_detection(modules):
    detect = modules["blocks"].detect_block
    assert detect({"alternative_checked": ["促销：排除"]}) == "attribution"
    assert detect({"compare": {"a": {}, "b": {}}}) == "compare"
    assert detect({"chart": {"baseOption": {"series": [{"type": "line"}]}}}) == "trend"
    assert detect({"chart": {"baseOption": {"series": [{"type": "bar"}]}}}) == "chart"


def test_resolve_persists_evidence_inputs(modules, tmp_path):
    """证据模式渲染后，spec 与门禁结果回写 analysis 目录供重判。"""
    resolver = modules["resolver"]
    (tmp_path / "c1.csv").write_text("month,gmv\n2025-01,100\n", encoding="utf-8")
    manifest = {
        "analysis_id": "a1",
        "protocol_version": 1, "intent": {"goals": ["revenue"]},
        "tasks": {"c1": {"spec": {"task_id": "c1", "goal_ids": ["g1"], "required": True},
                         "status": "succeeded", "result": {"evidence_id": "ev-c1-1"}}},
        "evidence": [
            {
                "evidence_id": "ev-c1-1",
                "component_id": "c1",
                "artifact": "c1.csv",
                "quality": {"status": "pass"},
                "checks": [],
                "truncated": False,
            }
        ],
    }
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    spec = {
        "analysis_id": "a1",
        "manifest_path": str(manifest_path),
        "title": "t",
        "sections": [
            {
                "title": "月度 GMV",
                "conclusion": "100",
                "evidence_refs": ["ev-c1-1"],
                "data_evidence_ref": "ev-c1-1",
                "chart": {"type": "line", "x": "month", "y": "gmv"},
            }
        ],
    }

    resolved = resolver.resolve(spec)

    assert resolved["report_gate"]["ok"] is True
    saved = json.loads((tmp_path / "report_spec.json").read_text(encoding="utf-8"))
    assert saved["analysis_id"] == "a1"
    saved_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert saved_manifest["report_gate"]["ok"] is True


@pytest.mark.parametrize("mode", ["open", "closed"])
def test_report_gate_failure_is_fatal_without_strict_flag(modules, tmp_path, mode):
    path = tmp_path / "manifest.json"
    path.write_text(
        json.dumps({"analysis_id": "a1", "protocol_version": 1, "intent": {"goals": ["revenue"]}, "tasks": {}, "evidence": []}),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="证据|report_gate"):
        modules["resolver"].resolve(
            {
                "analysis_id": "a1",
                "manifest_path": str(path),
                "title": "t",
                "sections": [{"title": "t", "conclusion": "123", "evidence_refs": ["missing"]}],
            }
        )


def test_session_analysis_cannot_omit_manifest_to_bypass_evidence(modules, monkeypatch, tmp_path):
    import hashlib

    monkeypatch.setenv("JIUWENSWARM_SESSION_ID", "session-one")
    monkeypatch.setenv("JIUWENSWARM_WORKSPACE_ID", "workspace-one")
    monkeypatch.setenv("JIUWENSWARM_ARTIFACT_DIR", str(tmp_path))
    path = tmp_path / "a1" / "manifest.json"
    path.parent.mkdir()
    path.write_text(
        json.dumps(
            {
                "analysis_id": "a1",
                "workspace_id": "workspace-one",
                "session_id": "session-one",
                "protocol_version": 1, "intent": {"goals": ["revenue"]}, "tasks": {},
                "evidence": [],
            }
        ),
        encoding="utf-8",
    )
    pointer = tmp_path / "by-session" / (hashlib.sha256(b"session-one").hexdigest() + ".json")
    pointer.parent.mkdir()
    pointer.write_text(json.dumps({"manifest_path": str(path)}), encoding="utf-8")
    with pytest.raises(ValueError, match="report_gate"):
        modules["resolver"].resolve({"title": "t", "sections": [{"title": "t", "conclusion": "123"}]})


def test_standalone_report_is_not_bound_to_session_analysis(modules, monkeypatch, tmp_path):
    import hashlib

    monkeypatch.setenv("JIUWENSWARM_SESSION_ID", "session-one")
    monkeypatch.setenv("JIUWENSWARM_ARTIFACT_DIR", str(tmp_path))
    pointer = tmp_path / "by-session" / (hashlib.sha256(b"session-one").hexdigest() + ".json")
    pointer.parent.mkdir()
    pointer.write_text(json.dumps({"manifest_path": str(tmp_path / "missing" / "manifest.json")}), encoding="utf-8")
    spec = {
        "report_type": "standalone",
        "title": "Inline report",
        "sections": [
            {
                "title": "Trend",
                "conclusion": "Inline data",
                "chart": {
                    "baseOption": {
                        "xAxis": {"type": "category", "data": ["A"]},
                        "yAxis": {},
                        "series": [{"type": "bar", "data": [1]}],
                    }
                },
            }
        ],
    }
    resolved = modules["resolver"].resolve(spec, persist=False)
    assert "analysis_id" not in resolved
    html = tmp_path / "standalone.html"
    html.write_text(modules["page"].render_html(resolved, resolved["_charts"], ASSETS), encoding="utf-8")
    modules["inline"].inline_echarts(html, ASSETS / "echarts.min.js")
    assert modules["verify"].verify_html(html, min_charts=1) == []


@pytest.mark.parametrize(
    "extra",
    [
        {"analysis_id": "a1"},
        {"manifest_path": "manifest.json"},
        {"mode": "closed"},
        {"mode": "open"},
        {"report_gate": {}},
        {"sections": [{"title": "T", "conclusion": "C", "evidence_refs": ["ev1"]}]},
        {"kpis": [{"label": "K", "data_evidence_ref": "ev1"}]},
    ],
)
def test_standalone_report_rejects_evidence_fields(modules, extra):
    from plan_schema import validate

    spec = {"report_type": "standalone", "title": "Invalid", "sections": [{"title": "T", "conclusion": "C"}], **extra}
    assert any("standalone" in error for error in validate(spec))
    with pytest.raises(ValueError, match="standalone"):
        modules["resolver"].resolve(spec, persist=False)


def test_standalone_sql_report_in_analysis_session(modules, monkeypatch, tmp_path):
    import hashlib

    monkeypatch.setenv("JIUWENSWARM_SESSION_ID", "session-one")
    monkeypatch.setenv("JIUWENSWARM_ARTIFACT_DIR", str(tmp_path))
    pointer = tmp_path / "by-session" / (hashlib.sha256(b"session-one").hexdigest() + ".json")
    pointer.parent.mkdir()
    pointer.write_text("invalid pointer is never consulted", encoding="utf-8")
    calls = []

    def query(db, sql):
        calls.append((db, sql))
        return pd.DataFrame({"month": ["2026-10"], "amount": [100]})

    monkeypatch.setattr(modules["resolver"], "_from_sql", query)
    result = modules["resolver"].resolve(
        {
            "report_type": "standalone",
            "title": "SQL report",
            "sections": [
                {
                    "title": "Revenue",
                    "conclusion": "100",
                    "sql": "SELECT month, amount FROM orders",
                    "chart": {"type": "bar", "x": "month", "y": "amount"},
                }
            ],
        },
        db="sqlite://report",
        persist=False,
    )
    assert calls == [("sqlite://report", "SELECT month, amount FROM orders")]
    assert result["_charts"]
    assert "analysis_id" not in result
    html = tmp_path / "sql-report.html"
    html.write_text(modules["page"].render_html(result, result["_charts"], ASSETS), encoding="utf-8")
    modules["inline"].inline_echarts(html, ASSETS / "echarts.min.js")
    assert modules["verify"].verify_html(html) == []


@pytest.mark.parametrize(
    "pointer,manifest,expected",
    [
        ({}, None, "pointer is missing manifest_path"),
        ({"manifest_path": "manifest.json"}, {"analysis_id": ""}, "manifest is missing analysis_id"),
    ],
)
def test_corrupt_session_binding_returns_structured_value_error(
    modules, monkeypatch, tmp_path, pointer, manifest, expected
):
    import hashlib

    monkeypatch.setenv("JIUWENSWARM_SESSION_ID", "session-one")
    monkeypatch.setenv("JIUWENSWARM_ARTIFACT_DIR", str(tmp_path))
    pointer_path = tmp_path / "by-session" / (hashlib.sha256(b"session-one").hexdigest() + ".json")
    pointer_path.parent.mkdir()
    if "manifest_path" in pointer:
        pointer = {"manifest_path": str(tmp_path / "manifest.json")}
    pointer_path.write_text(json.dumps(pointer), encoding="utf-8")
    if manifest is not None:
        path = tmp_path / "manifest.json"
        path.write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(ValueError, match=expected):
        modules["resolver"].resolve({"title": "t", "sections": [{"title": "s", "conclusion": "c"}]}, persist=False)
    spec_path = tmp_path / "spec.json"
    spec_path.write_text(json.dumps({"title": "t", "sections": [{"title": "s", "conclusion": "c"}]}), encoding="utf-8")
    result = subprocess.run(
        [
            sys.executable,
            str(SCRIPTS / "dw_report.py"),
            "render",
            "--spec",
            str(spec_path),
            "--html",
            str(tmp_path / "report.html"),
        ],
        env=os.environ.copy(),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )
    assert result.returncode == 1
    assert expected in result.stderr
    assert "Traceback" not in result.stderr


def test_session_verify_rejects_unmarked_html(modules, monkeypatch, tmp_path):
    import hashlib

    monkeypatch.setenv("JIUWENSWARM_SESSION_ID", "session-one")
    monkeypatch.setenv("JIUWENSWARM_ARTIFACT_DIR", str(tmp_path))
    pointer = tmp_path / "by-session" / (hashlib.sha256(b"session-one").hexdigest() + ".json")
    pointer.parent.mkdir()
    pointer.write_text("{}", encoding="utf-8")
    html = tmp_path / "unmarked.html"
    html.write_text(
        "<!DOCTYPE html><html><head></head><body>"
        '<!-- <meta name="dw-report-type" content="standalone"> -->'
        "</body></html>",
        encoding="utf-8",
    )
    assert any("缺少证据门禁" in error for error in modules["verify"].verify_html(html, min_charts=0))


def test_analysis_report_verify_rechecks_csv_and_gate(modules, tmp_path):
    path = tmp_path / "manifest.json"
    manifest = {
        "analysis_id": "a1",
        "protocol_version": 1, "intent": {"goals": ["revenue"]},
        "tasks": {"c1": {"spec": {"task_id": "c1", "goal_ids": ["g1"], "required": True},
                         "status": "succeeded", "result": {"evidence_id": "ev1"}}},
        "evidence": [{"evidence_id": "ev1", "component_id": "c1", "artifact": "c1.csv", "quality": {"status": "pass"}}],
    }
    path.write_text(json.dumps(manifest), encoding="utf-8")
    csv = tmp_path / "c1.csv"
    csv.write_text("region,amount\neast,100\n", encoding="utf-8")
    manifest["evidence"][0]["artifact_hash"] = modules["resolver"]._sha256(csv)
    path.write_text(json.dumps(manifest), encoding="utf-8")
    spec = {
        "analysis_id": "a1",
        "manifest_path": str(path),
        "title": "t",
        "sections": [
            {
                "title": "t",
                "conclusion": "100",
                "evidence_refs": ["ev1"],
                "data_evidence_ref": "ev1",
                "chart": {"type": "bar", "x": "region", "y": "amount"},
            }
        ],
    }
    resolved = modules["resolver"].resolve(spec)
    html = tmp_path / "report.html"
    html.write_text(modules["page"].render_html(resolved, resolved["_charts"], ASSETS), encoding="utf-8")
    modules["inline"].inline_echarts(html, ASSETS / "echarts.min.js")
    assert not modules["verify"].verify_html(html, min_charts=0)
    csv.write_text("amount\n999\n", encoding="utf-8")
    assert any("证据" in error for error in modules["verify"].verify_html(html, min_charts=0))


@pytest.mark.parametrize("layout", ["dev", "runtime"])
def test_report_entry_imports_shared_paths_in_fresh_process(tmp_path, layout):
    scripts = SCRIPTS
    if layout == "runtime":
        import shutil

        skills = tmp_path / "agent/workspace/skills"
        shutil.copytree(SKILL_DIR, skills / "dw-report", ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copytree(
            SKILL_DIR.parent / "_dw_common", skills / "_dw_common", ignore=shutil.ignore_patterns("__pycache__")
        )
        scripts = skills / "dw-report/scripts"
    env = os.environ.copy()
    env.pop("PYTHONPATH", None)
    env.update(JIUWENSWARM_SESSION_ID="entry-smoke", JIUWENSWARM_ARTIFACT_DIR=str(tmp_path / "artifacts"))
    html = tmp_path / "plain.html"
    html.write_text("<!DOCTYPE html><html><body></body></html>", encoding="utf-8")
    code = (
        "import dw_report; from pathlib import Path; "
        "assert dw_report.resolve({'title':'smoke','sections':[]},persist=False)['_warnings']==[]; "
        "assert dw_report.verify_html(Path(__import__('sys').argv[1]),min_charts=0)==[]"
    )
    result = subprocess.run(
        [sys.executable, "-c", code, str(html)],
        cwd=scripts,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("owner", ["same", "other-session", "other-workspace"])
def test_report_can_select_earlier_owned_analysis(modules, monkeypatch, tmp_path, owner):
    import hashlib

    monkeypatch.setenv("JIUWENSWARM_SESSION_ID", "session-one")
    monkeypatch.setenv("JIUWENSWARM_WORKSPACE_ID", "workspace-one")
    monkeypatch.setenv("JIUWENSWARM_ARTIFACT_DIR", str(tmp_path))
    paths = {}
    for aid in ("a", "b"):
        folder = tmp_path / aid
        folder.mkdir()
        (folder / "data.csv").write_text("region,amount\neast,100\n", encoding="utf-8")
        manifest = {
            "analysis_id": aid,
            "workspace_id": "workspace-one",
            "session_id": "session-one",
            "protocol_version": 1, "intent": {"goals": ["revenue"]},
            "tasks": {"c1": {"spec": {"task_id": "c1", "goal_ids": ["g1"], "required": True},
                             "status": "succeeded", "result": {"evidence_id": "ev1"}}},
            "evidence": [
                {
                    "evidence_id": "ev1",
                    "component_id": "c1",
                    "artifact": "data.csv",
                    "quality": {"status": "pass"},
                    "artifact_hash": modules["resolver"]._sha256(folder / "data.csv"),
                }
            ],
        }
        if aid == "a" and owner != "same":
            manifest["session_id" if owner == "other-session" else "workspace_id"] = "other"
        paths[aid] = folder / "manifest.json"
        paths[aid].write_text(json.dumps(manifest), encoding="utf-8")
    pointer = tmp_path / "by-session" / (hashlib.sha256(b"session-one").hexdigest() + ".json")
    pointer.parent.mkdir()
    pointer.write_text(json.dumps({"manifest_path": str(paths["b"])}), encoding="utf-8")
    spec = {
        "analysis_id": "a",
        "manifest_path": str(paths["a"]),
        "title": "Earlier report",
        "sections": [
            {
                "title": "Revenue",
                "conclusion": "100",
                "evidence_refs": ["ev1"],
                "data_evidence_ref": "ev1",
                "chart": {"type": "bar", "x": "region", "y": "amount"},
            }
        ],
    }
    if owner != "same":
        with pytest.raises(ValueError, match="another session|another workspace"):
            modules["resolver"].resolve(spec)
    else:
        result = modules["resolver"].resolve(spec)
        assert result["analysis_id"] == "a"
        assert result["report_gate"]["ok"]
        html = tmp_path / "old-report.html"
        html.write_text(modules["page"].render_html(result, result["_charts"], ASSETS), encoding="utf-8")
        modules["inline"].inline_echarts(html, ASSETS / "echarts.min.js")
        assert modules["verify"].verify_html(html, min_charts=0) == []
        latest = modules["resolver"].resolve({"title": "Latest report", "sections": spec["sections"]})
        assert latest["analysis_id"] == "b"


@pytest.fixture
def evidence_report(modules, monkeypatch, tmp_path):
    monkeypatch.delenv("JIUWENSWARM_SESSION_ID", raising=False)
    monkeypatch.delenv("JIUWENSWARM_WORKSPACE_ID", raising=False)
    csv = tmp_path / "result.csv"
    csv.write_text("month,amount\n2025-01,100\n", encoding="utf-8")
    manifest = {
        "analysis_id": "a1",
        "session_id": "test-session",
        "workspace_id": "test-workspace",
        "protocol_version": 1, "intent": {"goals": ["revenue"]},
        "tasks": {"c_total": {"spec": {"task_id": "c_total", "goal_ids": ["g1"], "required": True},
                              "status": "succeeded", "result": {"evidence_id": "ev-c_total-1"}}},
        "evidence": [
            {
                "evidence_id": "ev-c_total-1",
                "component_id": "c_total",
                "artifact": "result.csv",
                "artifact_hash": modules["resolver"]._sha256(csv),
                "quality": {"status": "pass"},
            }
        ],
    }
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps(manifest), encoding="utf-8")
    spec = {
        "title": "Report",
        "analysis_id": "a1",
        "manifest_path": str(path),
        "sections": [
            {
                "title": "Revenue",
                "conclusion": "100",
                "evidence_refs": ["ev-c-total-1"],
                "data_evidence_ref": "ev-c_total-1",
                "chart": {"type": "bar", "x": "month", "y": "amount"},
            }
        ],
        "summary": [{"text": "100", "evidence_refs": ["ev-c-total-1"]}],
    }
    return spec, manifest, path


@pytest.mark.parametrize("status", ["completed", "partial"])
@pytest.mark.parametrize("format_name", ["html", "md"])
def test_analysis_render_rejects_missing_chart_in_each_format(evidence_report, status, format_name):
    spec, _, path = evidence_report
    spec["status"] = status
    spec["sections"][0].pop("chart")
    source = path.parent / "input.json"
    source.write_text(json.dumps(spec), encoding="utf-8")
    output = path.parent / ("report." + format_name)
    result = subprocess.run(
        [
            sys.executable,
            str(SCRIPTS / "dw_report.py"),
            "render",
            "--spec",
            str(source),
            "--" + format_name,
            str(output),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )
    assert result.returncode != 0 and "至少需要1张" in result.stderr
    assert not output.exists()


def test_analysis_verify_rejects_removed_chart_even_with_zero_explicit_minimum(modules, evidence_report):
    spec, _, path = evidence_report
    resolved = modules["resolver"].resolve(spec)
    output = path.parent / "report.html"
    output.write_text(modules["page"].render_html(resolved, {}, ASSETS), encoding="utf-8")
    modules["inline"].inline_echarts(output, ASSETS / "echarts.min.js")
    assert any("图表" in error for error in modules["verify"].verify_html(output, min_charts=0))


def test_numeric_binding_fills_html_markdown_and_saved_report(modules, evidence_report):
    from render.markdown import render_markdown

    spec, _, manifest_path = evidence_report
    section = spec["sections"][0]
    section["conclusion"] = "金额{{amount}}，占比{{share}}。"
    section["numeric_facts"] = {
        "amount": {"inputs": {"n": {"column": "amount", "row": {"month": "2025-01"}}},
                   "expression": "n", "digits": 0},
        "share": {"inputs": {"n": {"column": "amount", "row": {"month": "2025-01"}}},
                  "expression": "n / (n + n)", "format": "percent", "digits": 1}}
    spec["kpis"] = [{"label": "金额", "value": 999, "value_column": "amount",
                     "evidence_refs": ["ev-c_total-1"], "row": {"month": "2025-01"}}]
    resolved = modules["resolver"].resolve(spec)
    assert resolved["kpis"][0]["value"] == "100"
    for rendered in (modules["page"].render_html(resolved, resolved["_charts"], ASSETS),
                     render_markdown(resolved)):
        assert "金额100，占比50.0%。" in rendered
        assert "{{" not in rendered
    saved = json.loads((manifest_path.parent / "report_spec.json").read_text("utf-8"))
    assert saved["sections"][0]["conclusion"] == "金额100，占比50.0%。"
    assert saved["kpis"][0]["value"] == "100"
    assert modules["resolver"].resolve(saved, persist=False)["report_gate"]["ok"]
    html_path = manifest_path.parent / "report.html"
    html_path.write_text(modules["page"].render_html(resolved, resolved["_charts"], ASSETS), encoding="utf-8")
    modules["inline"].inline_echarts(html_path, ASSETS / "echarts.min.js")
    assert modules["verify"].verify_html(html_path, min_charts=1) == []


def test_numeric_failure_partial_report_still_renders(modules, evidence_report, monkeypatch):
    from contextlib import contextmanager
    from copy import deepcopy
    from dataswarm.knowledge.engine.analysis import report_recovery, task_store
    from render.markdown import render_markdown

    spec, manifest, path = evidence_report
    # Use the same complete artifact record in the service and exported snapshot.
    manifest["tasks"]["c_total"]["result"] = {
        **manifest["evidence"][0], "quality": "usable",
        "artifact": str(path.parent / "result.csv")}
    manifest["events"] = []
    monkeypatch.setattr(task_store, "get", lambda _: deepcopy(manifest))
    monkeypatch.setattr("jiuwenswarm.common.utils.get_user_workspace_dir", lambda: str(path.parent))
    # The service owns the evidence root; this test supplies its local fixture root.
    from dataswarm.knowledge.engine.analysis import report_numbers

    original_check = report_numbers.check_numbers
    monkeypatch.setattr(report_numbers, "check_numbers", lambda value, state, evidence_root=None:
                        original_check(value, state, path.parent))

    @contextmanager
    def mutate(_):
        yield manifest

    monkeypatch.setattr(task_store, "mutate", mutate)
    spec["sections"][0].update(conclusion="占比{{share}}。", numeric_facts={
        "share": {"inputs": {"n": {"column": "amount"}}, "expression": "n / 0", "format": "percent"}})
    spec["sections"].append(
        {
            "title": "保留",
            "conclusion": "有据结论",
            "evidence_refs": ["ev-c_total-1"],
            "chart": {"type": "bar", "x": "month", "y": "amount"},
        }
    )
    for _ in range(3):
        prepared = report_recovery.prepare("a1", spec)
    assert prepared["ok"]
    path.write_text(json.dumps(manifest), encoding="utf-8")
    resolved = modules["resolver"].resolve(prepared["spec"])
    assert resolved["status"] == "partial"
    html = modules["page"].render_html(resolved, resolved["_charts"], ASSETS)
    markdown = render_markdown(resolved)
    assert "有据结论" in html and "有据结论" in markdown
    assert "待核验" in html and "分母为零" in markdown
    html_path = path.parent / "partial.html"
    html_path.write_text(html, encoding="utf-8")
    modules["inline"].inline_echarts(html_path, ASSETS / "echarts.min.js")
    assert modules["verify"].verify_html(html_path, min_charts=0) == []


def test_chart_selects_unique_evidence_by_columns_and_persists_choice(modules, tmp_path):
    (tmp_path / "totals.csv").write_text("total\n200\n", encoding="utf-8")
    (tmp_path / "monthly.csv").write_text("month,amount\n2025-01,100\n", encoding="utf-8")
    evidence = {"total": {"artifact": "totals.csv"}, "monthly": {"artifact": "monthly.csv"}}
    section = {"evidence_refs": ["total", "monthly"],
               "chart": {"type": "bar", "x": "month", "y": "amount"}}
    frame = modules["resolver"]._chart_dataframe(section, evidence, tmp_path, None, [], True)
    assert frame["amount"].tolist() == [100]
    assert section["data_evidence_ref"] == "monthly"
    evidence["other"] = {"artifact": "monthly.csv"}
    section.pop("data_evidence_ref")
    section["evidence_refs"].append("other")
    with pytest.raises(ValueError, match="data_evidence_ref"):
        modules["resolver"]._chart_dataframe(section, evidence, tmp_path, None, [], True)
    section["data_evidence_ref"] = "other"
    assert modules["resolver"]._chart_dataframe(section, evidence, tmp_path, None, [], True).equals(frame)


def test_chart_does_not_select_unreferenced_evidence_or_replace_explicit_choice(modules, tmp_path):
    (tmp_path / "total.csv").write_text("total\n200\n", encoding="utf-8")
    (tmp_path / "monthly.csv").write_text("month,amount\n2025-01,100\n", encoding="utf-8")
    evidence = {"a": {"artifact": "total.csv"}, "b": {"artifact": "total.csv"},
                "hidden": {"artifact": "monthly.csv"}}
    section = {"evidence_refs": ["a", "b"], "chart": {"x": "month", "y": "amount"}}
    with pytest.raises(ValueError, match="data_evidence_ref"):
        modules["resolver"]._chart_dataframe(section, evidence, tmp_path, None, [], True)
    section["data_evidence_ref"] = "a"
    with pytest.raises(ValueError, match="图表列"):
        modules["resolver"]._chart_dataframe(section, evidence, tmp_path, None, [], True)


def test_reference_typo_validate_render_and_audit_replay(modules, evidence_report):
    import copy

    from plan_schema import validate

    spec, _manifest, path = evidence_report
    original = copy.deepcopy(spec)
    assert validate(spec) == []
    resolved = modules["resolver"].resolve(spec)
    assert spec == original
    assert resolved["_charts"]["s1"]
    assert resolved["report_gate"]["ok"]
    saved = json.loads((path.parent / "report_spec.json").read_text(encoding="utf-8"))
    assert saved["sections"][0]["evidence_refs"] == ["ev-c_total-1"]
    assert saved["sections"][0]["data_evidence_ref"] == "ev-c_total-1"
    assert len(saved["reference_normalizations"]) == 2
    assert "_charts" not in saved
    assert modules["resolver"].resolve(saved)["report_gate"]["ok"]


def test_single_report_objects_use_same_normalization_in_validation_and_render(modules, evidence_report):
    from plan_schema import validate

    spec, _, _ = evidence_report
    spec["sections"] = spec["sections"][0]
    spec["sections"]["evidence_refs"] = spec["sections"]["evidence_refs"][0]
    assert validate(spec) == []
    resolved = modules["resolver"].resolve(spec, persist=False)
    assert resolved["report_gate"]["ok"] and resolved["_charts"]["s1"]


def test_missing_published_units_do_not_create_empty_disclosure(modules, evidence_report):
    spec, _, _ = evidence_report
    resolved = modules["resolver"].resolve(spec, persist=False)
    assert "指标单位以已发布定义为准：" not in resolved["limitations"]


def test_report_auto_discloses_source_limitations_and_unchecked_hypothesis(modules, evidence_report):
    spec, manifest, path = evidence_report
    task = next(iter(manifest["tasks"].values()))
    task["result"]["limitations"] = ["source_sample_truncated"]
    manifest["context"] = {"packs": {"metrics_candidates": [{"metric_key": "unrelated", "unit": "USD"}]}}
    path.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    spec["limitations"] = "解释尚未验证"
    spec["insights"] = [{"text": "可能与结构变化有关", "causal_language": "driver_hypothesis",
                         "evidence_refs": spec["sections"][0]["evidence_refs"]}]
    resolved = modules["resolver"].resolve(spec, persist=False)
    assert resolved["report_gate"]["ok"]
    assert "source_sample_truncated" in resolved["limitations"]
    assert "解释尚未验证" in resolved["limitations"]
    assert any("替代解释" in item for item in resolved["limitations"])
    assert not any("单位以已发布" in item for item in resolved["limitations"])


@pytest.mark.parametrize(
    "item",
    [
        "text",
        {"text": 123, "evidence_refs": ["ev-c_total-1"]},
        {"text": " ", "evidence_refs": ["ev-c_total-1"]},
        {"text": "valid", "evidence_refs": [""]},
    ],
)
def test_validate_session_binding_rejects_bad_text_shapes(modules, evidence_report, monkeypatch, item):
    import hashlib

    from plan_schema import validate

    spec, _manifest, path = evidence_report
    pointer = path.parent / "by-session" / (hashlib.sha256(b"test-session").hexdigest() + ".json")
    pointer.parent.mkdir()
    pointer.write_text(json.dumps({"manifest_path": str(path)}), encoding="utf-8")
    monkeypatch.setenv("JIUWENSWARM_SESSION_ID", "test-session")
    monkeypatch.setenv("JIUWENSWARM_WORKSPACE_ID", "test-workspace")
    monkeypatch.setenv("JIUWENSWARM_ARTIFACT_DIR", str(path.parent))
    del spec["analysis_id"], spec["manifest_path"]
    spec["summary"] = [item]
    assert any("summary[0]" in error for error in validate(spec))
    with pytest.raises(ValueError, match=r"summary\[0\]"):
        modules["resolver"].resolve(spec)
    spec.pop("summary")
    assert validate(spec) == []


def test_renderer_returns_actionable_dynamic_gate_failure(modules, evidence_report):
    from plan_schema import validate

    spec, manifest, path = evidence_report
    manifest["tasks"]["c_total"]["status"] = "planned"
    path.write_text(json.dumps(manifest), encoding="utf-8")
    assert validate(spec) == []  # structural validation is not a dynamic gate
    with pytest.raises(ValueError, match="planned") as error:
        modules["resolver"].resolve(spec)
    assert "available_evidence" in str(error.value)
    assert "normalized_refs" in str(error.value)


@pytest.mark.parametrize("binding", ["analysis", "mode", "manifest", "identity", "refs"])
def test_explicit_analysis_intent_requires_manifest(modules, monkeypatch, binding):
    from plan_schema import validate

    monkeypatch.delenv("JIUWENSWARM_SESSION_ID", raising=False)
    spec = {"title": "t", "sections": [{"title": "s", "conclusion": "c"}]}
    extras = {
        "analysis": {"report_type": "analysis"},
        "mode": {"mode": "closed"},
        "manifest": {"manifest_path": "missing-manifest.json"},
        "identity": {"analysis_id": "a"},
        "refs": {"summary": [{"text": "t", "evidence_refs": ["ev1"]}]},
    }
    spec.update(extras[binding])
    assert validate(spec)


def test_unbound_analysis_draft_validates_but_cannot_render_or_bypass_identity(modules, monkeypatch):
    from plan_schema import validate

    monkeypatch.delenv("JIUWENSWARM_SESSION_ID", raising=False)
    spec = {"report_type": "analysis", "title": "已有结论", "sections": [{
        "title": "表现", "conclusion": "金额30", "block": "attribution", "evidence_refs": ["ev1"]}]}
    assert validate(spec, draft=True) == []
    assert validate(spec)
    with pytest.raises(ValueError, match="manifest_path"):
        modules["resolver"].resolve(spec)
    spec["manifest_path"] = "missing-manifest.json"
    assert validate(spec, draft=True)  # Explicit broken identity is never ignored.


@pytest.mark.parametrize("block", ["attribution", "compare"])
def test_business_explanation_block_does_not_require_a_chart(modules, block):
    from plan_schema import validate

    spec = {"report_type": "standalone", "title": "已有结论", "sections": [{
        "title": "比较", "conclusion": "已有数据说明差异，原因待核实", "block": block}]}
    assert validate(spec) == []
    assert "原因待核实" in modules["page"].render_html(spec, {}, ASSETS)
