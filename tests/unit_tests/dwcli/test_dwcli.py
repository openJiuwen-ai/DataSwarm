# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""dwcli 单测：/v1 路由表、请求组装、工作空间与数据源的解析链、信封与错误输出、退出码。"""
from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import urllib.error

import pytest

import dwcli.main as dwcli


@pytest.fixture(autouse=True)
def _no_session_selection(monkeypatch):
    """每个用例自己决定会话是否选定了工作空间、数据源或幂等键。"""
    for name in ("JIUWENSWARM_WORKSPACE_ID", "JIUWENSWARM_SOURCE_ID", "DWCLI_IDEMPOTENCY_KEY"):
        monkeypatch.delenv(name, raising=False)


def _ok(**data):
    """引擎写出的成功信封。"""
    return {"request_id": "req_1", "trace_id": "tr_1", "data": data}


def _fail(code="BAD_REQUEST", message="bad", http_code=400, **details):
    """引擎拒绝了请求时 dwcli 输出的错误载荷。"""
    payload = {
        "status": "error", "http_code": http_code, "error": code, "error_code": code, "detail": message,
        "retryable": False, "request_id": "req_1", "trace_id": "tr_1",
    }
    if details:
        payload["details"] = details
    return payload


def _capture(monkeypatch, result=None, pages=None):
    """用假的引擎替换 _call_api，记下 dwcli 发出的每一次请求。"""
    sent = []

    def fake(method, path, query=None, body=None, base="", idempotency_key=None):
        sent.append({"method": method, "path": path, "query": query, "body": body, "key": idempotency_key})
        if pages is not None:
            return pages[(query or {}).get("page_token") or ""]
        return result

    monkeypatch.setattr(dwcli, "_call_api", fake)
    return sent


def _run(capsys, argv):
    with pytest.raises(SystemExit) as exc:
        dwcli.main(argv)
    return exc.value.code, json.loads(capsys.readouterr().out)


def _json_file(tmp_path, body):
    path = tmp_path / "request.json"
    path.write_text(json.dumps(body, ensure_ascii=False), encoding="utf-8")
    return path.as_posix()


# --------------------------------------------------------------------------
# workspace-id 解析链（env > argparse 嵌套 default 陷阱回归）
# --------------------------------------------------------------------------
class TestWorkspaceIdChain:
    """全局 --workspace-id 从 env JIUWENSWARM_WORKSPACE_ID 取 default；
    子命令级同名参数必须用 SUPPRESS，否则 default=None 会覆盖全局解析值
    （bash 注入的 env 永远到不了 main）。"""

    def _parse(self, argv, monkeypatch, env_value="default"):
        if env_value is None:
            monkeypatch.delenv("JIUWENSWARM_WORKSPACE_ID", raising=False)
        else:
            monkeypatch.setenv("JIUWENSWARM_WORKSPACE_ID", env_value)
        return dwcli._build_parser().parse_args(argv)

    def test_env_reaches_noarg_invocation(self, monkeypatch):
        args = self._parse(["datasource", "current"], monkeypatch)
        assert args.workspace_id == "default"

    def test_env_absent_yields_empty(self, monkeypatch):
        args = self._parse(["datasource", "current"], monkeypatch, env_value=None)
        assert args.workspace_id == ""

    def test_action_level_arg_overrides_env(self, monkeypatch):
        args = self._parse(["datasource", "current", "--workspace-id", "bank"], monkeypatch)
        assert args.workspace_id == "bank"

    def test_group_level_arg_overrides_env(self, monkeypatch):
        args = self._parse(["datasource", "--workspace-id", "bank", "current"], monkeypatch)
        assert args.workspace_id == "bank"

    def test_global_arg_overrides_env(self, monkeypatch):
        args = self._parse(["--workspace-id", "bank", "datasource", "current"], monkeypatch)
        assert args.workspace_id == "bank"


# --------------------------------------------------------------------------
# int 参数类型转换
# --------------------------------------------------------------------------
class TestTypeConversion:
    INT_PARAMS = {"limit", "offset", "top_k", "sample_rows"}

    def test_int_params_converted(self):
        assert dwcli._convert_ints({"limit": "5", "offset": "0"}, self.INT_PARAMS) == {"limit": 5, "offset": 0}

    def test_non_int_value_kept(self):
        assert dwcli._convert_ints({"q": "订单"}, self.INT_PARAMS) == {"q": "订单"}

    def test_invalid_int_raises_value_error(self):
        with pytest.raises(ValueError):
            dwcli._convert_ints({"limit": "abc"}, self.INT_PARAMS)


# --------------------------------------------------------------------------
# 输出与退出码：0 成功 / 1 引擎拒绝 / 2 没连上或参数用错
# --------------------------------------------------------------------------
class TestOutputAndExitCodes:
    @pytest.fixture(autouse=True)
    def _selected_workspace(self, monkeypatch):
        monkeypatch.setenv("JIUWENSWARM_WORKSPACE_ID", "ws1")

    def test_success_prints_only_the_data(self, monkeypatch, capsys):
        _capture(monkeypatch, _ok(items=[{"source_id": "orders"}], next_page_token=""))
        code, out = _run(capsys, ["datasource", "list"])
        assert code == 0
        assert out == {"items": [{"source_id": "orders"}], "next_page_token": ""}

    def test_http_error_exit_1(self, monkeypatch, capsys):
        failure = _fail("SOURCE_NOT_FOUND", "数据源不存在", 404)
        _capture(monkeypatch, failure)
        code, out = _run(capsys, ["datasource", "list"])
        assert code == 1
        assert out == {**failure, "workspace_id": "ws1"}

    def test_connection_error_exit_2(self, monkeypatch, capsys):
        _capture(monkeypatch, {"status": "error", "error": "connection failed: refused",
                               "hint": "is the engine running"})
        code, out = _run(capsys, ["datasource", "list"])
        assert code == 2
        assert out["error"] == "connection failed: refused"

    def test_workspace_context_required_exit_2(self, monkeypatch, capsys):
        """有多个工作空间又没有选定：重试同一个请求没有用，要先选空间。"""
        _capture(monkeypatch, _fail("WORKSPACE_CONTEXT_REQUIRED", "需要指定工作空间", workspaces=["a", "b"]))
        code, out = _run(capsys, ["datasource", "list"])
        assert code == 2
        assert out["details"] == {"workspaces": ["a", "b"]}

    def test_usage_error_is_json_with_exit_2(self, monkeypatch, capsys):
        sent = _capture(monkeypatch, _ok())
        code, out = _run(capsys, ["datasource", "create"])
        assert code == 2 and out == {"status": "error", "error": "该命令需要 --json-file <path> 或 -（stdin）"}
        assert sent == []

    def test_bad_integer_is_a_usage_error(self, monkeypatch, capsys):
        sent = _capture(monkeypatch, _ok())
        code, out = _run(capsys, ["databases", "preview", "--source-id", "orders", "--table", "t", "--limit", "abc"])
        assert code == 2 and out["status"] == "error" and "limit" in out["error"]
        assert sent == []


