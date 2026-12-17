# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""dwcli 扩展单测（方案 §六：task/workflow/instance group + IO 协议 + 退出码 + instance wait）。

新功能档 TDD：跑前应为红（ROUTES 无编排 group、无 @file 协议、无 wait、退出码不区分），
实现后转绿。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys

import pytest

import dwcli.main as dwcli



# --------------------------------------------------------------------------
# @file workspace-id 解析链（env > argparse 嵌套 default 陷阱回归）
# --------------------------------------------------------------------------
class TestWorkspaceIdChain:
    """全局 --workspace-id 从 env JIUWENSWARM_WORKSPACE_ID 取 default；
    子命令级同名参数必须用 SUPPRESS，否则 default=None 会覆盖全局解析值
    （bash 注入的 env 永远到不了 _emit._workspace_id）。"""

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
# @file 前缀解析（§6.1：结构化参数走文件）
# --------------------------------------------------------------------------
class TestAtFileProtocol:
    def test_resolve_plain_value(self):
        assert dwcli._resolve_value("hello") == "hello"

    def test_resolve_at_file_json(self, tmp_path):
        f = tmp_path / "nodes.json"
        f.write_text(json.dumps([{"task_id": "t1"}]), encoding="utf-8")
        assert dwcli._resolve_value(f"@{f}") == [{"task_id": "t1"}]

    def test_resolve_at_file_missing_raises(self, tmp_path):
        with pytest.raises(FileNotFoundError):
            dwcli._resolve_value(f"@{tmp_path}/nope.json")

    def test_resolve_at_file_invalid_json_raises(self, tmp_path):
        f = tmp_path / "bad.json"
        f.write_text("not json", encoding="utf-8")
        with pytest.raises(ValueError):
            dwcli._resolve_value(f"@{f}")


# --------------------------------------------------------------------------
# int 参数类型转换（§6.1）
# --------------------------------------------------------------------------
class TestTypeConversion:
    INT_QUERY_PARAMS = {"limit", "offset", "top_k", "sample_rows", "interval", "timeout"}

    def test_int_params_converted(self):
        assert dwcli._convert_ints({"limit": "5", "offset": "0"}, self.INT_QUERY_PARAMS) \
            == {"limit": 5, "offset": 0}

    def test_non_int_value_kept(self):
        assert dwcli._convert_ints({"ref_type": "task"}, self.INT_QUERY_PARAMS) \
            == {"ref_type": "task"}

    def test_invalid_int_raises_value_error(self):
        with pytest.raises(ValueError):
            dwcli._convert_ints({"limit": "abc"}, self.INT_QUERY_PARAMS)


# --------------------------------------------------------------------------
# 退出码映射（§6.1：0 成功 / 1 业务失败 / 2 连接错误）
# --------------------------------------------------------------------------
class TestExitCodes:
    def _run_main(self, monkeypatch, api_result, argv):
        monkeypatch.setattr(dwcli, "_call_api", lambda *a, **kw: api_result)
        with pytest.raises(SystemExit) as exc:
            dwcli.main(argv)
        return exc.value.code

    def test_success_exit_0(self, monkeypatch):
        code = self._run_main(monkeypatch,
                              {"datasources": []},
                              ["datasource", "list"])
        assert code == 0

    def test_http_error_exit_1(self, monkeypatch):
        code = self._run_main(monkeypatch,
                              {"status": "error", "http_code": 500, "error": "boom"},
                              ["datasource", "list"])
        assert code == 1

    def test_connection_error_exit_2(self, monkeypatch):
        code = self._run_main(monkeypatch,
                              {"status": "error", "error": "connection failed: refused",
                               "hint": "is the web server running"},
                              ["datasource", "list"])
        assert code == 2



