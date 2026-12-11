# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Unit tests for dataswarm/knowledge/engine/common/validation_feedback.py（校验诊断 + 模型产出 JSON 的统一解析入口）。"""
from __future__ import annotations

import ast
import json
import subprocess
import sys
from pathlib import Path

import pytest

from dataswarm.knowledge.engine.common import validation_feedback as _validation_feedback

REPO = Path(__file__).resolve().parents[3]


@pytest.fixture
def vf():
    return _validation_feedback


def test_loads_plain_json(vf):
    assert vf.loads('{"a": 1}') == {"a": 1}
    assert vf.loads("[1, 2]") == [1, 2]


def test_loads_strips_markdown_fence(vf):
    assert vf.loads('```json\n{"a": 1}\n```') == {"a": 1}
    assert vf.loads('```\n[1]\n```') == [1]


def test_loads_extracts_json_among_prose(vf):
    assert vf.loads('结果如下：{"a": 1} 以上。') == {"a": 1}


def test_loads_repairs_trailing_comma(vf):
    assert vf.loads('{"a": 1,}') == {"a": 1}


def test_loads_expect_type(vf):
    with pytest.raises(vf.LLMJsonError):
        vf.loads("[1]", expect="dict")
    with pytest.raises(vf.LLMJsonError):
        vf.loads('{"a": 1}', expect="list")


def test_loads_rejects_empty(vf):
    with pytest.raises(vf.LLMJsonError):
        vf.loads("   ")


def test_load_file_tolerates_bom(vf, tmp_path):
    path = tmp_path / "spec.json"
    path.write_text('\ufeff{"a": 1}', encoding="utf-8")
    assert vf.load_file(path) == {"a": 1}


def test_loads_strips_bom_from_stdin_text(vf):
    """stdin 不经 utf-8-sig，BOM 由 loads 兜底剥离。"""
    assert vf.loads('\ufeff{"a": 1}') == {"a": 1}


def test_load_file_rejects_non_utf8(vf, tmp_path):
    """非 UTF-8 编码不得被静默误读。"""
    path = tmp_path / "gbk.json"
    path.write_bytes('{"a": "中文"}'.encode("gbk"))
    with pytest.raises(UnicodeDecodeError):
        vf.load_file(path)


def test_as_items_treats_scalar_as_one_item(vf):
    assert vf.as_items("2 月延迟率") == ["2 月延迟率"]
    assert vf.as_items({"a": 1}) == [{"a": 1}]
    assert vf.as_items(None) == []
    assert vf.as_items(["a", "b"]) == ["a", "b"]


def test_as_dicts_drops_non_mapping_items(vf):
    assert vf.as_dicts([{"a": 1}, "x", None]) == [{"a": 1}]
    assert vf.as_dicts({"a": 1}) == [{"a": 1}]


def test_as_text_items_drops_empty(vf):
    assert vf.as_text_items(["a", "", None, {"text": "b"}]) == ["a", {"text": "b"}]


def test_require_reports_path(vf):
    with pytest.raises(vf.LLMJsonError) as excinfo:
        vf.require([], dict, "spec.tables")
    assert "spec.tables" in str(excinfo.value)


def test_loads_records_warning_when_stripping_fence(vf):
    warnings: list[str] = []
    assert vf.loads('```json\n{"a": 1}\n```', warnings=warnings) == {"a": 1}
    assert any("围栏" in item for item in warnings)


def test_loads_records_warning_when_extracting_span(vf):
    warnings: list[str] = []
    assert vf.loads('结果如下：{"a": 1} 以上。', warnings=warnings) == {"a": 1}
    assert any("截取" in item for item in warnings)


def test_loads_records_warning_when_repairing(vf):
    warnings: list[str] = []
    assert vf.loads('{"a": 1,}', warnings=warnings) == {"a": 1}
    assert any("json_repair" in item for item in warnings)


def test_loads_plain_json_records_no_warning(vf):
    warnings: list[str] = []
    vf.loads('{"a": 1}', warnings=warnings)
    assert warnings == []


def test_valid_json_is_never_rewritten_even_with_fence_inside_strings(vf):
    body = '示例：```json\n{"x": 1}\n```'
    warnings: list[str] = []
    assert vf.loads(json.dumps({"body": body}, ensure_ascii=False), warnings=warnings) == {"body": body}
    assert warnings == []