# --------------------------------------------------------------------------
# 请求组装：工作空间进路径、数据源进路径、查询参数与请求体
# --------------------------------------------------------------------------
class TestRequestBuilding:
    def test_workspace_id_goes_into_the_path(self, monkeypatch, capsys):
        sent = _capture(monkeypatch, _ok(items=[], next_page_token=""))
        monkeypatch.setenv("JIUWENSWARM_WORKSPACE_ID", "bank")
        code, _ = _run(capsys, ["datasource", "list"])
        assert code == 0
        assert sent == [{
            "method": "GET", "path": "/v1/workspaces/bank/data-sources",
            "query": {"page_size": None, "page_token": None}, "body": {}, "key": None,
        }]

    def test_explicit_workspace_id_wins_over_env(self, monkeypatch, capsys):
        sent = _capture(monkeypatch, _ok(items=[], next_page_token=""))
        monkeypatch.setenv("JIUWENSWARM_WORKSPACE_ID", "bank")
        _run(capsys, ["datasource", "--workspace-id", "risk", "list"])
        assert sent[0]["path"] == "/v1/workspaces/risk/data-sources"

    def test_workspace_is_resolved_by_the_engine_when_unselected(self, monkeypatch, capsys):
        """单工作空间时引擎直接给出它：先读当前空间，再发正式请求。"""
        sent = []

        def fake(method, path, query=None, body=None, base="", idempotency_key=None):
            sent.append((method, path))
            if path == dwcli._CURRENT_WORKSPACE:
                return _ok(workspace_id="default", source_count=1)
            return _ok(items=[], next_page_token="")

        monkeypatch.setattr(dwcli, "_call_api", fake)
        code, out = _run(capsys, ["datasource", "list"])
        assert code == 0 and out == {"items": [], "next_page_token": ""}
        assert sent == [("GET", "/v1/workspaces:current"), ("GET", "/v1/workspaces/default/data-sources")]

    def test_failed_workspace_resolution_stops_the_command(self, monkeypatch, capsys):
        sent = _capture(monkeypatch, _fail("WORKSPACE_CONTEXT_REQUIRED", "需要指定工作空间", workspaces=["a", "b"]))
        code, out = _run(capsys, ["datasource", "list"])
        assert code == 2 and out["details"] == {"workspaces": ["a", "b"]} and out["workspace_id"] is None
        assert [call["path"] for call in sent] == ["/v1/workspaces:current"]

    def test_commands_outside_a_workspace_carry_none(self, monkeypatch, capsys):
        sent = _capture(monkeypatch, _ok(types=[]))
        monkeypatch.setenv("JIUWENSWARM_WORKSPACE_ID", "bank")
        _run(capsys, ["datasource", "types"])
        assert sent == [{
            "method": "GET", "path": "/v1/data-source-types", "query": {}, "body": {}, "key": None,
        }]

    def test_selected_workspace_switches_to_its_own_address(self, monkeypatch, capsys):
        """不带编号时读取当前生效的空间；带了编号就读取指定的那个，输出形状相同。"""
        sent = _capture(monkeypatch, _ok(metadata={"database": "m"}))
        _run(capsys, ["datasource", "meta"])
        _run(capsys, ["datasource", "meta", "--workspace-id", "bank"])
        _run(capsys, ["datasource", "current", "--workspace-id", "bank"])
        assert [(call["path"], call["query"]) for call in sent] == [
            ("/v1/workspaces:current", {"include_sources": "false"}),
            ("/v1/workspaces/bank:context", {"include_sources": "false"}),
            ("/v1/workspaces/bank:context", {}),
        ]

    def test_source_id_goes_into_the_path(self, monkeypatch, capsys):
        sent = _capture(monkeypatch, _ok(datasets=[]))
        monkeypatch.setenv("JIUWENSWARM_WORKSPACE_ID", "ws1")
        _run(capsys, ["datasource", "schema", "--source-id", "orders", "--table", "olist.orders", "--schema", "shop"])
        assert sent[0]["path"] == "/v1/workspaces/ws1/data-sources/orders/catalog/tables/olist.orders/columns"
        assert sent[0]["query"] == {"schema": "shop"}

    def test_source_id_comes_from_the_session_env(self, monkeypatch, capsys):
        sent = _capture(monkeypatch, _ok(rows=[], columns=[]))
        monkeypatch.setenv("JIUWENSWARM_WORKSPACE_ID", "ws1")
        monkeypatch.setenv("JIUWENSWARM_SOURCE_ID", "orders")
        _run(capsys, ["sql", "run", "--sql", "SELECT 1", "--limit", "10"])
        assert sent[0]["path"] == "/v1/workspaces/ws1/data-sources/orders/sql:execute"
        assert sent[0]["body"] == {"sql": "SELECT 1", "limit": 10}

    def test_missing_source_id_is_a_usage_error_with_a_hint(self, monkeypatch, capsys):
        sent = _capture(monkeypatch, _ok())
        monkeypatch.setenv("JIUWENSWARM_WORKSPACE_ID", "ws1")
        code, out = _run(capsys, ["databases", "tables"])
        assert code == 2 and "dwcli datasource current" in out["error"]
        assert sent == []

    def test_path_variables_are_quoted(self, monkeypatch, capsys):
        sent = _capture(monkeypatch, _ok(metric={}))
        monkeypatch.setenv("JIUWENSWARM_WORKSPACE_ID", "ws1")
        _run(capsys, ["metric-v2", "get", "--key", "sales.gmv/total"])
        assert sent[0]["path"] == "/v1/workspaces/ws1/metrics/sales.gmv%2Ftotal"

    def test_metadata_role_queries_the_workspace_metadata_store(self, monkeypatch, capsys):
        sent = _capture(monkeypatch, _ok(rows=[], columns=[]))
        monkeypatch.setenv("JIUWENSWARM_WORKSPACE_ID", "ws1")
        _run(capsys, ["sql", "run", "--sql", "SHOW TABLES", "--role", "metadata"])
        _run(capsys, ["sql", "explain", "--sql", "SELECT 1", "--role", "metadata"])
        assert [call["path"] for call in sent] == [
            "/v1/workspaces/ws1/metadata-sql:execute", "/v1/workspaces/ws1/metadata-sql:preview",
        ]

    def test_json_body_is_sent_as_written(self, monkeypatch, capsys, tmp_path):
        """请求体原样发出：工作空间在路径里，不再写进请求体。"""
        spec = {"source_id": "csv_orders", "type": "csv", "path": "D:/data/orders"}
        sent = _capture(monkeypatch, _ok(source_id="csv_orders"))
        monkeypatch.setenv("JIUWENSWARM_WORKSPACE_ID", "ws_bank")
        code, out = _run(capsys, ["datasource", "create", "--json-file", _json_file(tmp_path, spec)])
        assert code == 0 and out == {"source_id": "csv_orders"}
        assert sent[0]["path"] == "/v1/workspaces/ws_bank/data-sources"
        assert sent[0]["body"] == spec

    def test_renamed_flags_fill_their_path_variable(self, monkeypatch, capsys, tmp_path):
        sent = _capture(monkeypatch, _ok(items=[], next_page_token=""))
        monkeypatch.setenv("JIUWENSWARM_WORKSPACE_ID", "ws1")
        for argv in (
            ["analysis", "session", "--id", "a1"],
            ["dashboard", "cards", "--id", "d1"],
            ["metric-v2", "confirm", "--id", "m1", "--json-file", _json_file(tmp_path, {"confirmed_by": "agent"})],
        ):
            assert _run(capsys, argv)[0] == 0
        assert [call["path"] for call in sent] == [
            "/v1/workspaces/ws1/analyses/a1",
            "/v1/workspaces/ws1/dashboards/d1/cards",
            "/v1/workspaces/ws1/metrics/concept-maps/m1:confirm",
        ]


