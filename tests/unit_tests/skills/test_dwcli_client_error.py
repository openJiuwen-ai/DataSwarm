# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""dw-analysis flow/dwcli_client 的失败消息协议：稳定码与 422 字段明细不丢。

分析动作的请求体带字段声明（OneOf/对象），服务端 422 时 ``details.fields``
指名道姓——宿主（技能侧）要拿它修 payload，不能只留 error+detail。
"""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

_SCRIPT = (Path(__file__).resolve().parents[3] / "dataswarm" / "skills"
           / "dw-analysis" / "scripts" / "flow" / "dwcli_client.py")


def _load_module():
    spec = importlib.util.spec_from_file_location("dwcli_client", _SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def cli():
    return _load_module()


def _stub_process(monkeypatch, cli, payload: dict | None, *, stderr_text: str = "") -> None:
    monkeypatch.setattr(cli.dw_cli, "command", lambda *args: ["dwcli"])

    out = json.dumps(payload, ensure_ascii=False) if payload is not None else ""

    class _Proc:
        returncode = 1
        stdout = out
        stderr = stderr_text

    monkeypatch.setattr(cli.subprocess, "run", lambda *a, **k: _Proc())


def test_failure_message_keeps_code_and_field_details(cli, monkeypatch):
    failed = {"status": "error", "http_code": 422, "error": "VALIDATION_FAILED",
              "detail": "请求体校验失败",
              "details": {"fields": [{"name": "body.tasks[0].source_id", "reason": "missing",
                                      "message": "缺少必填字段"}]}}
    _stub_process(monkeypatch, cli, failed)
    with pytest.raises(RuntimeError) as excinfo:
        cli._dwcli(["analysis", "runtime"], json_body={"action": "submit-plan", "payload": {}})
    text = str(excinfo.value)
    assert "VALIDATION_FAILED" in text
    assert "body.tasks[0].source_id" in text


def test_failure_without_json_falls_back_to_stderr_last_line(cli, monkeypatch):
    _stub_process(monkeypatch, cli, None, stderr_text="connecting\nconnection refused\n")
    with pytest.raises(RuntimeError) as excinfo:
        cli._dwcli(["analysis", "sessions"])
    assert "connection refused" in str(excinfo.value)
