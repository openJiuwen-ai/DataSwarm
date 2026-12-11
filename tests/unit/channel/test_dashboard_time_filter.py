# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""BI 看板时间过滤单测。"""
from __future__ import annotations

import json

import pytest

from dataswarm.knowledge.engine.dashboard import db as dash_db
from tests.unit.channel.conftest import SOURCE_ID, authorize_source


def test_apply_time_range_replaces_both_placeholders():
    sql = "SELECT * FROM t WHERE dt BETWEEN {{time_start}} AND {{time_end}}"
    out = dash_db._apply_time_range(sql, ("2026-08-01", "2026-08-29"))
    assert out == "SELECT * FROM t WHERE dt BETWEEN '2026-08-01' AND '2026-08-29'"


def test_apply_time_range_no_placeholder_returns_unchanged():
    sql = "SELECT * FROM t"
    assert dash_db._apply_time_range(sql, ("2026-08-01", "2026-08-29")) == sql


def test_apply_time_range_only_one_placeholder():
    sql = "SELECT * FROM t WHERE dt >= {{time_start}}"
    out = dash_db._apply_time_range(sql, ("2026-08-01", "2026-08-29"))
    assert out == "SELECT * FROM t WHERE dt >= '2026-08-01'"


def test_apply_time_range_none_returns_unchanged():
    sql = "SELECT * FROM t WHERE dt BETWEEN {{time_start}} AND {{time_end}}"
    assert dash_db._apply_time_range(sql, None) == sql


def test_apply_time_range_none_sql_returns_none():
    assert dash_db._apply_time_range(None, ("2026-08-01", "2026-08-29")) is None


def test_apply_time_range_invalid_date_raises():
    sql = "SELECT * FROM t WHERE dt >= {{time_start}}"
    with pytest.raises(ValueError, match="invalid date format"):
        dash_db._apply_time_range(sql, ("2026/08/01", "2026-08-29"))


def test_apply_time_range_inject_attempt_safe():
    # 日期含 SQL 注入尝试：正则应拒绝
    sql = "SELECT * FROM t WHERE dt >= {{time_start}}"
    with pytest.raises(ValueError):
        dash_db._apply_time_range(sql, ("2026-08-01'; DROP TABLE t;--", "2026-08-29"))


def _bootstrap_sqlite_db(tmp_path, monkeypatch):
    """把 dashboard db 指向临时 sqlite，并建表 + 塞一张含占位符的卡片。

    返回 (dash_db_mod, db_ref)：db_ref 供用例构造同库 datasource_ref。"""
    db_file = tmp_path / "meta.db"
    db_ref = f"sqlite://{db_file}"
    monkeypatch.setenv("JIUWENSWARM_ORCH_DB", db_ref)
    # 重新加载 db 模块的 META_DB_REF / _is_sqlite
    import importlib
    import dataswarm.knowledge.engine.common.meta_db as orch_db
    importlib.reload(orch_db)
    # pin 单空间上下文（业务/元库都指向临时 sqlite）：多空间环境下
    # _connect → current_workspace → resolve 会抛 WorkspaceContextRequired；
    # render 链 validate_ref_in_workspace(None, ...) 也要求 datasource_ref
    # 命中某个工作空间——二者都由 _workspace_records 替身一并解决。
    from dataswarm.knowledge.engine.common import workspace_context as wctx

    ctx = wctx.WorkspaceContext("ws_test", "测试", db_ref, db_ref)
    monkeypatch.setattr(wctx, "_workspace_records", lambda: [ctx])
    # 卡片的 SQL 要经过数据源授权：登记数据源 orders 指向同一个 sqlite 文件
    authorize_source(monkeypatch, db_ref)
    import dataswarm.knowledge.engine.dashboard.db as dash_db_mod
    importlib.reload(dash_db_mod)
    dash_db_mod.init_db()
    # 塞一张卡片：SQL 含占位符
    dash_db_mod.create_dashboard({"dashboard_id": "d_test", "name": "t"})
    dash_db_mod.create_card("d_test", {
        "card_id": "c_test",
        "title": "test card",
        "card_type": "chart",
        "chart_spec": {"type": "bar", "x": "dt", "y": "pv"},
        "sql_query": "SELECT '2026-08-15' AS dt, 100 AS pv WHERE '2026-08-15' BETWEEN {{time_start}} AND {{time_end}}",
        "source_id": SOURCE_ID,
    })
    return dash_db_mod, db_ref