# --------------------------------------------------------------------------
# --sql-file：多行 SQL 从文件读原文（避免 shell 引号拆散，Windows cmd 会把跨行
# 参数拆散报 unrecognized arguments，统一走文件通道）
# --------------------------------------------------------------------------
class TestTextFileProtocol:
    def _send(self, monkeypatch, argv):
        sent = _capture(monkeypatch, _ok(rows=[]))
        monkeypatch.setenv("JIUWENSWARM_WORKSPACE_ID", "ws1")
        with pytest.raises(SystemExit):
            dwcli.main(argv)
        return sent[0]

    def test_parser_accepts_sql_file_flag(self):
        args = dwcli._build_parser().parse_args(["sql", "run", "--source-id", "orders", "--sql-file", "a.sql"])
        assert args.sql_file == "a.sql"

    def test_sql_file_reads_raw_multiline(self, monkeypatch, capsys, tmp_path):
        sql = "SELECT *\n  FROM t\n  WHERE id = 1"
        sent = self._send(monkeypatch, ["sql", "run", "--source-id", "orders", "--sql-file", _file(tmp_path, sql)])
        assert sent["body"] == {"sql": sql}

    def test_sql_file_missing_exits_2(self, monkeypatch, capsys, tmp_path):
        monkeypatch.setenv("JIUWENSWARM_WORKSPACE_ID", "ws1")
        with pytest.raises(SystemExit) as exc:
            dwcli.main(["sql", "run", "--source-id", "orders", "--sql-file", f"{tmp_path}/nope.sql"])
        assert exc.value.code == 2
        out = json.loads(capsys.readouterr().out)
        assert out["status"] == "error" and "读取" in out["error"] and "--sql-file" in out["error"]

    def test_sql_file_reads_stdin_as_utf8(self, monkeypatch, tmp_path):
        monkeypatch.setattr("sys.stdin", io.TextIOWrapper(io.BytesIO("SELECT '中文'".encode("utf-8")), encoding="utf-8"))
        sent = self._send(monkeypatch, ["sql", "run", "--source-id", "orders", "--sql-file", "-"])
        assert sent["body"] == {"sql": "SELECT '中文'"}

    def test_inline_sql_wins_over_sql_file(self, monkeypatch, capsys, tmp_path):
        sent = self._send(monkeypatch, [
            "sql", "run", "--source-id", "orders", "--sql", "SELECT 1", "--sql-file", _file(tmp_path, "FROM FILE"),
        ])
        assert sent["body"] == {"sql": "SELECT 1"}


def _file(tmp_path, text: str) -> str:
    path = tmp_path / "statement.sql"
    path.write_text(text, encoding="utf-8")
    return path.as_posix()