def test_loads_finds_fence_embedded_in_prose(vf):
    warnings: list[str] = []
    text = '判定如下（含 {说明}）：\n```json\n{"verdicts": []}\n```\n请查收'
    assert vf.loads(text, expect="dict", warnings=warnings) == {"verdicts": []}
    assert warnings == ["输入带 markdown 围栏，已剥离后解析"]


@pytest.mark.parametrize("text", ['{"sql": "SELECT 1", "params": [', "我无法回答这个问题", '{"a": 1,}'])
def test_no_repair_mode_fails_instead_of_inventing_a_result(vf, text):
    """repair=False：截断/纯文本/语法错都抛错，不会被补全成残缺对象或空串。"""
    with pytest.raises(vf.LLMJsonError, match="不是合法 JSON"):
        vf.loads(text, repair=False)


def test_no_repair_mode_still_tolerates_fence_and_prose(vf):
    assert vf.loads('好的：\n```json\n{"a": 1}\n```', expect="dict", repair=False) == {"a": 1}
    assert vf.loads('结果如下：{"a": 1} 以上。', expect="dict", repair=False) == {"a": 1}


def test_repair_mode_closes_truncated_json(vf):
    """默认 repair=True 的语义不变（技能脚本、知识提取依赖它）。"""
    assert vf.loads('{"a": [1, 2', expect="dict") == {"a": [1, 2]}


def test_bom_only_input_is_empty(vf):
    with pytest.raises(vf.LLMJsonError, match="为空"):
        vf.loads("\ufeff  ")


def test_validation_errors_report_paths_without_input(vf):
    from pydantic import BaseModel, ValidationError

    class Spec(BaseModel):
        tables: list[int]

    with pytest.raises(ValidationError) as excinfo:
        Spec.model_validate({"tables": [1, "secret-value"]})
    issues = vf.validation_errors(excinfo.value, prefix="spec")
    assert [issue["path"] for issue in issues] == ["spec.tables[1]"]
    assert "secret-value" not in json.dumps(issues, ensure_ascii=False)


def test_json_error_locates_without_echoing_content(vf):
    with pytest.raises(json.JSONDecodeError) as excinfo:
        json.loads('{"token": "secret-value",}')
    issue = vf.json_error(excinfo.value)
    assert issue["code"] == "invalid_json" and issue["line"] == 1
    assert "secret-value" not in json.dumps(issue, ensure_ascii=False)


def test_import_stays_stdlib_only():
    """技能脚本子进程也导入它：不得因此拉起 pydantic / json_repair 等第三方库。"""
    code = ("import sys, dataswarm.knowledge.engine.common.validation_feedback; "
            "print(sorted(m for m in ('pydantic', 'json_repair') if m in sys.modules))")
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True, cwd=REPO)
    assert result.stdout.strip() == "[]"


#: 仍自己调 json_repair 的文件及原因。文件改走 validation_feedback 后要从这里删掉（下面的测试会检查）。
DEFERRED_JSON_REPAIR = {
    "dataswarm/knowledge/engine/knowledge/extraction_llm.py":
        "分析 worker 共用这条解析路径（analysis/worker_dialogue 直接调 _load_payload），"
        "和分析 worker 一起切换",
}

#: 统一入口本身（json_repair 只在这里按需导入）
ENTRY = "dataswarm/knowledge/engine/common/validation_feedback.py"


def _json_repair_importers() -> set[str]:
    roots = [REPO / "dataswarm" / "knowledge",
             REPO / "dataswarm" / "skills"]
    found = set()
    for root in roots:
        for path in root.rglob("*.py"):
            tree = ast.parse(path.read_text(encoding="utf-8-sig"))
            for node in ast.walk(tree):
                names = []
                if isinstance(node, ast.Import):
                    names = [alias.name for alias in node.names]
                elif isinstance(node, ast.ImportFrom):
                    names = [node.module or ""]
                if any(name.split(".")[0] == "json_repair" for name in names):
                    found.add(path.relative_to(REPO).as_posix())
    return found


def test_dataswarm_code_has_no_second_json_repair_entry():
    """JSON 容错只走引擎的 validation_feedback：引擎与技能脚本不直接 import json_repair，
    登记在 DEFERRED_JSON_REPAIR 里的除外。"""
    assert _json_repair_importers() - set(DEFERRED_JSON_REPAIR) - {ENTRY} == set()


def test_deferred_json_repair_list_has_no_stale_entries():
    """登记的文件不再直接调 json_repair 时，登记要同步删掉。"""
    assert set(DEFERRED_JSON_REPAIR) - _json_repair_importers() == set()