# --------------------------------------------------------------------------
# workspace 注入收敛（_call_api 层兜底）
# 回归：多工作空间环境 instance wait 漏传 workspace → 服务端 400
# WORKSPACE_CONTEXT_REQUIRED，Agent 调试工作流时反复重试失败（2026-09-15）。
# wait/json_body 等特判分支不经过通用 query 组装，注入必须收敛到 _call_api。
# --------------------------------------------------------------------------
class TestCallApiWorkspaceInjection:
    @pytest.fixture(autouse=True)
    def _clean_ws_attr(self):
        yield
        dwcli._ACTIVE_WORKSPACE_ID = None

    @staticmethod
    def _capture_url(monkeypatch, payload='{"ok": true}'):
        captured = {}

        class FakeResp:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return payload.encode("utf-8")

        def fake_urlopen(req, timeout=30):
            captured["url"] = req.full_url
            return FakeResp()

        monkeypatch.setattr(dwcli.urllib.request, "urlopen", fake_urlopen)
        return captured

    def test_explicit_query_not_overridden(self, monkeypatch):
        """调用方显式携带的 workspace 优先，兜底不覆盖。"""
        captured = self._capture_url(monkeypatch)
        monkeypatch.setattr(dwcli, "_ACTIVE_WORKSPACE_ID", "bank")
        dwcli._call_api("GET", "/orchestration/instances/i1",
                        query_params={"workspace_id": "default"})
        assert "workspace_id=default" in captured["url"]
        assert "bank" not in captured["url"]

    def test_no_workspace_no_injection(self, monkeypatch):
        """单工作空间（无 workspace 解析值）不加 query，保持原行为。"""
        captured = self._capture_url(monkeypatch)
        monkeypatch.setattr(dwcli, "_ACTIVE_WORKSPACE_ID", None)
        dwcli._call_api("GET", "/orchestration/instances/i1")
        assert "workspace_id" not in captured["url"]

    def test_absolute_path_not_injected(self, monkeypatch):
        """absolute_path 路由沿用通用分支的"不注入"约定。"""
        captured = self._capture_url(monkeypatch)
        monkeypatch.setattr(dwcli, "_ACTIVE_WORKSPACE_ID", "bank")
        dwcli._call_api("GET", "/api/inspection/persist", absolute_path=True)
        assert "workspace_id" not in captured["url"]

    def test_http_error_payload_echoes_sent_query(self, monkeypatch):
        """HTTP 错误载荷回显请求实际携带的 query：stderr 横幅只反映本地 env
        解析结果，不等于请求参数（Agent 曾据此误判参数已生效而反复重试）。"""
        import io
        import urllib.error

        def fake_urlopen(req, timeout=30):
            raise urllib.error.HTTPError(
                req.full_url, 400, "Bad Request", {},
                io.BytesIO(json.dumps(
                    {"error": "WORKSPACE_CONTEXT_REQUIRED"}).encode("utf-8")))

        monkeypatch.setattr(dwcli.urllib.request, "urlopen", fake_urlopen)
        monkeypatch.setattr(dwcli, "_ACTIVE_WORKSPACE_ID", "bank")
        result = dwcli._call_api("GET", "/orchestration/instances/i1")
        assert result["sent_query"] == {"workspace_id": "bank"}
        assert result["error"] == "WORKSPACE_CONTEXT_REQUIRED"


# --------------------------------------------------------------------------
# 整体 JSON body（--json-file / stdin）
# --------------------------------------------------------------------------
class TestJsonBody:
    def test_parser_accepts_json_file_flag(self, capsys):
        """带 json_body 标记的命令，parser 提供 --json-file。"""
        parser = dwcli._build_parser()
        argv = ["databases", "schema-snapshot", "--json-file", "x.json"]
        # 不真正调 API，只验证 parse 通过（x.json 不存在也没关系，读取在 main）
        args = parser.parse_args(argv)
        assert args.json_file == "x.json"

    def test_parser_accepts_json_stdin_flag(self):
        parser = dwcli._build_parser()
        args = parser.parse_args(["databases", "schema-snapshot", "--json-file", "-"])
        assert args.json_file == "-"

    def test_read_json_body_from_file(self, tmp_path):
        f = tmp_path / "nodes.json"
        f.write_text(json.dumps({"nodes": [{"task_id": "t1"}]}), encoding="utf-8")
        out = dwcli._read_json_body(f.as_posix())
        assert out == {"nodes": [{"task_id": "t1"}]}

    def test_read_json_body_from_stdin(self, monkeypatch):
        import io
        # 真实 stdin 形态（TextIOWrapper 包字节流）：契约是 buffer 字节读 + UTF-8 解码
        monkeypatch.setattr(
            "sys.stdin",
            io.TextIOWrapper(io.BytesIO('{"nodes": []}'.encode("utf-8")), encoding="utf-8"),
        )
        out = dwcli._read_json_body("-")
        assert out == {"nodes": []}