# --------------------------------------------------------------------------
# 幂等键：POST 一律带 Idempotency-Key；重试时由调用方复用同一把键
# --------------------------------------------------------------------------
class TestIdempotencyKey:
    @pytest.fixture(autouse=True)
    def _selected(self, monkeypatch, tmp_path):
        monkeypatch.setenv("JIUWENSWARM_WORKSPACE_ID", "ws1")
        self.spec = _json_file(tmp_path, {"source_id": "s1", "type": "csv", "path": "D:/d"})

    def test_each_post_gets_its_own_generated_key(self, monkeypatch, capsys):
        sent = _capture(monkeypatch, _ok(source_id="s1"))
        _run(capsys, ["datasource", "create", "--json-file", self.spec])
        _run(capsys, ["datasource", "create", "--json-file", self.spec])
        assert len(sent) == 2 and sent[0]["key"] and sent[1]["key"] and sent[0]["key"] != sent[1]["key"]

    def test_explicit_key_is_sent_as_is(self, monkeypatch, capsys):
        sent = _capture(monkeypatch, _ok(source_id="s1"))
        _run(capsys, ["datasource", "create", "--json-file", self.spec, "--idempotency-key", "retry-7"])
        assert sent[0]["key"] == "retry-7"

    def test_key_from_env_is_shared_by_the_commands_of_one_retry_loop(self, monkeypatch, capsys):
        sent = _capture(monkeypatch, _ok(source_id="s1"))
        monkeypatch.setenv("DWCLI_IDEMPOTENCY_KEY", "call-42")
        _run(capsys, ["datasource", "create", "--json-file", self.spec])
        assert sent[0]["key"] == "call-42"

    def test_reads_send_no_key(self, monkeypatch, capsys):
        sent = _capture(monkeypatch, _ok(rows=[]))
        _run(capsys, ["datasource", "catalog", "--source-id", "orders"])
        assert sent[0]["key"] is None


# --------------------------------------------------------------------------
# _call_api：真实发送逻辑（假 urlopen），/v1 信封的解读
# --------------------------------------------------------------------------
class TestCallApi:
    @staticmethod
    def _serve(monkeypatch, status=200, body=b'{"request_id": "r", "trace_id": "t", "data": {"n": 1}}'):
        seen = {}

        class Resp:
            def __init__(self):
                self.status = status

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                return body

        def fake_urlopen(req, timeout=30):
            seen["req"] = req
            if status >= 400:
                raise urllib.error.HTTPError(req.full_url, status, "err", {}, io.BytesIO(body))
            return Resp()

        monkeypatch.setattr(dwcli.urllib.request, "urlopen", fake_urlopen)
        return seen

    def test_request_line_body_and_headers(self, monkeypatch):
        seen = self._serve(monkeypatch)
        result = dwcli._call_api(
            "POST", "/v1/x", {"limit": "5", "q": None}, {"a": 1}, "http://h:1/", idempotency_key="k1",
        )
        req = seen["req"]
        assert result == {"request_id": "r", "trace_id": "t", "data": {"n": 1}}
        assert req.full_url == "http://h:1/v1/x?limit=5"
        assert req.get_method() == "POST" and json.loads(req.data) == {"a": 1}
        assert req.get_header("Content-type") == "application/json; charset=utf-8"
        assert req.get_header("Idempotency-key") == "k1"

    def test_error_envelope_is_flattened_for_the_caller(self, monkeypatch):
        body = json.dumps({"request_id": "r", "trace_id": "t", "error": {
            "code": "VALIDATION_FAILED", "message": "请求体校验失败", "retryable": False,
            "details": {"fields": [{"name": "body.type", "reason": "unknown_field"}]},
        }}).encode("utf-8")
        self._serve(monkeypatch, status=422, body=body)
        assert dwcli._call_api("POST", "/v1/x", body={}) == {
            "status": "error", "http_code": 422, "error": "VALIDATION_FAILED", "error_code": "VALIDATION_FAILED",
            "detail": "请求体校验失败", "retryable": False, "request_id": "r", "trace_id": "t",
            "details": {"fields": [{"name": "body.type", "reason": "unknown_field"}]},
        }

    def test_answer_without_the_v1_envelope_names_the_http_status(self, monkeypatch):
        """引擎还是旧版本时 /v1 地址得到的是旧式 404：明确提示重启，而不是吞掉。"""
        self._serve(monkeypatch, status=404, body=b'{"error": "Not Found"}')
        result = dwcli._call_api("GET", "/v1/workspaces:current")
        assert result["error"] == "HTTP_404" and result["http_code"] == 404
        assert "重启" in result["detail"]

    def test_success_status_without_envelope_is_not_data(self, monkeypatch):
        self._serve(monkeypatch, body=b'{"ok": true}')
        result = dwcli._call_api("GET", "/v1/x")
        assert result["status"] == "error" and result["error"] == "INVALID_RESPONSE"

    def test_unreachable_engine(self, monkeypatch):
        def refused(req, timeout=30):
            raise urllib.error.URLError("refused")

        monkeypatch.setattr(dwcli.urllib.request, "urlopen", refused)
        result = dwcli._call_api("GET", "/v1/x", base="http://h:1")
        assert result == {"status": "error", "error": "connection failed: refused",
                          "hint": "is the DataSwarm engine running on http://h:1?"}
        assert dwcli._exit_code_for(result) == 2


# --------------------------------------------------------------------------
# 列表接口自动翻页
# --------------------------------------------------------------------------
class TestPagination:
    def test_listed_commands_fetch_every_page(self, monkeypatch, capsys):
        monkeypatch.setenv("JIUWENSWARM_WORKSPACE_ID", "ws1")
        _capture(monkeypatch, pages={
            "": _ok(items=[{"name": "a"}, {"name": "b"}], next_page_token="t1", total=3),
            "t1": _ok(items=[{"name": "c"}], next_page_token="", total=3),
        })
        code, out = _run(capsys, ["databases", "tables", "--source-id", "orders", "--page-size", "2"])
        assert code == 0
        assert out == {"items": [{"name": "a"}, {"name": "b"}, {"name": "c"}], "next_page_token": "", "total": 3}

    def test_failed_later_page_keeps_the_token_and_reports_it(self, monkeypatch, capsys):
        monkeypatch.setenv("JIUWENSWARM_WORKSPACE_ID", "ws1")
        _capture(monkeypatch, pages={
            "": _ok(items=[1], next_page_token="t1"),
            "t1": _fail("SERVICE_UNAVAILABLE", "try later", 503),
        })
        code, out = _run(capsys, ["databases", "tables", "--source-id", "orders"])
        assert code == 0
        assert out["items"] == [1] and out["next_page_token"] == "t1"
        assert out["page_error"] == {"error": "SERVICE_UNAVAILABLE", "detail": "try later", "http_code": 503}

    def test_failed_later_page_keeps_field_details(self, monkeypatch, capsys):
        monkeypatch.setenv("JIUWENSWARM_WORKSPACE_ID", "ws1")
        _capture(monkeypatch, pages={
            "": _ok(items=[1], next_page_token="t1"),
            "t1": _fail("INVALID_PAGE_TOKEN", "page_token 无效", 400,
                        fields=[{"name": "page_token", "reason": "type", "message": "无效"}]),
        })
        code, out = _run(capsys, ["databases", "tables", "--source-id", "orders"])
        assert code == 0
        assert out["page_error"]["details"]["fields"][0]["name"] == "page_token"

    def test_stops_at_the_page_limit_and_keeps_the_token(self, monkeypatch, capsys):
        monkeypatch.setenv("JIUWENSWARM_WORKSPACE_ID", "ws1")
        monkeypatch.setattr(dwcli, "_MAX_PAGES", 2)
        _capture(monkeypatch, pages={"": _ok(items=[1], next_page_token="t1"), "t1": _ok(items=[2], next_page_token="t2")})
        _, out = _run(capsys, ["databases", "tables", "--source-id", "orders"])
        assert out["items"] == [1, 2] and out["next_page_token"] == "t2"

    def test_single_resource_commands_are_not_followed(self, monkeypatch, capsys):
        monkeypatch.setenv("JIUWENSWARM_WORKSPACE_ID", "ws1")
        sent = _capture(monkeypatch, _ok(items=[1], next_page_token="t1"))
        _run(capsys, ["datasource", "catalog", "--source-id", "orders"])
        assert len(sent) == 1


