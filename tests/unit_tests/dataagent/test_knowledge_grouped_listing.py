# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""评审页分组列表与待决策筛选（``grouped=1`` / ``resolution_pending=1``）。

评审页最终形态：候选按「判定情形 → 前置流程 → 普通审核卡」流转。本文件锁定：

- ``grouped=1``：同标题（``store.normalize`` 归一化）∪ 同义判定链（relation ∈
  exact/close/conflict 且 action ∈ alert/block，other_id 经 asset_id 与
  ``term_knowledge_<asset_id>`` 两形态匹配到池内候选）相连的候选聚合为组，
  按组分页（``page_size`` 是每页组数，``page_token`` 翻页），组序按组内最新 ``updated_at`` 降序；
  glossary 术语 id 不连组，narrow/broad/allow/independent 判定不连组；
- ``resolution_pending=1``：所有有前置流程未完成的候选——判定链
  ``pending = a OR (NOT clarify_done AND (a' OR b OR c))``：a. 同名冲突存在评审阶段的
  peer（``document_definition_conflict`` 且至少一个 peer 经 ``store.get_asset``
  查得 candidate/approved，始终覆盖 clarify_done）、a'. 同名冲突对方全为已发布：
  决策未完成即待澄清（前端单卡统一确认段定裁；glossary 同名术语与既有指标
  归 clarify_done 治下）、b. 判定链 alert/block 且对方仍活跃、
  c. rule/mapping 七类适用范围键全空且未声明 workspace_wide；a'/b/c 在候选携带
  决策完成标记（``source.clarify_done``，前端各流程完成时写入）后不再命中。
  按活跃状态实时计算，决策完成后条目自然出列；
- 列表响应恒带 ``pending_count``（工作空间候选全集待决策数，与筛选无关）；
  逐行恒带 ``scope_issues``（scope 绑定引用的失效投影，``{kind, ref}`` 列表）
  与 ``resolution_pending`` 标记（复用待决策口径逐行计算）。
- ``exclude_pending=1``：排除待决策候选（【待审核】页签 = 全量减【待澄清】，
  两目录按标记互斥分区）；total/status_counts/pending_count 仍按排除前口径
  （页签角标与计数语义不变）。与 ``resolution_pending=1`` 互斥，同传以
  ``exclude_pending`` 为准。
- ``grouped``/``resolution_pending``/``exclude_pending`` 均不传时走逐候选的游标分页，
  响应多了 pending_count / resolution_pending / scope_issues。

接口是 ``/v1/workspaces/{workspace_id}/knowledge/assets``：四种形态都返回
``{items, next_page_token, total, ...}``，逐候选形态的 ``items`` 是候选，分组形态的 ``items``
是组（``members`` 是组内候选）。
"""
from __future__ import annotations

import sqlite3
from typing import Any

import pytest

from dataswarm.knowledge.engine.common import workspace_context
from dataswarm.knowledge.engine.knowledge import store
from dataswarm.knowledge.service.v1.domains import knowledge  # noqa: F401  登记 /v1 知识接口
from tests.unit_tests.dataagent.fixtures.knowledge_fixture import (
    WORKSPACE,
    prepare_metadata_db,
    seed_candidate,
    seed_terms,
)
from tests.unit_tests.knowledge_engine.v1.edke_helpers import call, data_of

_ASSETS = f"/v1/workspaces/{WORKSPACE}/knowledge/assets"


@pytest.fixture()
def metadata_env(monkeypatch, tmp_path):
    """tmp 元库 + workspace 桩 + glossary 缓存复位（契约见 fixtures/knowledge_fixture）。

    ``/v1`` 的路由按路径里的工作空间解析上下文，所以 ``resolve`` 也指向同一个桩。

    保留期清理走模块自带的 env 关闭开关（``KNOWLEDGE_RETIRED_RETENTION_DAYS=0``）：
    列表惰性触发的后台清理线程跨 monkeypatch 边界执行时会在 fixture 拆卸后
    解析真实工作空间，把线程异常泼进下一个用例的 setup。
    """
    monkeypatch.setenv("KNOWLEDGE_RETIRED_RETENTION_DAYS", "0")
    prepare_metadata_db(monkeypatch, tmp_path)
    context = workspace_context.current_workspace()
    monkeypatch.setattr(workspace_context, "resolve", lambda workspace_id=None: context)
    monkeypatch.setattr(workspace_context, "set_current", lambda workspace_id=None: None)
    monkeypatch.setattr(workspace_context, "reset", lambda token: None)
    return tmp_path


def _candidate(
    title: str,
    content: str,
    *,
    asset_type: str = "term",
    scope: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return seed_candidate(
        {
            "asset_type": asset_type,
            "title": title,
            "content": content,
            "scope": {"workspace_wide": True} if scope is None else scope,
            "source": {"origin": "manual"},
        }
    )


def _verdict(other_id: str, *, relation: str, action: str) -> dict[str, Any]:
    """构造 ``source.conflict_verdicts`` 缓存条目（L1 契约形态：六字段 + judged_revision）。"""
    return {
        "other_id": other_id,
        "tier": "exact",
        "relation": relation,
        "confidence": 0.9,
        "action": action,
        "reason": "判定依据",
        "degraded": False,
        "judged_revision": 1,
    }


def _get_assets(query: str = "") -> dict[str, Any]:
    """调 ``/v1`` 的候选列表，返回成功 envelope 里的 ``data``。"""
    status, payload = call("GET", f"{_ASSETS}{query}")
    assert status == 200
    return data_of(payload)


def _group_member_ids(payload: dict[str, Any]) -> list[set[str]]:
    return [{member["asset_id"] for member in group["members"]} for group in payload["items"]]


def test_same_title_candidates_form_one_group(metadata_env):
    """同标题（归一化）候选聚合为一组：组数/成员/标题/counts 与逐候选投影齐全。"""
    first = _candidate("订单状态", "源 A 的订单状态定义")
    second = _candidate("订单状态", "源 B 的订单状态定义")
    unrelated = _candidate("客户姓名", "客户的姓名")
    latin_a = _candidate("Refund Policy", "退款按原渠道原路退回", asset_type="rule")
    latin_b = _candidate("ｒｅｆｕｎｄ ｐｏｌｉｃｙ", "退款按支付渠道原路退回", asset_type="rule")

    payload = _get_assets("?grouped=1")
    assert payload["total_groups"] == 3
    assert payload["total"] == 5
    groups = _group_member_ids(payload)
    assert {first["asset_id"], second["asset_id"]} in groups
    assert {latin_a["asset_id"], latin_b["asset_id"]} in groups  # 全角/大小写差异归一化后同组
    assert {unrelated["asset_id"]} in groups
    titled = next(group for group in payload["items"] if group["title"] == "订单状态")
    assert titled["member_count"] == 2
    for member in titled["members"]:
        assert "conflicts" in member and "alignment" in member
    assert payload["status_counts"]["candidate"] == 5
    assert payload["type_counts"] == {"term": 3, "rule": 2}


def test_conflict_verdict_chain_connects_groups(metadata_env):
    """不同标题的候选经 conflict/block 判定链相连成组（同义判定链连边）。"""
    left = _candidate("营收口径", "财务部口径的营收")
    right = _candidate("收入口径", "合同口径的收入")
    store.update_candidate(left["asset_id"], {"source": {"conflict_verdicts": [
        _verdict(right["asset_id"], relation="conflict", action="block"),
    ]}})

    payload = _get_assets("?grouped=1")
    assert payload["total_groups"] == 1
    [group] = payload["items"]
    assert group["member_count"] == 2
    assert {member["asset_id"] for member in group["members"]} == {left["asset_id"], right["asset_id"]}


@pytest.mark.parametrize(
    "relation,action",
    [
        ("narrow", "alert"),
        ("broad", "alert"),
        ("exact_match", "allow"),
        ("independent", "alert"),
    ],
)
def test_non_linking_verdicts_keep_separate_groups(metadata_env, relation, action):
    """narrow/broad（上下位）与 allow/independent 判定不连组——两候选各自成单组。"""
    left = _candidate("订单金额", "订单的成交金额")
    right = _candidate("订单净额", "订单扣除折让后的金额")
    store.update_candidate(left["asset_id"], {"source": {"conflict_verdicts": [
        _verdict(right["asset_id"], relation=relation, action=action),
    ]}})

    payload = _get_assets("?grouped=1")
    assert payload["total_groups"] == 2
    assert {left["asset_id"]} in _group_member_ids(payload)
    assert {right["asset_id"]} in _group_member_ids(payload)


def test_glossary_term_ids_do_not_link_but_projection_form_does(metadata_env):
    """glossary 术语 id 不连组；``term_knowledge_<asset_id>`` 投影形态连到池内候选。"""
    [term] = seed_terms([{"name": "行政区域", "definition": "业务覆盖的行政区域", "source": "manual"}])
    left = _candidate("客户城市", "客户所在的城市")
    right = _candidate("客户籍贯", "客户的户籍所在地")
    store.update_candidate(left["asset_id"], {"source": {"conflict_verdicts": [
        _verdict(term["term_id"], relation="conflict", action="block"),
    ]}})
    payload = _get_assets("?grouped=1")
    assert payload["total_groups"] == 2

    store.update_candidate(left["asset_id"], {"source": {"conflict_verdicts": [
        _verdict(f"term_knowledge_{right['asset_id']}", relation="close_match", action="alert"),
    ]}})
    payload = _get_assets("?grouped=1")
    assert payload["total_groups"] == 1
    assert {member["asset_id"] for member in payload["items"][0]["members"]} == {
        left["asset_id"],
        right["asset_id"],
    }


def test_resolution_pending_covers_name_conflict_verdict_and_unbound_scope(metadata_env):
    """待决策口径：a 同名 peer / b 判定链指向活跃对方 / c rule-mapping 无适用目标。"""
    name_a = _candidate("退款口径", "按支付渠道原路退回", asset_type="rule")
    name_b = _candidate("退款口径", "按下单渠道原路退回", asset_type="rule")
    verdict_owner = _candidate("客户城市", "客户所在的城市")
    verdict_peer = _candidate("客户籍贯", "客户的户籍所在地")
    store.update_candidate(verdict_owner["asset_id"], {"source": {"conflict_verdicts": [
        _verdict(verdict_peer["asset_id"], relation="close_match", action="alert"),
    ]}})
    aligned_owner = _candidate("客户收货城市", "客户收货地址中的城市")
    [authority] = seed_terms([{"name": "行政区域", "definition": "业务覆盖的行政区域", "source": "manual"}])
    store.update_candidate(aligned_owner["asset_id"], {"source": {"alignment_suggestion": [{
        "other_id": authority["term_id"],
        "relation": "conflict",
        "confidence": 0.9,
        "action": "block",
        "reason": "与权威术语口径冲突",
    }]}})
    missing_owner = _candidate("商品条码", "商品的条形码")
    store.update_candidate(missing_owner["asset_id"], {"source": {"conflict_verdicts": [
        _verdict("bk_missing", relation="close_match", action="alert"),
    ]}})
    unbound_rule = _candidate("日期边界", "使用支付日期作为订单日期边界", asset_type="rule", scope={})
    unbound_mapping = _candidate("城市映射", "城市编码与城市名的对应关系", asset_type="mapping", scope={})
    wide_rule = _candidate("金额下限", "金额小于零的订单不参与统计", asset_type="rule", scope={"workspace_wide": True})
    unbound_term = _candidate("经营区域", "业务经营的区域范围", scope={})
    plain = _candidate("物流单号", "运单的物流编号")

    payload = _get_assets("?resolution_pending=1")
    assert set(payload) == {"workspace_id", "items", "next_page_token", "total", "status_counts", "type_counts",
                             "pending_count"}
    pending_ids = {row["asset_id"] for row in payload["items"]}
    assert pending_ids == {
        name_a["asset_id"],
        name_b["asset_id"],
        verdict_owner["asset_id"],
        aligned_owner["asset_id"],
        unbound_rule["asset_id"],
        unbound_mapping["asset_id"],
    }
    # 反例：判定对方已消失 / workspace_wide 已声明 / term 不在 c 口径 / 无前置流程
    assert missing_owner["asset_id"] not in pending_ids
    assert wide_rule["asset_id"] not in pending_ids
    assert unbound_term["asset_id"] not in pending_ids
    assert plain["asset_id"] not in pending_ids
    assert payload["total"] == 6
    paged = _get_assets("?resolution_pending=1&page_size=2")
    assert len(paged["items"]) == 2 and paged["total"] == 6 and paged["next_page_token"]


def test_pending_entries_leave_after_decision(metadata_env):
    """决策完成后条目自然离开待决策：retire 同名 peer / 判定对方后不再 pending。"""
    name_a = _candidate("退款口径", "按支付渠道原路退回", asset_type="rule")
    name_b = _candidate("退款口径", "按下单渠道原路退回", asset_type="rule")
    verdict_owner = _candidate("客户城市", "客户所在的城市")
    verdict_peer = _candidate("客户籍贯", "客户的户籍所在地")
    store.update_candidate(verdict_owner["asset_id"], {"source": {"conflict_verdicts": [
        _verdict(verdict_peer["asset_id"], relation="close_match", action="alert"),
    ]}})
    unbound_rule = _candidate("日期边界", "使用支付日期作为订单日期边界", asset_type="rule", scope={})
    assert {row["asset_id"] for row in _get_assets("?resolution_pending=1")["items"]} == {
        name_a["asset_id"],
        name_b["asset_id"],
        verdict_owner["asset_id"],
        unbound_rule["asset_id"],
    }

    store.transition(name_b["asset_id"], "retire")
    store.transition(verdict_peer["asset_id"], "retire")
    pending = _get_assets("?resolution_pending=1")
    assert [row["asset_id"] for row in pending["items"]] == [unbound_rule["asset_id"]]


def test_grouped_pagination_slices_groups_per_page(metadata_env):
    """按组分页：page_size 为每页组数；total_groups/total 恒为全量，翻页无缺漏。"""
    first = _candidate("指标甲", "指标甲的定义")
    second = _candidate("指标乙", "指标乙的定义")
    third = _candidate("指标丙", "指标丙的定义")

    page_one = _get_assets("?grouped=1&page_size=2")
    assert page_one["total_groups"] == 3 and page_one["total"] == 3
    assert len(page_one["items"]) == 2 and page_one["next_page_token"]
    page_two = _get_assets(f"?grouped=1&page_size=2&page_token={page_one['next_page_token']}")
    assert len(page_two["items"]) == 1 and page_two["next_page_token"] == ""

    seen = _group_member_ids(page_one) + _group_member_ids(page_two)
    assert len(seen) == 3 and all(len(ids) == 1 for ids in seen)
    assert {next(iter(ids)) for ids in seen} == {first["asset_id"], second["asset_id"], third["asset_id"]}
    assert seen == _group_member_ids(_get_assets("?grouped=1"))


def test_groups_ordered_by_latest_member_update(metadata_env, tmp_path):
    """组序按组内最新成员的 updated_at 降序。"""
    pair_old = _candidate("退款口径", "按支付渠道原路退回", asset_type="rule")
    pair_new = _candidate("退款口径", "按下单渠道原路退回", asset_type="rule")
    single = _candidate("金额上限", "单笔金额不超过限额", asset_type="rule")
    stamps = {
        pair_old["asset_id"]: "2026-01-01T00:00:01+08:00",
        single["asset_id"]: "2026-02-01T00:00:01+08:00",
        pair_new["asset_id"]: "2026-03-01T00:00:01+08:00",
    }
    with sqlite3.connect(tmp_path / "knowledge.db") as conn:
        for asset_id, stamp in stamps.items():
            conn.execute("UPDATE dw_business_knowledge SET updated_at=? WHERE asset_id=?", (stamp, asset_id))
        conn.commit()
    payload = _get_assets("?grouped=1")
    assert payload["total_groups"] == 2
    # 同标题组的组内最新成员（pair_new）代表该组参与排序，单成员组随后
    assert [group["members"][0]["asset_id"] for group in payload["items"]] == [
        pair_new["asset_id"],
        single["asset_id"],
    ]
    titled = payload["items"][0]
    assert [member["asset_id"] for member in titled["members"]] == [pair_new["asset_id"], pair_old["asset_id"]]


def test_plain_listing_response_shape_unchanged(metadata_env):
    """不传 grouped/resolution_pending 时走逐候选的游标分页（库里分页的路径不动）。"""
    first = _candidate("订单状态", "源 A 的订单状态定义")
    second = _candidate("客户姓名", "客户的姓名")

    payload = _get_assets("?status=candidate&page_size=1")
    assert set(payload) == {"workspace_id", "items", "next_page_token", "total", "status_counts", "type_counts",
                             "pending_count"}
    assert payload["total"] == 2 and len(payload["items"]) == 1 and payload["next_page_token"]
    direct = store.list_assets_page(status="candidate", page=1, page_size=1)
    assert payload["total"] == direct["total"]
    assert payload["status_counts"] == direct["status_counts"]
    assert payload["type_counts"] == direct["type_counts"]

    full = _get_assets()
    assert set(full) == {"workspace_id", "items", "next_page_token", "total", "status_counts", "type_counts",
                          "pending_count"}
    assert {row["asset_id"] for row in full["items"]} == {first["asset_id"], second["asset_id"]}
    for row in full["items"]:
        assert "conflicts" in row and "alignment" in row


def test_grouped_with_pending_filter_combines_both(metadata_env):
    """grouped=1 与 resolution_pending=1 组合：组内任一成员待决策则整组保留，
    无待决策成员且未连链的候选不进待澄清目录。"""
    pending_a = _candidate("日期边界", "使用支付日期作为订单日期边界", asset_type="rule", scope={})
    pending_b = _candidate("金额上限", "单笔金额不超过限额", asset_type="rule", scope={})
    plain = _candidate("物流单号", "运单的物流编号")

    payload = _get_assets("?grouped=1&resolution_pending=1")
    assert payload["total_groups"] == 2
    assert payload["total"] == 2
    assert all(group["member_count"] == 1 for group in payload["items"])
    group_ids = {next(iter(ids)) for ids in _group_member_ids(payload)}
    assert group_ids == {pending_a["asset_id"], pending_b["asset_id"]}
    assert plain["asset_id"] not in group_ids
    # 聚合 counts 仍为工作空间全量（与逐候选路径同口径）
    assert payload["status_counts"]["candidate"] == 3


def test_pending_grouped_listing_keeps_verdict_anchor_as_group_member(metadata_env):
    """待澄清 grouped 形态：判定链锚点（自身非待决策）随组返回，链上候选并为一组。

    A/B 各带指向锚点 C 的 close_match+alert 判定而 C 无 alert 判定（非待决策）：
    若先按待决策滤行再成组，锚点掉池、判定链连边断开，A/B 拆成无决策入口的
    单卡；组在评审阶段全量池上聚合后，组内任一成员待决策则整组进待澄清目录。
    """
    anchor = _candidate("订单客户ID", "订单表客户ID外键列")
    owner_a = _candidate("客户编号", "客户表的客户编号")
    owner_b = _candidate("订单所属客户", "订单所属的客户")
    store.update_candidate(owner_a["asset_id"], {"source": {"conflict_verdicts": [
        _verdict(anchor["asset_id"], relation="close_match", action="alert"),
    ]}})
    store.update_candidate(owner_b["asset_id"], {"source": {"conflict_verdicts": [
        _verdict(anchor["asset_id"], relation="close_match", action="alert"),
    ]}})
    unrelated_pending = _candidate("日期边界", "使用支付日期作为订单日期边界", asset_type="rule", scope={})
    review_plain = _candidate("物流单号", "运单的物流编号")

    payload = _get_assets("?grouped=1&resolution_pending=1")
    assert payload["total_groups"] == 2
    assert payload["total"] == 4
    groups = _group_member_ids(payload)
    assert {owner_a["asset_id"], owner_b["asset_id"], anchor["asset_id"]} in groups
    # 与判定链无关的待决策候选仍单独成组
    assert {unrelated_pending["asset_id"]} in groups
    # 评审阶段但无待决策且未连链的候选不出现在待澄清分组
    assert review_plain["asset_id"] not in {mid for ids in groups for mid in ids}
    # 锚点成员自身非待决策：随组返回但逐行标记保持 False
    linked = next(
        group for group in payload["items"]
        if anchor["asset_id"] in {member["asset_id"] for member in group["members"]}
    )
    markers = {member["asset_id"]: member["resolution_pending"] for member in linked["members"]}
    assert markers[anchor["asset_id"]] is False
    assert markers[owner_a["asset_id"]] is True and markers[owner_b["asset_id"]] is True


def test_clarify_done_suppresses_verdict_and_scope_pending(metadata_env):
    """clarify_done=true 抑制 b/c 口径：alert 判定与空 scope 候选离开待决策；无标记对照仍在。"""
    peer = _candidate("客户城市", "客户所在的城市")
    marked = _candidate("客户籍贯", "客户的户籍所在地")
    store.update_candidate(marked["asset_id"], {"source": {
        "conflict_verdicts": [_verdict(peer["asset_id"], relation="close_match", action="alert")],
        "clarify_done": True,
    }})
    control = _candidate("客户年龄", "客户的年龄段")
    store.update_candidate(control["asset_id"], {"source": {
        "conflict_verdicts": [_verdict(peer["asset_id"], relation="close_match", action="alert")],
    }})
    marked_rule = _candidate("日期边界", "使用支付日期作为订单日期边界", asset_type="rule", scope={})
    store.update_candidate(marked_rule["asset_id"], {"source": {"clarify_done": True}})

    pending = {row["asset_id"] for row in _get_assets("?resolution_pending=1")["items"]}
    assert marked["asset_id"] not in pending  # b 口径被决策完成标记抑制
    assert marked_rule["asset_id"] not in pending  # c 口径被决策完成标记抑制
    assert control["asset_id"] in pending  # 无标记对照：alert 判定指向活跃对方仍待决策


def test_clarify_done_does_not_override_name_conflict_gate(metadata_env):
    """a 口径保留面：同名 peer 处于评审阶段时覆盖 clarify_done（新 peer 落库重新拉起）。"""
    name_a = _candidate("退款口径", "按支付渠道原路退回", asset_type="rule")
    name_b = _candidate("退款口径", "按下单渠道原路退回", asset_type="rule")
    for asset in (name_a, name_b):
        store.update_candidate(asset["asset_id"], {"source": {"clarify_done": True}})

    pending = {row["asset_id"] for row in _get_assets("?resolution_pending=1")["items"]}
    assert pending == {name_a["asset_id"], name_b["asset_id"]}


def test_review_stage_peer_keeps_name_conflict_pending(metadata_env):
    """a 口径判定矩阵（一）：评审阶段与已发布 peer 并存 → 仍覆盖 clarify_done。

    同名冲突存在至少一个评审阶段 peer（candidate）时组卡承载定裁，a 口径保持
    原语义；已发布 peer 单独的待决策面（a'）见 published peer 释放面用例。
    """
    settled = _candidate("退款口径", "按支付渠道原路退回", asset_type="rule")
    reviewing = _candidate("退款口径", "按下单渠道原路退回", asset_type="rule")
    marked = _candidate("退款口径", "按退款单实际到账金额计", asset_type="rule")
    published = store.transition(settled["asset_id"], "publish", resolution="发布既有口径")
    assert published["status"] == "published"
    store.update_candidate(marked["asset_id"], {"source": {"clarify_done": True}})

    pending = {row["asset_id"] for row in _get_assets("?resolution_pending=1")["items"]}
    assert marked["asset_id"] in pending  # 评审阶段 peer（reviewing）拉起
    assert reviewing["asset_id"] in pending


def test_clarify_done_releases_published_peer_name_conflict(metadata_env):
    """a 口径判定矩阵（二）：同名 peer 全为已发布 → 无 clarify_done 即待澄清（a'），写标记后出列。

    组卡池只含评审阶段成员，全定稿的同名冲突组卡承载不了——由前端单卡统一
    确认段定裁（确认并存/放弃新词条），写 clarify_done 后条目离开待澄清目录；
    同名发布门禁（conflicts + resolution）照常在发布时承担拦截。
    """
    settled = _candidate("退款口径", "按支付渠道原路退回", asset_type="rule")
    marked = _candidate("退款口径", "按下单渠道原路退回", asset_type="rule")
    published = store.transition(settled["asset_id"], "publish", resolution="发布既有口径")
    assert published["status"] == "published"
    store.update_candidate(marked["asset_id"], {"source": {"clarify_done": True}})

    rows = {row["asset_id"]: row for row in _get_assets()["items"]}
    assert any(
        conflict["kind"] == "document_definition_conflict" and conflict["status"] == "published"
        for conflict in rows[marked["asset_id"]]["conflicts"]
    ), "前置：marked 与已发布同名 peer 的冲突条目在列（触发源真实存在）"
    pending = {row["asset_id"] for row in _get_assets("?resolution_pending=1")["items"]}
    assert marked["asset_id"] not in pending


def test_published_peer_name_conflict_pends_until_clarify_done(metadata_env):
    """a' 口径：同名 peer 全为已发布且未写 clarify_done → 在待澄清，写标记后出列。

    候选与已发布知识条目同名但定义不同（document_definition_conflict，peer
    status=published）时前端渲染单卡统一确认段定裁——决策未完成即属【待澄清】，
    不再落在【待审核】页签；定裁写 clarify_done 后与 b/c 同门出列。
    """
    settled = _candidate("退款口径", "按支付渠道原路退回", asset_type="rule")
    unmarked = _candidate("退款口径", "按下单渠道原路退回", asset_type="rule")
    published = store.transition(settled["asset_id"], "publish", resolution="发布既有口径")
    assert published["status"] == "published"

    rows = {row["asset_id"]: row for row in _get_assets()["items"]}
    assert any(
        conflict["kind"] == "document_definition_conflict" and conflict["status"] == "published"
        for conflict in rows[unmarked["asset_id"]]["conflicts"]
    ), "前置：unmarked 与已发布同名 peer 的冲突条目在列（触发源真实存在）"
    pending = {row["asset_id"] for row in _get_assets("?resolution_pending=1")["items"]}
    assert unmarked["asset_id"] in pending

    store.update_candidate(unmarked["asset_id"], {"source": {"clarify_done": True}})
    pending = {row["asset_id"] for row in _get_assets("?resolution_pending=1")["items"]}
    assert unmarked["asset_id"] not in pending


def test_clarify_done_releases_glossary_name_conflict(metadata_env):
    """a 口径判定矩阵（三）：glossary 同名术语（existing_term_conflict）归 clarify_done 治下。

    术语库侧无判定缓存、无反向 verdict 可调和，existing_term_conflict 的定裁
    流程（保留候选/既有/自定义）只写 clarify_done；同名门禁的拦截在发布时由
    conflicts + resolution 承担，标记后条目不被 a 口径重新拉回待澄清。
    """
    [term] = seed_terms([{"name": "退款口径", "definition": "按支付渠道原路退回的口径", "source": "manual"}])
    marked = _candidate("退款口径", "按下单渠道原路退回的口径")
    store.update_candidate(marked["asset_id"], {"source": {"clarify_done": True}})

    row = next(r for r in _get_assets()["items"] if r["asset_id"] == marked["asset_id"])
    assert any(conflict["kind"] == "existing_term_conflict" for conflict in row["conflicts"]), \
        f"前置：与术语 {term['term_id']} 的同名冲突条目在列（触发源真实存在）"
    pending = {r["asset_id"] for r in _get_assets("?resolution_pending=1")["items"]}
    assert marked["asset_id"] not in pending


def test_scope_issues_flags_unresolvable_scope_refs(metadata_env, monkeypatch):
    """scope 引用失效投影：不可解析引用按 {kind, ref} 原文列出；node_id 钉定与全可解析 → 空数组。"""
    from dataswarm.knowledge.engine.metrics import semantic_link
    from dataswarm.knowledge.engine.metrics import store as metric_store
    from dataswarm.knowledge.engine.semantic.model import ColumnMeta, DataSourceMeta, MetadataSnapshot, TableMeta

    metric_store.create_def(workspace_id=WORKSPACE, metric_key="commerce.gmv", name="成交额")
    snapshot = MetadataSnapshot(
        "snap-1",
        "run-1",
        DataSourceMeta("src", "postgresql", ""),
        tables=[TableMeta(
            "src", "postgresql", "sales", "orders",
            columns=[ColumnMeta("src", "postgresql", "sales", "orders", "amount")],
        )],
    )
    monkeypatch.setattr(semantic_link, "current_snapshots", lambda *args, **kwargs: ([], {"src": snapshot}))

    good = _candidate(
        "订单金额口径", "订单金额以实付金额计",
        scope={"column_ids": ["orders.amount"], "table_ids": ["orders"], "metric_keys": ["commerce.gmv"]},
    )
    bad = _candidate(
        "退款金额口径", "退款金额以退款单计",
        scope={
            "column_ids": ["orders.amount", "refunds.missing_col"],
            "table_ids": ["orders_gone"],
            "metric_keys": ["commerce.gmv", "commerce.lost_metric"],
        },
    )
    pinned = _candidate("订单状态口径", "订单状态的取值口径", scope={"column_ids": ["col:postgresql:src:sales.orders.amount"]})

    rows = {row["asset_id"]: row for row in _get_assets()["items"]}
    assert rows[good["asset_id"]]["scope_issues"] == []
    assert rows[bad["asset_id"]]["scope_issues"] == [
        {"kind": "column", "ref": "refunds.missing_col"},
        {"kind": "table", "ref": "orders_gone"},
        {"kind": "metric", "ref": "commerce.lost_metric"},
    ]
    assert rows[pinned["asset_id"]]["scope_issues"] == []  # node_id 方言（发布钉定）不判缺失

    # 快照目录不可用（加载异常 / 无已发布快照）：列/表引用降级为不判缺失，指标目录仍生效
    def _boom(*args, **kwargs):
        raise RuntimeError("snapshot catalog unavailable")

    monkeypatch.setattr(semantic_link, "current_snapshots", _boom)
    rows = {row["asset_id"]: row for row in _get_assets()["items"]}
    assert rows[good["asset_id"]]["scope_issues"] == []
    assert rows[bad["asset_id"]]["scope_issues"] == [{"kind": "metric", "ref": "commerce.lost_metric"}]
    monkeypatch.setattr(semantic_link, "current_snapshots", lambda *args, **kwargs: ([], {}))
    rows = {row["asset_id"]: row for row in _get_assets()["items"]}
    assert rows[bad["asset_id"]]["scope_issues"] == [{"kind": "metric", "ref": "commerce.lost_metric"}]


def test_pending_count_is_full_set_regardless_of_filters(metadata_env):
    """pending_count 与 resolution_pending 结果一致，且在任意筛选/分页下恒为全集计数。"""
    pending_a = _candidate("日期边界", "使用支付日期作为订单日期边界", asset_type="rule", scope={})
    _candidate("物流单号", "运单的物流编号")
    _candidate("金额上限", "单笔金额不超过限额", asset_type="rule", scope={"workspace_wide": True})

    pending = _get_assets("?resolution_pending=1")
    assert {row["asset_id"] for row in pending["items"]} == {pending_a["asset_id"]}
    assert pending["pending_count"] == 1
    # 分页只切行窗，角标仍为全集计数；筛选与分组路径同值
    paged = _get_assets("?page_size=1")
    assert len(paged["items"]) == 1
    assert paged["pending_count"] == 1
    assert _get_assets("?grouped=1&status=candidate")["pending_count"] == 1
    assert _get_assets()["pending_count"] == 1


# ==========================================================================
# 每行 pending 标记 + exclude_pending=1（【待审核】页签 = 全量减【待澄清】）
# ==========================================================================

def test_rows_carry_resolution_pending_marker_in_both_modes(metadata_env):
    """每行恒带 resolution_pending 标记（逐候选与 grouped 两模式），复用待决策口径。"""
    pending = _candidate("日期边界", "使用支付日期作为订单日期边界", asset_type="rule", scope={})
    plain = _candidate("物流单号", "运单的物流编号")

    rows = {row["asset_id"]: row["resolution_pending"] for row in _get_assets()["items"]}
    assert rows == {pending["asset_id"]: True, plain["asset_id"]: False}
    grouped = _get_assets("?grouped=1")
    marked = {
        member["asset_id"]: member["resolution_pending"]
        for group in grouped["items"]
        for member in group["members"]
    }
    assert marked == {pending["asset_id"]: True, plain["asset_id"]: False}


def test_exclude_pending_removes_pending_rows_keeps_pre_exclude_counts(metadata_env):
    """exclude_pending=1：待决策候选从列表排除；total/status_counts/pending_count 保持排除前口径。"""
    pending_a = _candidate("日期边界", "使用支付日期作为订单日期边界", asset_type="rule", scope={})
    plain = _candidate("物流单号", "运单的物流编号")

    payload = _get_assets("?exclude_pending=1")
    assert [row["asset_id"] for row in payload["items"]] == [plain["asset_id"]]
    assert payload["items"][0]["resolution_pending"] is False
    # 计数仍为排除前全量：total=2（含被排除的待决策行）、页签角标=1
    assert payload["total"] == 2
    assert payload["status_counts"]["candidate"] == 2
    assert payload["pending_count"] == 1
    assert pending_a["asset_id"] not in {row["asset_id"] for row in payload["items"]}


def test_exclude_pending_pages_over_remaining_rows(metadata_env):
    """exclude_pending=1 分页：窗口切在排除后的行集上。"""
    _candidate("日期边界", "使用支付日期作为订单日期边界", asset_type="rule", scope={})
    plain = _candidate("物流单号", "运单的物流编号")

    payload = _get_assets("?exclude_pending=1&page_size=1")
    assert [row["asset_id"] for row in payload["items"]] == [plain["asset_id"]]
    assert payload["total"] == 2  # total 仍按排除前口径


def test_exclude_pending_reports_filtered_total(metadata_env):
    """exclude_pending=1 响应携带 filtered_total（过滤后行数）：与分页窗口同口径。

    total 是排除前全量（页签计数语义，不动），分页窗口切在过滤后行集上，页数须按
    filtered_total 算。filtered_total = 过滤后行数，与分页窗口同口径；pending_only
    路径 total 本就是过滤后行数，字段同值不新增语义；grouped 路径 total 随组内
    成员走，不携带本字段。
    """
    pending_a = _candidate("日期边界", "使用支付日期作为订单日期边界", asset_type="rule", scope={})
    _candidate("物流单号", "运单的物流编号")

    payload = _get_assets("?exclude_pending=1")
    assert payload["total"] == 2, "total 口径不变（排除前全量，页签计数语义）"
    assert payload["filtered_total"] == 1, "filtered_total = 过滤后行数（与分页窗口同口径）"
    assert pending_a["asset_id"] not in {row["asset_id"] for row in payload["items"]}

    paged = _get_assets("?exclude_pending=1&page_size=1")
    assert paged["filtered_total"] == 1 and paged["next_page_token"] == "", \
        "过滤后只有 1 行：第一页就是最后一页，游标到底，不会再翻出空窗口"

    # pending_only / grouped 路径无此问题（total 本就是过滤后行数 / 随组内成员走），
    # 响应形态不变：不携带 filtered_total
    pending_only = _get_assets("?resolution_pending=1")
    assert pending_only["total"] == 1 and "filtered_total" not in pending_only
    grouped = _get_assets("?grouped=1&exclude_pending=1")
    assert "filtered_total" not in grouped


def test_exclude_pending_with_grouped_drops_pending_members(metadata_env):
    """grouped=1&exclude_pending=1：待决策成员不进组，仅含待决策成员的组整体消失。"""
    _candidate("日期边界", "使用支付日期作为订单日期边界", asset_type="rule", scope={})
    plain = _candidate("物流单号", "运单的物流编号")

    payload = _get_assets("?grouped=1&exclude_pending=1")
    assert payload["total_groups"] == 1
    members = {member["asset_id"] for group in payload["items"] for member in group["members"]}
    assert members == {plain["asset_id"]}
    assert all(member["resolution_pending"] is False for group in payload["items"] for member in group["members"])


def test_exclude_pending_takes_precedence_over_pending_only(metadata_env):
    """resolution_pending=1 与 exclude_pending=1 同传：以 exclude_pending 为准（互斥参数的既定选择）。"""
    _candidate("日期边界", "使用支付日期作为订单日期边界", asset_type="rule", scope={})
    plain = _candidate("物流单号", "运单的物流编号")

    payload = _get_assets("?resolution_pending=1&exclude_pending=1")
    assert {row["asset_id"] for row in payload["items"]} == {plain["asset_id"]}
