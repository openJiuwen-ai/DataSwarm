# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""同名比对素材的请求内复用（``store.build_conflict_index``）与逐行现查的等价性。

评审列表的逐行 ``conflicts`` 原先每调一次就把活跃资产全集、活跃术语全集、指标全集各扫
一遍；一页十行 + 待澄清角标在全集上再判一遍 = 几十遍全表扫描，列表首屏耗时几乎全部来自
这里。收敛方式是**一次请求装载一份比对素材、逐行只查名字索引**。

本文件不测新行为，只钉住性能改动的等价契约（任何一处口径漂移都该在这里红）：

- ``conflicts(asset, index)`` 与 ``conflicts(asset)`` 的条目集合**与顺序**逐字节一致，
  覆盖三个冲突分支（同名候选 / 同名术语含别名 / 同名指标含 metric_key）与两个排除分支
  （同名同定义、scope 的 source_ids 不相交）；
- ``is_resolution_pending`` 与 ``pending_count``（【待澄清】角标）带索引与现查同值，
  且角标仍是实时精确值——不做跨请求缓存，两路结果不可分辨；
- 列表接口（含 ``grouped`` / ``resolution_pending`` / ``exclude_pending`` 形态）下发的逐行
  ``conflicts`` / ``resolution_pending`` / ``pending_count`` 等于在接口外用现查路径重算的值；
- ``store._ensure`` 按元库引用缓存：同一引用只 ensure 一次，引用变化即重新 ensure
  （否则每次打开评审页都要重读全部 DDL 并重跑幂等 ``CREATE INDEX``）；元库文件随删除
  工作空间被销毁时，``forget_ensured`` 必须丢弃结论——重建同 id 空间会复用同一
  ``workspace_<id>.db`` 路径，旧结论会让新空库炸在 no such table。