# --------------------------------------------------------------------------
# analysis runtime：任务协议的动作各自送到明确的 /v1 接口
# --------------------------------------------------------------------------
class TestAnalysisRuntime:
    def _send(self, monkeypatch, capsys, tmp_path, body):
        monkeypatch.setenv("JIUWENSWARM_WORKSPACE_ID", "ws1")
        sent = _capture(monkeypatch, _ok(analysis_id="a1"))
        code, out = _run(capsys, ["analysis", "runtime", "--json-file", _json_file(tmp_path, body)])
        return code, out, sent

    def test_start_posts_the_payload(self, monkeypatch, capsys, tmp_path):
        code, _, sent = self._send(
            monkeypatch, capsys, tmp_path, {"action": "start", "payload": {"question_raw": "为什么"}},
        )
        assert code == 0
        assert (sent[0]["method"], sent[0]["path"], sent[0]["body"]) == (
            "POST", "/v1/workspaces/ws1/analyses", {"question_raw": "为什么"},
        )

    def test_status_reads_the_analysis(self, monkeypatch, capsys, tmp_path):
        code, _, sent = self._send(monkeypatch, capsys, tmp_path, {"action": "status", "payload": {"analysis_id": "a1"}})
        assert code == 0
        assert (sent[0]["method"], sent[0]["path"], sent[0]["body"]) == ("GET", "/v1/workspaces/ws1/analyses/a1", None)

    def test_action_posts_to_its_own_operation(self, monkeypatch, capsys, tmp_path):
        payload = {"analysis_id": "a1", "attempt_id": "p1", "source_ids": ["s1"]}
        code, _, sent = self._send(monkeypatch, capsys, tmp_path, {"action": "context", "payload": payload})
        assert code == 0
        assert (sent[0]["method"], sent[0]["path"]) == ("POST", "/v1/workspaces/ws1/analyses/a1:context")
        assert sent[0]["body"] == {"attempt_id": "p1", "source_ids": ["s1"]}  # analysis_id 只在路径里

    @pytest.mark.parametrize("action, tail", [
        ("submit-plan", "submit-plan"), ("dispatch", "dispatch"), ("review-core", "review-core"),
        ("compute-results", "compute-results"), ("read-results", "read-results"),
        ("fetch-prepare", "fetch-prepare"), ("fetch-step", "step"), ("fetch-run", "run"), ("finish", "finish"),
    ])
    def test_every_task_action_has_an_operation(self, monkeypatch, capsys, tmp_path, action, tail):
        code, _, sent = self._send(monkeypatch, capsys, tmp_path, {"action": action, "payload": {"analysis_id": "a1"}})
        assert code == 0 and sent[0]["path"] == f"/v1/workspaces/ws1/analyses/a1:{tail}"

    def test_unknown_action_and_missing_analysis_are_usage_errors(self, monkeypatch, capsys, tmp_path):
        """参数错误不发出请求，并且说明是哪里错了。"""
        code, out, sent = self._send(monkeypatch, capsys, tmp_path, {"action": "drop", "payload": {"analysis_id": "a1"}})
        assert code == 2 and out == {"status": "error", "error": "不支持的分析动作: drop"} and sent == []
        code, out, sent = self._send(monkeypatch, capsys, tmp_path, {"action": "status", "payload": {}})
        assert code == 2 and "analysis_id" in out["error"] and sent == []


# --------------------------------------------------------------------------
# 路由表结构：命令名不变，地址全部是 /v1 的正式接口
# --------------------------------------------------------------------------
class TestRouteTable:
    def test_every_route_is_a_v1_operation(self):
        for actions in dwcli.ROUTES.values():
            for route in actions.values():
                for path in (route["path"], route.get("metadata_path", route["path"])):
                    assert path.startswith("/v1/") and "/api/" not in path, path

    def test_no_route_takes_the_old_selectors(self):
        """v1 用路径里的 source_id 认数据源；db_ref 和 db 不再出现在任何地址里。"""
        for actions in dwcli.ROUTES.values():
            for route in actions.values():
                assert "{db}" not in route["path"] and "db_ref" not in route.get("query", ())
                assert "db_ref" not in route.get("body", ()) and "workspace_id" not in route.get("query", ())

    def test_renamed_flags_stand_for_path_variables(self):
        for actions in dwcli.ROUTES.values():
            for route in actions.values():
                assert set(route.get("rename", {})) <= set(dwcli._PATH_VAR.findall(route["path"]))

    def test_parser_builds_for_every_command(self):
        parser = dwcli._build_parser()
        for group, actions in dwcli.ROUTES.items():
            for action, route in actions.items():
                opts = {s.option_strings[0] for s in parser._subparsers._group_actions[0].choices[group]
                        ._subparsers._group_actions[0].choices[action]._actions if s.option_strings}
                assert "--workspace-id" in opts, (group, action)
                assert ("--json-file" in opts) == bool(route.get("json_body")), (group, action)
                assert ("--idempotency-key" in opts) == (route["method"] == "POST"), (group, action)
                assert ("--page-token" in opts) == bool(route.get("listed")), (group, action)

    def test_datasource_bind_is_retired_with_its_old_route(self):
        assert "bind" not in dwcli.ROUTES["datasource"]
        assert "read" not in dwcli.ROUTES["datasource"]