# --------------------------------------------------------------------------
# 批次 2 新 group：databases schema-snapshot / inspection
# --------------------------------------------------------------------------
class TestBatch2Groups:
    def test_databases_schema_snapshot_route(self):
        r = dwcli.ROUTES["databases"]["schema-snapshot"]
        assert r["method"] == "POST"
        assert r["path"] == "/databases/schema-snapshot"
        assert r.get("json_body") is True

    def test_inspection_group_exists(self):
        acts = dwcli.ROUTES["inspection"]
        for a in ("persist", "findings", "fix-persist"):
            assert a in acts, f"inspection.{a} missing"

    def test_inspection_paths(self):
        r = dwcli.ROUTES["inspection"]
        assert r["persist"]["path"] == "/api/inspection/persist"
        assert r["findings"]["path"] == "/api/inspection/findings"
        assert r["fix-persist"]["path"] == "/api/inspection/fix/persist"


class TestBatch2MoreGroups:
    def test_dashboard_group_exists(self):
        acts = dwcli.ROUTES["dashboard"]
        for a in ("dimensions", "dashboards", "cards", "render", "import-from-report"):
            assert a in acts, f"dashboard.{a} missing"

    def test_dashboard_has_no_legacy_metric_actions(self):
        """旧指标动作（/dashboard/metrics）已随旧指标体系退役，不得复活。"""
        acts = dwcli.ROUTES["dashboard"]
        assert "metrics" not in acts
        assert "metrics-create" not in acts


    def test_dashboard_create_routes(self):
        r = dwcli.ROUTES["dashboard"]
        assert r["dashboards-create"]["method"] == "POST"
        assert r["dashboards-create"]["path"] == "/dashboard/dashboards"
        assert r["dashboards-create"].get("json_body") is True



# --------------------------------------------------------------------------
# --sql-file / --code-file：多行 SQL/代码从文件读原文（避免 shell 引号拆散，
# Windows cmd 会把跨行参数拆散报 unrecognized arguments，统一走文件通道）
# --------------------------------------------------------------------------
class TestTextFileProtocol:
    def _run_main(self, monkeypatch, argv):
        captured = {}

        def fake_call(method, path, query=None, body=None, base="", **kwargs):
            captured["body"] = body
            return {"ok": True}

        monkeypatch.setattr(dwcli, "_call_api", fake_call)
        with pytest.raises(SystemExit):
            dwcli.main(argv)
        return captured

    def test_parser_accepts_sql_file_flag(self):
        parser = dwcli._build_parser()
        args = parser.parse_args(
            ["sql", "run", "--db-ref", "doris://x", "--sql-file", "a.sql"]
        )
        assert args.sql_file == "a.sql"

    def test_sql_file_reads_raw_multiline(self, monkeypatch, tmp_path):
        f = tmp_path / "create.sql"
        f.write_text(
            "SELECT *\n  FROM t\n  WHERE id = 1",
            encoding="utf-8",
        )
        cap = self._run_main(
            monkeypatch,
            ["sql", "run", "--db-ref", "doris://x", "--sql-file", f.as_posix()],
        )
        assert cap["body"]["sql"] == "SELECT *\n  FROM t\n  WHERE id = 1"

    def test_sql_file_missing_exits_2(self, monkeypatch, tmp_path, capsys):
        with pytest.raises(SystemExit) as exc:
            dwcli.main(
                ["sql", "run", "--db-ref", "doris://x", "--sql-file", f"{tmp_path}/nope.sql"]
            )
        assert exc.value.code == 2
        err = capsys.readouterr().out
        assert "读取" in err and "--sql-file" in err

    def test_inline_sql_wins_over_sql_file(self, monkeypatch, tmp_path):
        f = tmp_path / "x.sql"
        f.write_text("FROM FILE", encoding="utf-8")
        cap = self._run_main(
            monkeypatch,
            ["sql", "run", "--db-ref", "doris://x", "--sql", "SELECT 1", "--sql-file", f.as_posix()],
        )
        assert cap["body"]["sql"] == "SELECT 1"


