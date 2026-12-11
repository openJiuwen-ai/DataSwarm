# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""import_from_report 的 data_candidates 加载逻辑单测。

覆盖 bug：当 spec 文件名为 spec.json（stem 不含 _spec 子串）时，
data_candidates 第 1 项的 replace("_spec", "_data") 是空替换，
退化为 spec.json 自身，导致把 spec 错当 data 加载 → charts_data 为空
→ chart 卡片 echarts_option 全 null。
"""
from __future__ import annotations

import json
import importlib

import pytest

from tests.unit.channel.conftest import SOURCE_ID, authorize_source


def _bootstrap_module(tmp_path, monkeypatch):
    """把 dashboard db 指向临时 sqlite，重新加载模块并建表。"""
    db_file = tmp_path / "meta.db"
    monkeypatch.setenv("JIUWENSWARM_ORCH_DB", f"sqlite://{db_file}")
    import dataswarm.knowledge.engine.common.meta_db as orch_db
    importlib.reload(orch_db)
    import dataswarm.knowledge.engine.dashboard.db as dash_db_mod
    importlib.reload(dash_db_mod)
    dash_db_mod.init_db()
    # 导入的卡片带 SQL，要经过数据源授权：登记数据源 orders 指向同一个 sqlite 文件
    authorize_source(monkeypatch, f"sqlite://{db_file}")
    return dash_db_mod


def _write_spec(path, with_chart_id=True):
    """写一份 spec。with_chart_id=False 时 chart 字段为内联 dict（fast-path）。"""
    spec = {
        "title": "test report",
        "shape": "dashboard",
        "kpis": [
            {"label": "k1", "value": "1", "unit": "x",
             "sql": "SELECT 1 AS v"}
        ],
        "sections": [
            {
                "title": "s1",
                "sql": "SELECT 'a' AS k, 1 AS v",
                "chart": "c1" if with_chart_id else {"type": "bar", "x": "k", "y": "v"},
            }
        ],
    }
    path.write_text(json.dumps(spec, ensure_ascii=False), encoding="utf-8")


def _write_data(path):
    """写一份 data.json，charts 字段为 chart ID → ECharts option 映射。"""
    data = {
        "charts": {
            "c1": {"baseOption": {"series": [{"type": "bar", "data": [{"name": "a", "value": 1}]}]}}
        }
    }
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def test_import_loads_data_json_for_spec_named_spec(tmp_path, monkeypatch):
    """spec.json + data.json 配对时，data.json 应被正确加载。

    回归 bug：旧实现下 spec.json 的 stem='spec' 不含 _spec 子串，
    replace 后 candidate 1 退化为 spec.json 自身，把 spec 错当 data
    读入，charts_data 为空，section.chart='c1' 找不到 option，
    入库 echarts_option=None。
    """
    m = _bootstrap_module(tmp_path, monkeypatch)
    spec_path = tmp_path / "spec.json"
    data_path = tmp_path / "data.json"
    _write_spec(spec_path, with_chart_id=True)
    _write_data(data_path)

    r = m.import_from_report(spec_path=str(spec_path), source_id=SOURCE_ID)
    assert r is not None
    cards = r.get("cards", [])
    chart_cards = [c for c in cards if c.get("card_type") == "chart"]
    assert len(chart_cards) == 1
    # 修复后：data.json 被加载，c1 的 option 被写入卡片
    assert chart_cards[0].get("echarts_option") is not None, (
        f"echarts_option should be loaded from data.json, got None. "
        f"card: {chart_cards[0]}"
    )


def test_import_does_not_treat_spec_as_data_when_data_missing(tmp_path, monkeypatch):
    """spec.json 存在但无 data.json 时，不应把 spec 自身当 data 加载。

    回归 bug：旧实现下 candidate 1 退化为 spec.json 自身并被 json.loads
    成功（spec 本身是合法 JSON），data = spec，charts_data 空但 data 非空。
    修复后：data.json 不存在时 data 应保持 None，不会错把 spec 当 data。
    """
    m = _bootstrap_module(tmp_path, monkeypatch)
    spec_path = tmp_path / "spec.json"
    _write_spec(spec_path, with_chart_id=True)
    # 不写 data.json

    r = m.import_from_report(spec_path=str(spec_path), source_id=SOURCE_ID)
    assert r is not None
    cards = r.get("cards", [])
    chart_cards = [c for c in cards if c.get("card_type") == "chart"]
    # chart 是 ID 引用、无 data → echarts_option 应为 None（不是把 spec 的字段塞进来）
    assert chart_cards[0].get("echarts_option") is None


def test_import_loads_data_for_named_spec_with_suffix(tmp_path, monkeypatch):
    """report_xxx_spec.json + report_xxx_data.json 命名约定下也应正确加载。

    这是 _spec/_data 命名约定的正路径，确保修复不破坏既有用法。
    """
    m = _bootstrap_module(tmp_path, monkeypatch)
    spec_path = tmp_path / "report_rfm_spec.json"
    data_path = tmp_path / "report_rfm_data.json"
    _write_spec(spec_path, with_chart_id=True)
    _write_data(data_path)

    r = m.import_from_report(spec_path=str(spec_path), source_id=SOURCE_ID)
    assert r is not None
    cards = r.get("cards", [])
    chart_cards = [c for c in cards if c.get("card_type") == "chart"]
    assert chart_cards[0].get("echarts_option") is not None