# --------------------------------------------------------------------------
# 各命令组的地址（SKILL.md 与 ROUTES 失配是历史事故根因）
# --------------------------------------------------------------------------
class TestGroupRoutes:
    def test_datasource_management_paths(self):
        routes = dwcli.ROUTES["datasource"]
        assert routes["types"]["path"] == "/v1/data-source-types"
        assert routes["list"]["path"] == "/v1/workspaces/{workspace_id}/data-sources"
        assert routes["test"]["path"] == "/v1/workspaces/{workspace_id}/data-sources:test-connection"
        assert routes["create"] == {
            "method": "POST", "path": "/v1/workspaces/{workspace_id}/data-sources", "json_body": True,
        }

    def test_databases_live_under_a_source_catalog(self):
        base = "/v1/workspaces/{workspace_id}/data-sources/{source_id}/catalog"
        routes = dwcli.ROUTES["databases"]
        assert routes["list"]["path"] == f"{base}/schemas"
        assert routes["tables"]["path"] == f"{base}/tables"
        assert routes["table"]["path"] == f"{base}/tables/{{table}}"
        assert routes["preview"]["path"] == f"{base}/tables/{{table}}/page"
        assert routes["schema-snapshot"] == {"method": "POST", "path": f"{base}/tables:schema-snapshot", "json_body": True}

    def test_inspection_paths(self):
        routes = dwcli.ROUTES["inspection"]
        assert routes["persist"]["path"] == "/v1/workspaces/{workspace_id}/inspection-results:persist"
        assert routes["findings"]["path"] == "/v1/workspaces/{workspace_id}/inspection-findings"
        assert routes["fix-persist"]["path"] == "/v1/workspaces/{workspace_id}/inspection-fixes:persist"

    def test_dashboard_routes(self):
        routes = dwcli.ROUTES["dashboard"]
        for action in ("dimensions", "dashboards", "cards", "render", "import-from-report"):
            assert action in routes, f"dashboard.{action} missing"
        assert "metrics" not in routes and "metrics-create" not in routes  # 旧指标动作不得复活
        assert routes["dashboards-create"] == {
            "method": "POST", "path": "/v1/workspaces/{workspace_id}/dashboards", "json_body": True,
        }

    def test_metric_v2_actions(self):
        routes = dwcli.ROUTES["metric-v2"]
        assert set(routes) == {
            "recall", "list", "get", "context", "releases", "health", "queries", "import-ossie", "publish",
            "confirm", "query", "feedback", "explore", "terms", "bind-term", "unbind-term",
        }
        for action, route in routes.items():
            assert route["path"].startswith("/v1/workspaces/{workspace_id}/metrics"), action
        assert "metric" not in dwcli.ROUTES  # 旧 v1 metric 组应已删除

    def test_metric_v2_post_actions_take_json_body(self):
        for action in ("import-ossie", "publish", "confirm", "query", "feedback", "explore", "bind-term", "unbind-term"):
            assert dwcli.ROUTES["metric-v2"][action]["method"] == "POST"
            assert dwcli.ROUTES["metric-v2"][action]["json_body"] is True

    def test_term_binding_is_two_operations(self):
        routes = dwcli.ROUTES["metric-v2"]
        assert routes["bind-term"]["path"].endswith("/metrics/{metric_key}/terms:bind")
        assert routes["unbind-term"]["path"].endswith("/metrics/{metric_key}/terms:unbind")

    def test_recall_forwards_the_selected_source(self, monkeypatch, capsys):
        """服务端按 source_id 收窄候选；召回读固定 Release，release_id 走解析链。"""
        sent = _capture(monkeypatch, _ok(candidates=[]))
        monkeypatch.setenv("JIUWENSWARM_WORKSPACE_ID", "ws1")
        monkeypatch.setenv("DATASWARM_RELEASE_ID", "rel_1")
        code, _ = _run(capsys, ["metric-v2", "recall", "--q", "支付订单数", "--limit", "5", "--source-id", "src"])
        assert code == 0
        assert sent[0]["path"] == "/v1/workspaces/ws1/metrics/recall"
        assert sent[0]["query"] == {"release_id": "rel_1", "q": "支付订单数", "limit": 5, "source_id": "src"}

    def test_queries_is_a_list_and_keeps_its_limit(self, monkeypatch, capsys):
        sent = _capture(monkeypatch, _ok(items=[], next_page_token=""))
        monkeypatch.setenv("JIUWENSWARM_WORKSPACE_ID", "ws1")
        _run(capsys, ["metric-v2", "queries", "--limit", "5"])
        assert sent[0]["path"] == "/v1/workspaces/ws1/metrics/query-log"
        assert sent[0]["query"] == {"limit": 5, "page_size": None, "page_token": None}