# --------------------------------------------------------------------------
# databases 组 --db 缺省推导：从 --db-ref 指针取库名（doris://olist → olist），
# 对齐 dw_client.tables() 的客户端推导；--db 与 --db-ref 都缺时明确报错
# --------------------------------------------------------------------------
class TestDbInference:
    def _run_main(self, monkeypatch, argv):
        captured = {}

        def fake_call(method, path, query=None, body=None, base="", **kwargs):
            captured["method"] = method
            captured["path"] = path
            captured["query"] = query
            return {"tables": [], "table_count": 0}

        monkeypatch.setattr(dwcli, "_call_api", fake_call)
        with pytest.raises(SystemExit):
            dwcli.main(argv)
        return captured

    def test_tables_use_explicit_source(self, monkeypatch):
        cap = self._run_main(
            monkeypatch,
            ["databases", "tables", "--source-id", "orders"],
        )
        assert cap["path"] == "/databases/source/tables"
        assert cap["query"]["source_id"] == "orders"
        assert "db_ref" not in cap["query"]

    def test_table_detail_uses_explicit_source(self, monkeypatch):
        cap = self._run_main(
            monkeypatch,
            ["databases", "table", "--source-id", "orders", "--table", "olist_orders"],
        )
        assert cap["path"] == "/databases/source/tables/olist_orders"

    def test_preview_uses_explicit_source(self, monkeypatch):
        cap = self._run_main(
            monkeypatch,
            ["databases", "preview", "--source-id", "orders", "--table", "olist_orders"],
        )
        assert cap["path"] == "/databases/source/tables/olist_orders/preview"


# --------------------------------------------------------------------------
# sql 简写 shim：模型常猜 `dwcli sql "<SQL>"` / `dwcli sql run "<SQL>"`（把 SQL
# 当位置参数），argparse 报 invalid choice。shim 重写为 `sql run --sql "<SQL>"`。
# --------------------------------------------------------------------------
class TestSqlPositionalShim:
    def test_shim_bare_sql_as_action(self):
        """`sql "SHOW DATABASES"` → `sql run --sql "SHOW DATABASES"`。"""
        assert dwcli._shim_sql_positional(["sql", "SHOW DATABASES"]) == \
            ["sql", "run", "--sql", "SHOW DATABASES"]

    def test_shim_bare_sql_with_flags(self):
        """SQL 段与 --flag 混排：非 flag 位置段并成 SQL，flag 原样保留。"""
        assert dwcli._shim_sql_positional(
            ["sql", "SELECT 1", "--db-ref", "doris://x", "--limit", "10"]
        ) == ["sql", "run", "--sql", "SELECT 1", "--db-ref", "doris://x", "--limit", "10"]

    def test_shim_action_then_bare_sql(self):
        """`sql run "SELECT 1"` → `sql run --sql "SELECT 1"`。"""
        assert dwcli._shim_sql_positional(["sql", "run", "SELECT 1"]) == \
            ["sql", "run", "--sql", "SELECT 1"]

    def test_shim_noop_on_normal_forms(self):
        """正规写法零改动：动作后无裸参数 / 已带 --sql / 非 sql 组。"""
        assert dwcli._shim_sql_positional(["sql", "run", "--sql", "SELECT 1"]) == \
            ["sql", "run", "--sql", "SELECT 1"]
        assert dwcli._shim_sql_positional(["sql", "explain", "--sql", "SELECT 1"]) == \
            ["sql", "explain", "--sql", "SELECT 1"]
        assert dwcli._shim_sql_positional(["databases", "list"]) == ["databases", "list"]
        assert dwcli._shim_sql_positional(["sql", "-h"]) == ["sql", "-h"]

    def test_shim_fills_missing_action_for_flag_form(self):
        """`sql --sql "<SQL>"` 漏写动作 → 补 run（模型高频形态）。"""
        assert dwcli._shim_sql_positional(["sql", "--sql", "SELECT 1"]) == \
            ["sql", "run", "--sql", "SELECT 1"]
        assert dwcli._shim_sql_positional(
            ["sql", "--sql", "SELECT 1", "--db-ref", "sqlite://x"]) == \
            ["sql", "run", "--sql", "SELECT 1", "--db-ref", "sqlite://x"]

    def test_end_to_end_bare_sql_reaches_api(self, monkeypatch):
        """端到端：`sql "SHOW DATABASES"` 经 main 走到 POST /sql/run。"""
        captured = {}

        def fake_call(method, path, query=None, body=None, base="", **kwargs):
            captured.update(method=method, path=path, body=body)
            return {"ok": True, "rows": []}

        monkeypatch.setattr(dwcli, "_call_api", fake_call)
        with pytest.raises(SystemExit) as exc:
            dwcli.main(["sql", "SHOW DATABASES", "--source-id", "orders"])
        assert exc.value.code == 0
        assert captured["method"] == "POST" and captured["path"] == "/sql/run"
        assert captured["body"]["sql"] == "SHOW DATABASES"
        assert captured["body"]["source_id"] == "orders"
        assert "db_ref" not in captured["body"]