def test_render_card_with_time_range_returns_data(tmp_path, monkeypatch):
    m, db_ref = _bootstrap_sqlite_db(tmp_path, monkeypatch)
    r = m.render_card("c_test", time_range=("2026-08-01", "2026-08-29"))
    assert r is not None
    assert r.get("error") is None
    opt = r.get("echarts_option")
    assert opt is not None  # 有图表数据


def _option_series(option):
    """charts.options.chart_option 返回扁平结构 {..., series: [...]}；
    兼容旧的响应式结构 {baseOption: {..., series: [...]}}。"""
    if not isinstance(option, dict):
        return []
    if "series" in option:
        return option["series"] or []
    base = option.get("baseOption") or {}
    return base.get("series") or []


def test_render_card_different_time_range_changes_result(tmp_path, monkeypatch):
    m, db_ref = _bootstrap_sqlite_db(tmp_path, monkeypatch)
    # 范围内
    r_in = m.render_card("c_test", time_range=("2026-08-01", "2026-08-29"))
    # 范围外
    r_out = m.render_card("c_test", time_range=("2026-07-01", "2026-07-15"))
    # 范围内应有数据，范围外应空
    series_in = _option_series(r_in["echarts_option"])
    series_out = _option_series(r_out["echarts_option"])
    data_in = series_in[0]["data"] if series_in else []
    data_out = series_out[0]["data"] if series_out else []
    assert len(data_in) > 0
    assert len(data_out) == 0


def test_render_card_no_time_range_uses_wide_default(tmp_path, monkeypatch):
    m, db_ref = _bootstrap_sqlite_db(tmp_path, monkeypatch)
    # 不传 time_range，占位符会被替换为极宽范围，查询不报错
    r = m.render_card("c_test")
    assert r is not None
    assert r.get("error") is None


def test_render_card_card_without_placeholder_uses_cache(tmp_path, monkeypatch):
    """无占位符卡片：第二次 render 走缓存（不重查）。

    证伪方法：第一次 render 后把该卡片 DB 里的 echarts_option 列直接
    UPDATE 成 sentinel 值。若缓存分支生效，第二次 render 会返回 sentinel
    （因为走 cached 分支）；若缓存分支被删，render 会重新执行 SQL 并把
    echarts_option 覆盖回真实查询结果（非 sentinel），断言失败。
    """
    m, db_ref = _bootstrap_sqlite_db(tmp_path, monkeypatch)
    m.create_card("d_test", {
        "card_id": "c_noplc",
        "title": "no placeholder",
        "card_type": "chart",
        "chart_spec": {"type": "bar", "x": "dt", "y": "pv"},
        "sql_query": "SELECT '2026-08-15' AS dt, 100 AS pv",
        "source_id": SOURCE_ID,
    })
    r1 = m.render_card("c_noplc", time_range=("2026-08-01", "2026-08-29"))
    assert r1 is not None

    # 直接改 DB 行的 echarts_option 为 sentinel
    sentinel = {"sentinel": "stale_cache"}
    import json as _json
    with m._write_lock:
        conn = m._connect()
        try:
            m._exec(conn,
                    "UPDATE dw_bi_dashboard_cards SET echarts_option=?, updated_at=? WHERE card_id=?",
                    (_json.dumps(sentinel, ensure_ascii=False), m._now(), "c_noplc"))
            conn.commit()
        finally:
            conn.close()

    # force_refresh=False → 走缓存，应返回 sentinel
    r2 = m.render_card("c_noplc", time_range=("2026-07-01", "2026-07-15"),
                       force_refresh=False)
    assert r2 is not None
    # 缓存命中：返回的 echarts_option 应是 sentinel（DB 里被改的值），
    # 而非重新查询得到的真实图表 option
    assert r2.get("echarts_option") == sentinel, (
        f"expected cached sentinel {sentinel!r}, got {r2.get('echarts_option')!r}"
    )

    # 反向验证：force_refresh=True 时应绕过缓存、重查覆盖 sentinel
    r3 = m.render_card("c_noplc", time_range=("2026-08-01", "2026-08-29"),
                       force_refresh=True)
    assert r3 is not None
    assert r3.get("echarts_option") != sentinel, (
        "force_refresh=True should bypass cache and overwrite sentinel"
    )