# --------------------------------------------------------------------------
# sql 简写 shim：模型常猜 `dwcli sql "<SQL>"` / `dwcli sql run "<SQL>"`（把 SQL
# 当位置参数），argparse 报 invalid choice。shim 重写为 `sql run --sql "<SQL>"`。
# --------------------------------------------------------------------------
class TestSqlPositionalShim:
    def test_shim_bare_sql_as_action(self):
        """`sql "SHOW DATABASES"` → `sql run --sql "SHOW DATABASES"`。"""
        assert dwcli._shim_sql_positional(["sql", "SHOW DATABASES"]) == ["sql", "run", "--sql", "SHOW DATABASES"]

    def test_shim_bare_sql_with_flags(self):
        """SQL 段与 --flag 混排：非 flag 位置段并成 SQL，flag 原样保留。"""
        assert dwcli._shim_sql_positional(
            ["sql", "SELECT 1", "--source-id", "orders", "--limit", "10"]
        ) == ["sql", "run", "--sql", "SELECT 1", "--source-id", "orders", "--limit", "10"]

    def test_shim_action_then_bare_sql(self):
        """`sql run "SELECT 1"` → `sql run --sql "SELECT 1"`。"""
        assert dwcli._shim_sql_positional(["sql", "run", "SELECT 1"]) == ["sql", "run", "--sql", "SELECT 1"]

    def test_shim_noop_on_normal_forms(self):
        """正规写法零改动：动作后无裸参数 / 已带 --sql / 非 sql 组。"""
        assert dwcli._shim_sql_positional(["sql", "run", "--sql", "SELECT 1"]) == ["sql", "run", "--sql", "SELECT 1"]
        assert dwcli._shim_sql_positional(["sql", "explain", "--sql", "SELECT 1"]) == [
            "sql", "explain", "--sql", "SELECT 1",
        ]
        assert dwcli._shim_sql_positional(["databases", "list"]) == ["databases", "list"]
        assert dwcli._shim_sql_positional(["sql", "-h"]) == ["sql", "-h"]

    def test_shim_fills_missing_action_for_flag_form(self):
        """`sql --sql "<SQL>"` 漏写动作 → 补 run（模型高频形态）。"""
        assert dwcli._shim_sql_positional(["sql", "--sql", "SELECT 1"]) == ["sql", "run", "--sql", "SELECT 1"]
        assert dwcli._shim_sql_positional(["sql", "--sql", "SELECT 1", "--source-id", "sqlite://x"]) == [
            "sql", "run", "--sql", "SELECT 1", "--source-id", "sqlite://x",
        ]

    def test_end_to_end_bare_sql_reaches_the_source_operation(self, monkeypatch, capsys):
        """端到端：`sql "SHOW DATABASES"` 经 main 走到数据源上的 sql:execute。"""
        sent = _capture(monkeypatch, _ok(rows=[], columns=[]))
        monkeypatch.setenv("JIUWENSWARM_WORKSPACE_ID", "ws1")
        code, out = _run(capsys, ["sql", "SHOW DATABASES", "--source-id", "orders"])
        assert code == 0 and out == {"rows": [], "columns": []}
        assert (sent[0]["method"], sent[0]["path"], sent[0]["body"]) == (
            "POST", "/v1/workspaces/ws1/data-sources/orders/sql:execute", {"sql": "SHOW DATABASES"},
        )


# --------------------------------------------------------------------------
# 整体 JSON body（--json-file / stdin）
# --------------------------------------------------------------------------
class TestJsonBody:
    def test_parser_accepts_json_file_flag(self):
        """带 json_body 标记的命令，parser 提供 --json-file。"""
        args = dwcli._build_parser().parse_args(["databases", "schema-snapshot", "--json-file", "x.json"])
        assert args.json_file == "x.json"

    def test_parser_accepts_json_stdin_flag(self):
        args = dwcli._build_parser().parse_args(["databases", "schema-snapshot", "--json-file", "-"])
        assert args.json_file == "-"

    def test_read_json_body_from_file(self, tmp_path):
        assert dwcli._read_json_body(_json_file(tmp_path, {"tables": [{"table": "t1"}]})) == {"tables": [{"table": "t1"}]}

    def test_read_json_body_from_stdin(self, monkeypatch):
        # 真实 stdin 形态（TextIOWrapper 包字节流）：契约是 buffer 字节读 + UTF-8 解码
        monkeypatch.setattr(
            "sys.stdin", io.TextIOWrapper(io.BytesIO('{"nodes": []}'.encode("utf-8")), encoding="utf-8"),
        )
        assert dwcli._read_json_body("-") == {"nodes": []}


# --------------------------------------------------------------------------
# 编码统一（UTF-8 everywhere）：管道模式输出契约
# --------------------------------------------------------------------------
def test_stdout_is_utf8_in_pipe_mode():
    """无 TTY 管道模式下 dwcli 输出必须是 UTF-8 字节（消费者一律 decode utf-8）。

    Windows 中文系统管道 stdio 默认回落 locale（GBK）：中文 help 输出 GBK 字节，
    超出 GBK 的字符（✓/emoji）直接 UnicodeEncodeError。main() 入口的
    reconfigure 是 L2 自兜底——剥掉 PYTHONUTF8/PYTHONIOENCODING 继承后裸跑
    （dwcli 不经 dataswarm_boot，可能被任何环境调起），删掉 reconfigure 时
    本测试在中文 Windows 上必红（严格 decode 失败）；UTF-8 平台恒绿
    （验证正确性，鉴别力在 Windows）。
    """
    env = {k: v for k, v in os.environ.items() if k not in ("PYTHONUTF8", "PYTHONIOENCODING")}
    proc = subprocess.run(  # noqa: S603
        [sys.executable, "-m", "dwcli"], capture_output=True, timeout=120, env=env,
    )
    # 无参 → print_help + exit 2；help 文本含中文（argparse help 描述）
    text = proc.stdout.decode("utf-8")  # 严格模式：GBK 字节在此抛 UnicodeDecodeError
    assert "\ufffd" not in text
    assert "usage" in text or "用法" in text


def test_knowledge_engine_endpoint_precedes_legacy_port(monkeypatch):
    for name in ("DWAGENT_BASE", "DATASWARM_ENGINE_URL", "DATASWARM_ENGINE_PORT", "API_PORT",
                 "WEB_API_PORT", "JIUWENSWARM_WEB_API_PORT"):
        monkeypatch.delenv(name, raising=False)
    assert dwcli._resolve_default_base() == "http://127.0.0.1:30003"
    monkeypatch.setenv("WEB_API_PORT", "18080")
    monkeypatch.setenv("DATASWARM_ENGINE_PORT", "31111")
    assert dwcli._resolve_default_base() == "http://127.0.0.1:31111"
    monkeypatch.setenv("DATASWARM_ENGINE_URL", "https://example.invalid/engine/")
    assert dwcli._resolve_default_base() == "https://example.invalid/engine"
    monkeypatch.setenv("DWAGENT_BASE", "http://127.0.0.1:32222")
    assert dwcli._resolve_default_base() == "http://127.0.0.1:32222"


