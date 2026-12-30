# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""dw-metrics skill CLI 单测（V2 契约）：参数组装/JSON 透传/path-mode/退出码。

不打 web 服务——``_dwcli`` 打桩。方案：主方案 docs §阶段 6。
"""
from __future__ import annotations

import csv
import importlib.util
import json
from pathlib import Path

import pytest

_SKILL_SCRIPT = (Path(__file__).resolve().parents[3]
                 / "dataswarm" / "skills"
                 / "dw-metrics" / "scripts" / "metric_query.py")


def _load_module():
    spec = importlib.util.spec_from_file_location("metric_query", _SKILL_SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def mq():
    return _load_module()


def _run_cmd(mq, monkeypatch, capsys, stub_response, argv: list[str]) -> tuple[int, dict]:
    """打桩 dwcli → 跑 main → 返回 (退出码, stdout JSON)。"""
    calls: list[tuple] = []

    def fake_dwcli(args, *, json_body=None):
        calls.append((tuple(args), json_body))
        return stub_response(args, json_body=json_body) if callable(stub_response) \
            else stub_response

    monkeypatch.setattr(mq, "_dwcli", fake_dwcli)
    rc = mq.main(argv)
    out = json.loads(capsys.readouterr().out)
    return rc, out


# --------------------------------------------------------------------------
# list / releases / health / queries：JSON 直出
# --------------------------------------------------------------------------
def test_list_compacts_to_cards(mq, monkeypatch, capsys):
    payload = {"items": [
        {"metric_key": "commerce.gmv", "name": "gmv", "status": "active",
         "has_published": True,
         "current_revision": {"display_name": "支付成交额", "unit": "CNY",
                              "metric_type": "atomic", "status": "published"}},
        {"metric_key": "commerce.x", "name": "x", "status": "draft",
         "has_published": False, "current_revision": None},
    ]}
    rc, out = _run_cmd(mq, monkeypatch, capsys, payload, ["list"])
    assert rc == 0
    # 默认只返回当前有效指标，count 与集合一致
    assert out["count"] == 1
    assert out["metrics"][0]["name"] == "支付成交额"
    assert out["metrics"][0]["published"] is True
    assert out["metrics"][0]["revision_status"] == "published"


def test_list_excludes_outdated_but_keeps_pointer(mq, monkeypatch, capsys):
    """回归：outdated 指标的 current_revision 指针保留但 has_published=false，
    默认清单必须排除它，不能因指针非空误报 published。"""
    payload = {"items": [
        {"metric_key": "repro.gmv", "name": "成交额", "status": "active",
         "has_published": False,
         "current_revision": {"display_name": "成交额", "status": "outdated"}},
    ]}
    rc, out = _run_cmd(mq, monkeypatch, capsys, payload, ["list"])
    assert rc == 0
    assert out["count"] == 0
    assert out["metrics"] == []


def test_list_include_history_shows_outdated(mq, monkeypatch, capsys):
    payload = {"items": [
        {"metric_key": "repro.gmv", "name": "成交额", "status": "active",
         "has_published": False,
         "current_revision": {"display_name": "成交额", "status": "outdated"}},
    ]}
    rc, out = _run_cmd(mq, monkeypatch, capsys, payload, ["list", "--include-history"])
    assert rc == 0
    assert out["count"] == 1
    assert out["metrics"][0]["published"] is False
    assert out["metrics"][0]["revision_status"] == "outdated"


def test_health_passthrough(mq, monkeypatch, capsys):
    payload = {"enabled": True, "capabilities": {"sparql": True}}
    rc, out = _run_cmd(mq, monkeypatch, capsys, payload, ["health"])
    assert rc == 0 and out["enabled"] is True


def test_queries_compacts_trace_rows(mq, monkeypatch, capsys):
    payload = {"items": [
        {"query_id": "mq_1", "question": "8月客单价", "path": "compiler",
         "authoritative": 1, "row_count": 3, "error_code": None,
         "feedback": "none", "created_at": "2026-10-08T12:00:00"},
    ]}
    rc, out = _run_cmd(mq, monkeypatch, capsys, payload, ["queries", "--limit", "5"])
    assert rc == 0
    assert out["queries"][0]["authoritative"] is True
    assert out["queries"][0]["error_code"] is None


# --------------------------------------------------------------------------
# query：结构化参数 → JSON body → path-mode CSV
# --------------------------------------------------------------------------
def test_query_builds_spec_body_and_writes_csv(mq, monkeypatch, capsys, tmp_path):
    rows = [{"region": "east", "commerce_aov": 200}, {"region": "west", "commerce_aov": 200}]
    payload = {"rows": rows, "columns": ["region", "commerce_aov"], "row_count": 2,
               "path": "compiler", "authoritative": True, "sql": "SELECT ...",
               "query_id": "mq_x", "release_id": "release_x"}

    captured = {}

    def stub(args, *, json_body=None):
        captured["args"] = args
        captured["body"] = json_body
        return payload

    monkeypatch.setattr(mq, "ARTIFACT_DIR", tmp_path)
    rc, out = _run_cmd(mq, monkeypatch, capsys, stub,
                       ["query", "--source-id", "store_a", "--key", "commerce.aov", "--group-by", "orders.region",
                        "--time-dimension", "orders.paid_at",
                        "--start", "2026-08-01", "--end", "2026-09-01",
                        "--grain", "month", "--filters", "orders.region=east"])
    assert rc == 0
    # body 契约：QuerySpec 结构
    body = captured["body"]
    assert body["source_id"] == "store_a"
    assert body["metrics"] == ["commerce.aov"]
    assert body["group_by"] == ["orders.region"]
    assert body["time"] == {"dimension": "orders.paid_at", "start": "2026-08-01",
                            "end_exclusive": "2026-09-01", "grain": "month"}
    assert body["filters"] == [{"field": "orders.region", "op": "=", "value": "east"}]
    # path-mode：CSV 落盘 + 路径返回，不内联数据
    assert out["csv_path"].endswith(".csv")
    assert out["row_count"] == 2
    assert out["authoritative"] is True
    with open(out["csv_path"], encoding="utf-8-sig") as f:
        data = list(csv.DictReader(f))
    assert len(data) == 2
    assert "rows" not in out


def test_query_server_error_exit_2(mq, monkeypatch, capsys):
    def stub(args, *, json_body=None):
        return {"error": "QUERY_PLAN_INVALID", "detail": "维度越界",
                "request_id": None, "retryable": True}

    rc, out = _run_cmd(mq, monkeypatch, capsys, stub,
                       ["query", "--source-id", "store_a", "--key", "commerce.aov"])
    assert rc == 2
    assert out["error"] == "QUERY_PLAN_INVALID"


# --------------------------------------------------------------------------
# _dwcli 失败消息：稳定码 + 422 字段明细不丢（/v1 协议同步）
# --------------------------------------------------------------------------
def test_dwcli_failure_surfaces_code_and_field_details(mq, monkeypatch):
    failed = {"status": "error", "http_code": 422, "error": "VALIDATION_FAILED",
              "detail": "请求体校验失败",
              "details": {"fields": [{"name": "body.metric_keys", "reason": "missing",
                                      "message": "缺少必填字段"}]}}
    monkeypatch.setattr(mq.dw_cli, "command", lambda *args: ["dwcli"])

    class _Proc:
        returncode = 1
        stdout = json.dumps(failed, ensure_ascii=False)
        stderr = ""

    monkeypatch.setattr(mq.subprocess, "run", lambda *a, **k: _Proc())
    with pytest.raises(RuntimeError) as excinfo:
        mq._dwcli(["metric-v2", "query", "--json-file", "-"], json_body={})
    text = str(excinfo.value)
    assert "VALIDATION_FAILED" in text
    assert "body.metric_keys" in text


def test_dwcli_failure_without_json_falls_back_to_stderr(mq, monkeypatch):
    monkeypatch.setattr(mq.dw_cli, "command", lambda *args: ["dwcli"])

    class _Proc:
        returncode = 1
        stdout = ""
        stderr = "连接失败\nconnection refused\n"

    monkeypatch.setattr(mq.subprocess, "run", lambda *a, **k: _Proc())
    with pytest.raises(RuntimeError) as excinfo:
        mq._dwcli(["metric-v2", "list"])
    assert "connection refused" in str(excinfo.value)


# ask 子命令随 V2 ask 退场移除（CLI 子命令表无 ask，服务端无 metric-v2 ask）：
# 原 ask 澄清/非权威/context 契约用例随之删除；裸表探索走 explore。


# --------------------------------------------------------------------------
# 写操作：import / publish / confirm / feedback
# --------------------------------------------------------------------------
def test_import_ossie_reads_file_and_posts_content(mq, monkeypatch, capsys, tmp_path):
    ossie = tmp_path / "metrics.ossie.yaml"
    ossie.write_text("version: 0.2.0.dev0\nname: t\ndatasets: []\n", encoding="utf-8")
    captured = {}

    def stub(args, *, json_body=None):
        captured.update(args=args, body=json_body)
        return {"revisions": ["dataswarm:metric:demo:a@r1"], "bindings": ["b1"],
                "candidate_mappings": ["m1"], "created": True}

    rc, out = _run_cmd(mq, monkeypatch, capsys, stub, ["import-ossie", "--file", str(ossie)])
    assert rc == 0
    assert captured["body"]["content"].startswith("version:")
    assert captured["body"]["fmt"] == "yaml"
    assert out["created"] is True
    assert "confirm" in out["hint"]


def test_import_missing_file_exit_1(mq, monkeypatch, capsys, tmp_path):
    rc, out = _run_cmd(mq, monkeypatch, capsys, {},
                       ["import-ossie", "--file", str(tmp_path / "nope.yaml")])
    assert rc == 1
    assert "不存在" in out["error"]


def test_publish_posts_revision_ids(mq, monkeypatch, capsys):
    captured = {}

    def stub(args, *, json_body=None):
        captured.update(args=args, body=json_body)
        return {"release": {"release_id": "release_x", "status": "published"},
                "projection": {"present": True}}

    rc, out = _run_cmd(mq, monkeypatch, capsys, stub,
                       ["publish", "--revision-ids", "rev_a, rev_b", "--by", "user"])
    assert rc == 0
    assert captured["body"]["revision_ids"] == ["rev_a", "rev_b"]
    assert captured["body"]["published_by"] == "user"
    assert out["projection"]["present"] is True


def test_confirm_reject_mode(mq, monkeypatch, capsys):
    captured = {}

    def stub(args, *, json_body=None):
        captured.update(args=args, body=json_body)
        return {"mapping": {"mapping_id": "map_x", "status": "rejected"}}

    rc, _ = _run_cmd(mq, monkeypatch, capsys, stub,
                     ["confirm", "--mapping-id", "map_x", "--reject"])
    assert rc == 0
    assert captured["body"]["action"] == "reject"


def test_feedback_validates_choice(mq):
    """非法 feedback 值被 argparse choices 拦截（SystemExit 2）。"""
    with pytest.raises(SystemExit):
        mq.main(["feedback", "--query-id", "mq_x", "--feedback", "bogus"])


def test_feedback_verified_posts(mq, monkeypatch, capsys):
    captured = {}

    def stub(args, *, json_body=None):
        captured.update(args=args, body=json_body)
        return {"query_id": "mq_x", "feedback": "verified", "verified_id": "vsql_1"}

    rc, out = _run_cmd(mq, monkeypatch, capsys, stub,
                       ["feedback", "--query-id", "mq_x", "--feedback", "verified"])
    assert rc == 0
    assert captured["body"]["feedback"] == "verified"
    assert out["verified_id"] == "vsql_1"


# --------------------------------------------------------------------------
# 分发与文档
# --------------------------------------------------------------------------
def test_main_requires_command(mq):
    with pytest.raises(SystemExit):
        mq.main()


def test_module_docstring_documents_exit_codes(mq):
    assert "0 成功" in (mq.__doc__ or "")


def test_dwcli_runtime_error_maps_to_exit_2(mq, monkeypatch, capsys):
    """服务不可达（RuntimeError）→ exit 2 且带自修正提示。"""
    monkeypatch.setattr(mq, "_dwcli", lambda *a, **k: (_ for _ in ()).throw(
        RuntimeError("dwcli exit 2: connection refused")))
    rc = mq.main(["health"])
    out = json.loads(capsys.readouterr().out)
    assert rc == 2
    assert "connection refused" in out["error"]
    assert "最多 2 次" in out["hint"]


# --------------------------------------------------------------------------
# 术语绑定（分析侧漏斗的燃料入口）
# --------------------------------------------------------------------------
def test_terms_lists_bound_terms(mq, monkeypatch, capsys):
    rc, out = _run_cmd(
        mq, monkeypatch, capsys,
        {"metric_key": "commerce.gmv", "revision_id": "rev-1",
         "terms": [{"term_id": "t1", "name": "商品交易总额", "resolved": True,
                    "status": "confirmed"}]},
        ["terms", "--key", "commerce.gmv"])
    assert rc == 0
    assert out["terms"][0]["term_id"] == "t1"


def test_bind_term_sends_term_id(mq, monkeypatch, capsys):
    """绑定走 term_id（不是术语名），状态直接 confirmed。"""
    captured: dict = {}

    def stub(args, *, json_body=None):
        captured["args"] = tuple(args)
        captured["body"] = json_body
        return {"mapping": {"status": "confirmed", "target_ref": "t1"},
                "created": True, "term": {"term_id": "t1", "name": "商品交易总额"},
                "reproject_required": False, "warnings": []}

    monkeypatch.setattr(mq, "_dwcli", stub)
    rc = mq.main(["bind-term", "--key", "commerce.gmv", "--term-id", "t1", "--by", "alice"])
    out = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert "bind-term" in captured["args"]
    assert captured["body"] == {"term_id": "t1", "bound_by": "alice"}
    assert out["mapping"]["status"] == "confirmed"


def test_unbind_term_uses_its_own_operation(mq, monkeypatch, capsys):
    """解绑在 /v1 里是独立接口 terms:unbind，不再是 bind 请求体里的 action。"""
    captured: dict = {}

    def stub(args, *, json_body=None):
        captured["args"], captured["body"] = args, json_body
        return {"removed": True, "reproject_required": False}

    monkeypatch.setattr(mq, "_dwcli", stub)
    rc = mq.main(["bind-term", "--key", "commerce.gmv", "--term-id", "t1", "--unbind"])
    json.loads(capsys.readouterr().out)
    assert rc == 0
    assert captured["args"] == ["metric-v2", "unbind-term", "--key", "commerce.gmv", "--json-file", "-"]
    assert captured["body"] == {"term_id": "t1"}


def test_bind_term_error_maps_to_exit_2(mq, monkeypatch, capsys):
    monkeypatch.setattr(mq, "_dwcli", lambda *a, **k: {
        "error": "bad_request", "detail": "术语 t9 不存在——请先在术语库创建"})
    rc = mq.main(["bind-term", "--key", "commerce.gmv", "--term-id", "t9"])
    out = json.loads(capsys.readouterr().out)
    assert rc == 2 and "不存在" in out["error"]


def test_explore_passes_the_selected_source_and_returns_the_server_pin(mq, monkeypatch, capsys):
    def stub(args, *, json_body=None):
        assert json_body == {"source_id": "store_a", "question": "订单数"}
        return {"sql": "SELECT 1", "release_id": "rel_result"}

    rc, result = _run_cmd(mq, monkeypatch, capsys, stub,
                          ["explore", "--source-id", "store_a", "--question", "订单数"])
    assert rc == 0 and result["release_id"] == "rel_result"