待决策口径（``is_resolution_pending`` / ``pending_count``）的投影函数原先在旧接口模块
``engine/knowledge/api.py`` 里，现在在 ``engine/knowledge/review_projection.py`` 里，由 ``/v1`` 的知识接口模块导入；
下面的 ``api`` 指的是 ``/v1`` 的知识接口模块。
"""
from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from dataswarm.knowledge.engine.common import workspace_context
from dataswarm.knowledge.engine.knowledge import store
from dataswarm.knowledge.service.v1.domains import knowledge as api
from tests.unit_tests.dataagent.fixtures.knowledge_fixture import (
    WORKSPACE,
    prepare_metadata_db,
    seed_candidate,
    seed_terms,
)
from tests.unit_tests.knowledge_engine.v1.edke_helpers import call, data_of


@pytest.fixture()
def metadata_env(monkeypatch, tmp_path):
    """tmp 元库 + workspace 桩（契约见 fixtures/knowledge_fixture）；关闭惰性清理线程。

    ``/v1`` 的路由按路径里的工作空间解析上下文，所以 ``resolve`` 也指向同一个桩。
    """
    monkeypatch.setenv("KNOWLEDGE_RETIRED_RETENTION_DAYS", "0")
    prepare_metadata_db(monkeypatch, tmp_path)
    context = workspace_context.current_workspace()
    monkeypatch.setattr(workspace_context, "resolve", lambda workspace_id=None: context)
    monkeypatch.setattr(workspace_context, "set_current", lambda workspace_id=None: None)
    monkeypatch.setattr(workspace_context, "reset", lambda token: None)
    return tmp_path


def _candidate(title: str, content: str, **kwargs: Any) -> dict[str, Any]:
    """预置一条手工候选（scope/source/类型给默认，冲突用例只关心标题与定义）。"""
    kwargs.setdefault("scope", {"workspace_wide": True})
    kwargs.setdefault("source", {"origin": "manual"})
    kwargs.setdefault("asset_type", "term")
    return seed_candidate({**kwargs, "title": title, "content": content})


def seed_conflict_pool() -> dict[str, dict[str, Any]]:
    """覆盖 conflicts 全部分支的候选池（每个分支都要真的命中，否则等价断言是空的）。

    Returns:
        场景名 → 候选/术语；``same_definition`` 与 ``scoped_*`` 是不落冲突的排除分支。
    """
    from dataswarm.knowledge.engine.metrics import store as metric_store

    [alias_term] = seed_terms([{
        "name": "行政区域", "definition": "业务覆盖的行政区域", "synonyms": "城市,地区", "source": "manual",
    }])
    metric_store.create_def(workspace_id=WORKSPACE, metric_key="commerce.gmv", name="成交额")

    pool: dict[str, dict[str, Any]] = {
        "alias_term": alias_term,
        "twin_a": _candidate("退款口径", "按支付渠道原路退回", asset_type="rule"),
        "twin_b": _candidate("退款口径", "按下单渠道原路退回", asset_type="rule"),
        "same_definition": _candidate("退款口径", "按支付渠道原路退回", asset_type="rule"),
        "scoped_a": _candidate("营收", "含税口径", asset_type="rule", scope={"source_ids": ["src_a"]}),
        "scoped_b": _candidate("营收", "不含税口径", asset_type="rule", scope={"source_ids": ["src_b"]}),
        "alias_clash": _candidate("城市", "客户所在城市名"),  # 撞术语别名（非本名）
        "metric_by_name": _candidate("成交额", "已支付订单金额合计", asset_type="metric"),
        "metric_by_key": _candidate("commerce.gmv", "GMV 口径", asset_type="metric"),
    }
    published = _candidate("退款口径", "按退款单实际到账金额计", asset_type="rule")
    store.transition(published["asset_id"], "publish", resolution="发布既有口径")
    pool["published_peer"] = published
    return pool


def test_index_matches_live_scan_on_every_branch(metadata_env):
    """逐行等价：带索引与现查的 conflicts 条目集合与顺序完全一致，且三个分支都真命中。"""
    pool = seed_conflict_pool()
    index = store.build_conflict_index()
    seen_kinds: set[str] = set()
    for row in store.list_assets():
        live = store.conflicts(row)
        assert store.conflicts(row, index) == live, f"索引路径与现查结果不一致: {row['asset_id']}"
        seen_kinds.update(entry["kind"] for entry in live)

    assert seen_kinds == {
        "document_definition_conflict", "existing_term_conflict", "existing_metric_requires_alignment",
    }, "前置：三个冲突分支都要有命中样本"
    # 别名撞名与已发布 peer 两处的具体落点（只断言 kind 集合会放过「匹配错条目」）
    clash = store.conflicts(pool["alias_clash"], index)
    assert [entry["asset_id"] for entry in clash if entry["kind"] == "existing_term_conflict"] == [
        pool["alias_term"]["term_id"]
    ]
    published_hits = [
        entry for entry in store.conflicts(pool["twin_a"], index)
        if entry["asset_id"] == pool["published_peer"]["asset_id"]
    ]
    assert published_hits and published_hits[0]["status"] == "published"


def test_exclusion_branches_stay_excluded(metadata_env):
    """排除分支不许被索引带回来：同名同定义、scope 的 source_ids 不相交均无冲突。"""
    pool = seed_conflict_pool()
    index = store.build_conflict_index()

    twins_of_same_definition = [
        entry["asset_id"] for entry in store.conflicts(pool["same_definition"], index)
        if entry["kind"] == "document_definition_conflict"
    ]
    assert pool["twin_a"]["asset_id"] not in twins_of_same_definition, "同标题同定义不算冲突"

    for left, right in ((pool["scoped_a"], pool["scoped_b"]), (pool["scoped_b"], pool["scoped_a"])):
        peers = [entry["asset_id"] for entry in store.conflicts(left, index)]
        assert right["asset_id"] not in peers, "source_ids 不相交的同名候选不算冲突"


def test_pending_marker_and_badge_match_live_recompute(metadata_env):
    """待决策口径等价：逐行标记与【待澄清】角标在带索引 / 现查两路同值，且角标非空。"""
    seed_conflict_pool()
    index = store.build_conflict_index()
    for row in store.list_assets():
        assert api.is_resolution_pending(row, index) == api.is_resolution_pending(row), row["asset_id"]
    assert api.pending_count(index) == api.pending_count()
    assert api.pending_count() > 0, "前置：池子里要有待决策候选，否则等价断言是空的"


def test_listing_payload_equals_out_of_band_recompute(metadata_env):
    """列表接口（含 grouped / resolution_pending 形态）下发值 == 接口外现查重算值。"""
    seed_conflict_pool()
    for query in ("", "?grouped=1", "?resolution_pending=1", "?grouped=1&resolution_pending=1",
                  "?exclude_pending=1"):
        status, payload = call("GET", f"/v1/workspaces/{WORKSPACE}/knowledge/assets{query}")
        assert status == 200, query
        payload = data_of(payload)
        # 两种形态的行都在 items 里：分组形态的每一项是组，候选在 members 里
        rows = [member for item in payload["items"] for member in item.get("members", [])]
        rows = rows or payload["items"]
        assert rows, f"{query} 前置：响应要有行"
        for row in rows:
            assert row["conflicts"] == store.conflicts(row), f"{query} {row['asset_id']}"
            assert row["resolution_pending"] == api.is_resolution_pending(row), f"{query} {row['asset_id']}"
        assert payload["pending_count"] == api.pending_count(), query


def test_ensure_runs_once_per_metadata_db_ref(metadata_env, monkeypatch):
    """store._ensure 按元库引用缓存：同引用只 ensure 一次，换引用重新 ensure。"""
    from dataswarm.knowledge.engine.common.schema import ensure as ensure_module

    calls: list[str] = []
    monkeypatch.setattr(ensure_module, "ensure_system_schema", lambda ref, **kw: calls.append(ref))
    monkeypatch.setattr(store, "_ensured_refs", set())
    ref = str(store.workspace_context.current_workspace().metadata_db_ref)

    store._ensure()
    store._ensure()
    assert calls == [ref], f"同一元库引用应只 ensure 一次，实际 {calls}"

    # 缓存键是引用而非「进程里 ensure 过一次」：换库（切工作空间）必须重新 ensure
    monkeypatch.setattr(store.workspace_context, "current_workspace",
                        lambda: SimpleNamespace(metadata_db_ref="sqlite://other.db"))
    store._ensure()
    assert calls == [ref, "sqlite://other.db"], f"引用变化后未重新 ensure: {calls}"


def test_forget_ensured_drops_conclusion_for_destroyed_db(metadata_env, monkeypatch):
    """元库文件被销毁（删工作空间级联删文件）时必须丢弃结论：同路径重建后仍需 ensure。

    重建同 id 空间会复用同一 ``workspace_<id>.db`` 路径，缓存按引用键命中即跳过建表，
    新空库会炸在 no such table——``workspace.service.delete_workspace`` 负责调用本函数。
    """
    from dataswarm.knowledge.engine.common.schema import ensure as ensure_module
    from dataswarm.knowledge.engine.glossary import db as glossary_db

    calls: list[str] = []
    monkeypatch.setattr(ensure_module, "ensure_system_schema", lambda ref, **kw: calls.append(ref))
    ref = str(store.workspace_context.current_workspace().metadata_db_ref)

    store._ensure()
    assert calls == [ref]
    store.forget_ensured(ref)
    store.forget_ensured("sqlite://未缓存过的引用")  # 未记录过的引用不得报错
    store._ensure()
    assert calls == [ref, ref], f"失效后未重新 ensure: {calls}"

    # glossary 侧同一契约（删工作空间路径两处都要调）
    glossary_db._ensured_refs.clear()
    glossary_ref = str(glossary_db._resolve_meta_ref())
    glossary_db._ensured_refs.add(glossary_ref)
    calls.clear()
    glossary_db._ensure_table()
    assert calls == [], "命中缓存时不得重复 ensure"
    glossary_db.forget_ensured(glossary_ref)
    glossary_db._ensure_table()
    assert calls == [glossary_ref], f"glossary 侧失效后未重新 ensure: {calls}"