def test_render_dashboard_passes_time_range_to_cards(tmp_path, monkeypatch):
    m, db_ref = _bootstrap_sqlite_db(tmp_path, monkeypatch)
    # render_dashboard 应透传 time_range
    r = m.render_dashboard("d_test", time_range=("2026-08-01", "2026-08-29"))
    assert r is not None
    cards = r.get("cards", [])
    assert len(cards) == 1
    assert cards[0].get("error") is None


def test_render_dashboard_different_time_range_changes_cards(tmp_path, monkeypatch):
    m, db_ref = _bootstrap_sqlite_db(tmp_path, monkeypatch)
    r_in = m.render_dashboard("d_test", time_range=("2026-08-01", "2026-08-29"))
    r_out = m.render_dashboard("d_test", time_range=("2026-07-01", "2026-07-15"))
    c_in = r_in["cards"][0]["echarts_option"]
    c_out = r_out["cards"][0]["echarts_option"]
    series_in = _option_series(c_in)
    series_out = _option_series(c_out)
    data_in = series_in[0]["data"] if series_in else []
    data_out = series_out[0]["data"] if series_out else []
    assert len(data_in) > 0
    assert len(data_out) == 0


# --------------------------------------------------------------------------
# Task 4: API 层解析 time_range body
# --------------------------------------------------------------------------
class _FakeHandler:
    def __init__(self, body: dict):
        self._body = body
        self.headers = {"Content-Length": str(len(json.dumps(body)))}
        self.rfile = self._BytesBody(json.dumps(body).encode("utf-8"))
        self.status = None
        self.payload = None

    class _BytesBody:
        def __init__(self, b):
            self._b = b
            self._i = 0

        def read(self, n):
            d = self._b[self._i:self._i + n]
            self._i += n
            return d

    def _write_json(self, status, payload):
        self.status = status
        self.payload = payload


class _Parsed:
    def __init__(self, path):
        self.path = path


def test_api_render_dashboard_with_time_range(tmp_path, monkeypatch):
    import importlib
    _bootstrap_sqlite_db(tmp_path, monkeypatch)
    import dataswarm.knowledge.engine.dashboard.api as dash_api
    importlib.reload(dash_api)
    # 范围内
    h_in = _FakeHandler({"force_refresh": False, "time_range": {"start": "2026-08-01", "end": "2026-08-29"}})
    dash_api.handle_post(h_in, _Parsed("/api/dataagent/dashboard/dashboards/d_test/render"))
    assert h_in.status == 200
    # 范围外
    h_out = _FakeHandler({"force_refresh": False, "time_range": {"start": "2026-07-01", "end": "2026-07-15"}})
    dash_api.handle_post(h_out, _Parsed("/api/dataagent/dashboard/dashboards/d_test/render"))
    assert h_out.status == 200
    s_in = _option_series(h_in.payload["cards"][0]["echarts_option"])
    s_out = _option_series(h_out.payload["cards"][0]["echarts_option"])
    data_in = s_in[0]["data"] if s_in else []
    data_out = s_out[0]["data"] if s_out else []
    assert len(data_in) > 0 and len(data_out) == 0


def test_api_render_dashboard_invalid_date_returns_400(tmp_path, monkeypatch):
    import importlib
    _bootstrap_sqlite_db(tmp_path, monkeypatch)
    import dataswarm.knowledge.engine.dashboard.api as dash_api
    importlib.reload(dash_api)
    h = _FakeHandler({"time_range": {"start": "2026/08/01", "end": "2026-08-29"}})
    dash_api.handle_post(h, _Parsed("/api/dataagent/dashboard/dashboards/d_test/render"))
    assert h.status == 400
    assert "invalid" in str(h.payload).lower() or "bad_request" in str(h.payload).lower()
