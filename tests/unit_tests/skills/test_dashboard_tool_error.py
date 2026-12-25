# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""dw-bi-dashboard dashboard_tool 的失败输出协议：稳定码 + 422 字段明细不丢。

导入/新建看板是写接口，服务端 422 时 ``details.fields`` 指名道姓；工具把
失败写给模型看，只留裸码会让字段明细全链路排查。
"""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

_SCRIPT = (Path(__file__).resolve().parents[3] / "dataswarm" / "skills"
           / "dw-bi-dashboard" / "scripts" / "dashboard_tool.py")


def _load_module():
    spec = importlib.util.spec_from_file_location("dashboard_tool", _SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def dt():
    return _load_module()


def _stub_failure(monkeypatch, dt, failed: dict) -> None:
    monkeypatch.setattr(dt.dw_cli, "command", lambda *args: ["dwcli"])

    class _Proc:
        returncode = 1
        stdout = json.dumps(failed, ensure_ascii=False).encode("utf-8")
        stderr = b""

    monkeypatch.setattr(dt.subprocess, "run", lambda *a, **k: _Proc())


def test_import_failure_reports_code_and_field_details(dt, monkeypatch, capsys, tmp_path):
    spec = tmp_path / "report-spec.json"
    spec.write_text("{}", encoding="utf-8")
    _stub_failure(monkeypatch, dt, {
        "status": "error", "http_code": 422, "error": "VALIDATION_FAILED",
        "detail": "请求体校验失败",
        "details": {"fields": [{"name": "body.cards", "reason": "missing", "message": "缺少必填字段"}]},
    })
    monkeypatch.setattr(dt.sys, "argv", ["dashboard_tool.py", "import-report", "--spec-path", str(spec)])
    with pytest.raises(SystemExit) as excinfo:
        dt.main()
    assert excinfo.value.code == 1
    err = capsys.readouterr().err
    assert "VALIDATION_FAILED" in err
    assert "body.cards" in err


def test_create_failure_reports_code_and_detail(dt, monkeypatch, capsys):
    _stub_failure(monkeypatch, dt, {
        "status": "error", "http_code": 409, "error": "RESOURCE_ID_CONFLICT",
        "detail": "这个编号已经被占用，不能静默替换", "retryable": False,
    })
    monkeypatch.setattr(dt.sys, "argv", ["dashboard_tool.py", "create-dashboard", "--name", "冒烟"])
    with pytest.raises(SystemExit) as excinfo:
        dt.main()
    assert excinfo.value.code == 1
    err = capsys.readouterr().err
    assert "RESOURCE_ID_CONFLICT" in err and "已经被占用" in err