# --------------------------------------------------------------------------
# datasource 管理路由（dw-datasource-onboarding skill）：types/list/test/create/bind
# --------------------------------------------------------------------------
class TestDatasourceMgmtRoutes:
    def test_datasource_mgmt_actions_exist(self):
        acts = dwcli.ROUTES["datasource"]
        for a in ("types", "list", "test", "create", "bind"):
            assert a in acts, f"datasource.{a} missing"

    def test_datasource_mgmt_paths(self):
        r = dwcli.ROUTES["datasource"]
        assert r["types"]["method"] == "GET" and r["types"]["path"] == "/datasource/types"
        assert r["list"]["method"] == "GET" and r["list"]["path"] == "/datasource/list"
        for a in ("test", "create", "bind"):
            assert r[a]["method"] == "POST" and r[a]["path"] == f"/datasource/{a}"
            assert r[a].get("json_body") is True

    def test_create_json_body_reaches_api(self, monkeypatch, tmp_path):
        """`datasource create --json-file` 整体 body 透传 POST /datasource/create。"""
        captured = {}

        def fake_call(method, path, query=None, body=None, base="", **kwargs):
            captured.update(method=method, path=path, body=body)
            return {"ok": True, "source_id": "csv_orders"}

        monkeypatch.setattr(dwcli, "_call_api", fake_call)
        spec = tmp_path / "create.json"
        spec.write_text(json.dumps({"source_id": "csv_orders", "type": "csv",
                                    "path": "D:/data/orders"}), encoding="utf-8")
        with pytest.raises(SystemExit) as exc:
            dwcli.main(["datasource", "create", "--json-file", spec.as_posix()])
        assert exc.value.code == 0
        assert captured["method"] == "POST" and captured["path"] == "/datasource/create"
        assert captured["body"]["type"] == "csv"

    def test_create_workspace_id_injected_from_env(self, monkeypatch, tmp_path):
        """json_body 命令：env JIUWENSWARM_WORKSPACE_ID 自动注入 body（setdefault）。"""
        captured = {}

        def fake_call(method, path, query=None, body=None, base="", **kwargs):
            captured.update(method=method, path=path, body=body)
            return {"ok": True}

        monkeypatch.setattr(dwcli, "_call_api", fake_call)
        monkeypatch.setenv("JIUWENSWARM_WORKSPACE_ID", "ws_bank")
        spec = tmp_path / "create.json"
        spec.write_text(json.dumps({"source_id": "s1", "type": "csv", "path": "D:/d"}),
                        encoding="utf-8")
        with pytest.raises(SystemExit):
            dwcli.main(["datasource", "create", "--json-file", spec.as_posix()])
        assert captured["body"]["workspace_id"] == "ws_bank"

    def test_create_explicit_workspace_id_wins(self, monkeypatch, tmp_path):
        """body 显式带 workspace_id 时不被 env 覆盖（setdefault 语义）。"""
        captured = {}

        def fake_call(method, path, query=None, body=None, base="", **kwargs):
            captured.update(method=method, path=path, body=body)
            return {"ok": True}

        monkeypatch.setattr(dwcli, "_call_api", fake_call)
        monkeypatch.setenv("JIUWENSWARM_WORKSPACE_ID", "ws_env")
        spec = tmp_path / "create.json"
        spec.write_text(json.dumps({"source_id": "s1", "type": "csv", "path": "D:/d",
                                    "workspace_id": "ws_explicit"}), encoding="utf-8")
        with pytest.raises(SystemExit):
            dwcli.main(["datasource", "create", "--json-file", spec.as_posix()])
        assert captured["body"]["workspace_id"] == "ws_explicit"

    def test_list_passes_workspace_query(self, monkeypatch):
        captured = {}

        def fake_call(method, path, query=None, body=None, base="", **kwargs):
            captured.update(method=method, path=path, query=query)
            return {"ok": True, "datasources": []}

        monkeypatch.setattr(dwcli, "_call_api", fake_call)
        monkeypatch.setenv("JIUWENSWARM_WORKSPACE_ID", "ws_bank")
        with pytest.raises(SystemExit) as exc:
            dwcli.main(["datasource", "list"])
        assert exc.value.code == 0
        assert captured["method"] == "GET" and captured["path"] == "/datasource/list"
        assert captured["query"]["workspace_id"] == "ws_bank"