# --------------------------------------------------------------------------
# 消费类命令的 release 解析链（--release-id > env > 本机 active）
# --------------------------------------------------------------------------
class TestReleaseResolutionChain:
    """`glossary resolve` 消费语义内容。解析链两级（F_44）：显式 --release-id >
    env DATASWARM_RELEASE_ID（会话链注入的绑定版本）。都不带时不注入 release_id，
    按无版本活读调用（个人实例默认 live；企业实例 DATASWARM_REQUIRE_RELEASE 由
    引擎拒绝）——不再读本机 active Release。"""

    def _fake(self, monkeypatch):
        sent = []

        def fake(method, path, query=None, body=None, base="", idempotency_key=None):
            sent.append({"method": method, "path": path, "query": dict(query or {})})
            return {"status": "ok", "data": {"matches": [], "degraded": True}}

        monkeypatch.setattr(dwcli, "_call_api", fake)
        return sent

    def test_explicit_flag_wins(self, capsys, monkeypatch):
        monkeypatch.setenv("DATASWARM_RELEASE_ID", "rel_env")
        monkeypatch.setenv(dwcli._WORKSPACE_ENV, "ws-1")
        sent = self._fake(monkeypatch)
        code, out = _run(capsys, ["glossary", "resolve", "--q", "x", "--release-id", "rel_flag"])
        assert code == 0 and out["degraded"] is True
        assert sent == [{
            "method": "GET", "path": "/v1/workspaces/ws-1/glossary:resolve",
            "query": {"release_id": "rel_flag", "q": "x", "limit": None},
        }]

    def test_env_backfills_when_flag_absent(self, capsys, monkeypatch):
        monkeypatch.setenv("DATASWARM_RELEASE_ID", "rel_env")
        monkeypatch.setenv(dwcli._WORKSPACE_ENV, "ws-1")
        sent = self._fake(monkeypatch)
        code, _out = _run(capsys, ["glossary", "resolve", "--q", "x"])
        assert code == 0
        assert sent[0]["query"]["release_id"] == "rel_env"

    def test_absent_release_consumes_live_without_active_read(self, capsys, monkeypatch):
        """都不带时不读本机 active、也不报错：不带 release_id 直接调用（活读与否由引擎决定）。"""
        monkeypatch.delenv("DATASWARM_RELEASE_ID", raising=False)
        monkeypatch.setenv(dwcli._WORKSPACE_ENV, "ws-1")
        sent = self._fake(monkeypatch)
        code, out = _run(capsys, ["glossary", "resolve", "--q", "x"])
        assert code == 0 and out["degraded"] is True
        assert sent == [{
            "method": "GET", "path": "/v1/workspaces/ws-1/glossary:resolve",
            "query": {"release_id": None, "q": "x", "limit": None},
        }]

    def _fake_body(self, monkeypatch):
        sent = []

        def fake(method, path, query=None, body=None, base="", idempotency_key=None):
            sent.append({"method": method, "path": path, "query": dict(query or {}), "body": body})
            return {"status": "ok", "data": {"sql": "SELECT 1", "release_id": "rel_x"}}

        monkeypatch.setattr(dwcli, "_call_api", fake)
        return sent

    def test_json_body_command_gets_release_id_in_its_body(self, capsys, monkeypatch, tmp_path):
        """metric-v2 query/explore 的 release_id 写在 JSON 正文里（接口不接受查询参数）。"""
        monkeypatch.setenv("DATASWARM_RELEASE_ID", "rel_env")
        monkeypatch.setenv(dwcli._WORKSPACE_ENV, "ws-1")
        sent = self._fake_body(monkeypatch)
        body_file = _json_file(tmp_path, {"metrics": ["commerce.gmv"], "compile_only": True})
        code, _out = _run(capsys, ["metric-v2", "query", "--json-file", body_file])
        assert code == 0
        call_record = sent[0]
        assert call_record["path"] == "/v1/workspaces/ws-1/metrics:query"
        assert call_record["query"] == {}
        assert call_record["body"]["release_id"] == "rel_env"
        assert call_record["body"]["metrics"] == ["commerce.gmv"]

    def test_json_body_command_consumes_live_when_no_release(self, capsys, monkeypatch, tmp_path):
        """会话没注入版本时不写 release_id：按无版本活读调用（F_44）。"""
        monkeypatch.delenv("DATASWARM_RELEASE_ID", raising=False)
        monkeypatch.setenv(dwcli._WORKSPACE_ENV, "ws-1")
        sent = self._fake_body(monkeypatch)
        body_file = _json_file(tmp_path, {"metrics": ["commerce.gmv"], "compile_only": True})
        code, _out = _run(capsys, ["metric-v2", "query", "--json-file", body_file])
        assert code == 0
        assert sent[0]["path"] == "/v1/workspaces/ws-1/metrics:query"
        assert sent[0]["body"].get("release_id") is None

    def test_json_body_command_explicit_flag_wins(self, capsys, monkeypatch, tmp_path):
        monkeypatch.setenv("DATASWARM_RELEASE_ID", "rel_env")
        monkeypatch.setenv(dwcli._WORKSPACE_ENV, "ws-1")
        sent = self._fake_body(monkeypatch)
        body_file = _json_file(tmp_path, {"question": "各区域成交额"})
        code, _out = _run(capsys, ["metric-v2", "explore", "--json-file", body_file, "--release-id", "rel_flag"])
        assert code == 0
        call_record = sent[0]
        assert call_record["path"] == "/v1/workspaces/ws-1/metrics:explore"
        assert call_record["body"]["release_id"] == "rel_flag"

    def test_metric_context_takes_release_id_as_query(self, capsys, monkeypatch):
        monkeypatch.setenv("DATASWARM_RELEASE_ID", "rel_env")
        monkeypatch.setenv(dwcli._WORKSPACE_ENV, "ws-1")
        sent = self._fake(monkeypatch)
        code, _out = _run(capsys, ["metric-v2", "context", "--key", "commerce.gmv"])
        assert code == 0
        assert sent[0]["path"] == "/v1/workspaces/ws-1/metrics/commerce.gmv/context"
        assert sent[0]["query"] == {"release_id": "rel_env"}