class TestMetricV2Routes:
    """指标语义层 V2 路由组：结构契约（SKILL.md 与 ROUTES 失配是历史事故根因）。"""

    def test_group_exists_with_all_actions(self):
        acts = dwcli.ROUTES["metric-v2"]
        assert set(acts) == {
            "recall", "list", "get", "context", "releases", "health", "queries",
            "import-ossie", "publish", "confirm", "query", "feedback",
            "explore", "terms", "bind-term",
        }

    def test_paths_live_under_v2_namespace(self):
        """全部路径必须在 /metrics/v2/ 下；旧 v1 metric 组已退役不得复活。"""
        for action, route in dwcli.ROUTES["metric-v2"].items():
            assert route["path"].startswith("/metrics/v2/"), f"{action}: {route['path']}"
        assert "metric" not in dwcli.ROUTES, "旧 v1 metric 组应已删除"

    def test_post_actions_take_json_body(self):
        for action in ("import-ossie", "publish", "confirm", "query",
                       "feedback", "explore", "bind-term"):
            assert dwcli.ROUTES["metric-v2"][action]["method"] == "POST"
            assert dwcli.ROUTES["metric-v2"][action].get("json_body") is True

    def test_path_vars_declared(self):
        assert dwcli.ROUTES["metric-v2"]["get"]["path_vars"] == ["key"]
        assert dwcli.ROUTES["metric-v2"]["confirm"]["path_vars"] == ["id"]
        assert dwcli.ROUTES["metric-v2"]["feedback"]["path_vars"] == ["id"]

    def test_recall_forwards_the_selected_source(self, monkeypatch):
        """服务端要求 source_id；白名单漏掉它时，取数技能里的指标召回会一直失败。"""
        captured = {}

        def fake_call(method, path, query=None, body=None, base="", **kwargs):
            captured.update(method=method, path=path, query=query)
            return {"ok": True, "candidates": []}

        monkeypatch.setattr(dwcli, "_call_api", fake_call)
        with pytest.raises(SystemExit) as exc:
            dwcli.main(["metric-v2", "recall", "--q", "支付订单数", "--limit", "5", "--source-id", "src"])
        assert exc.value.code == 0
        assert captured["method"] == "GET" and captured["path"] == "/metrics/v2/recall"
        assert captured["query"]["source_id"] == "src"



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
    env = {k: v for k, v in os.environ.items()
           if k not in ("PYTHONUTF8", "PYTHONIOENCODING")}
    proc = subprocess.run(  # noqa: S603
        [sys.executable, "-m", "dwcli"],
        capture_output=True, timeout=120, env=env,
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
