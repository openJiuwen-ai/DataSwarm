# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""analysis/shortcut.py + service.build_context 串行短路单测。

设计：``docs/archive/delivered/data-analysis-flow-shortcut-design.md`` §7 验收用例 V1-V9。

- 判定四条件正反例（词法高档 / 单术语 / 无歧义 / 链唯一）
- 短路包形态：无候选榜、选定指标即链指标、维值恒空、join 带出
- 漏斗编排：短路命中只跑术语路；判定不过复用术语路结果补跑三路；
  recall_more 永远全路；指标零候选标 no_metric_candidate + gap_terms
"""
from __future__ import annotations

from dataswarm.knowledge.engine.analysis import context_pack, graph_expand, recall as analysis_recall, service, shortcut
from dataswarm.knowledge.engine.analysis.graph_expand import Expansion
from dataswarm.knowledge.engine.analysis.model import GRAPH_MEASURES_PREFIX, RecallHit, RoadResult
from dataswarm.knowledge.engine.semantic.model import ColumnMeta, DatabaseMeta, DataSourceMeta, JoinPathMeta, MetadataSnapshot, TableMeta


# ==========================================================================
# 夹具
# ==========================================================================

def _term_hit(term_id: str, name: str, *, lexical: float | None = 0.9,
              vector: float | None = None, rrf: float = 0.016,
              token: str = "") -> RecallHit:
    channels: list[tuple[str, float]] = []
    matched_on: list[str] = []
    if lexical is not None:
        channels.append(("lexical", lexical))
        # 档位决定来源：精确别名恒 1.0，子串命中是 name/synonym 档（≤0.9）
        matched_on.append("alias" if lexical >= 1.0 else "like")
    if vector is not None:
        channels.append(("vector", vector))
        matched_on.append("emb")
    return RecallHit(kind="term", entity_id=term_id, label=name, channels=channels,
                     matched_on=matched_on, rrf_score=rrf,
                     payload={"term_id": term_id, "name": name,
                              "definition": f"{name}的口径", "synonyms": [],
                              "matched_token": token or name})


def _metric_hit(metric_key: str, term_id: str) -> RecallHit:
    return RecallHit(kind="metric", entity_id=metric_key, label=metric_key,
                     matched_on=[f"{GRAPH_MEASURES_PREFIX}:{term_id}"],
                     payload={"metric_key": metric_key, "revision_id": "rev-1",
                              "display_name": metric_key})


def _expansion(metrics: list[RecallHit]) -> Expansion:
    return Expansion(metrics=metrics, graph_status="ok", graph_path="graph_read")


def _term_road(hits: list[RecallHit]) -> RoadResult:
    return RoadResult("term", tuple(hits), "ok", raw_count=len(hits))


def _snapshot(*, with_join: bool = False) -> MetadataSnapshot:
    orders = [
        ColumnMeta("src", "mysql", "shop", "orders", "order_id",
                   data_type="bigint", ordinal=1, column_key="PRI", comment="订单号"),
        ColumnMeta("src", "mysql", "shop", "orders", "amount_cny",
                   data_type="decimal", ordinal=2, comment="订单金额"),
        ColumnMeta("src", "mysql", "shop", "orders", "customer_id",
                   data_type="bigint", ordinal=3, comment="客户ID"),
    ]
    customers = [
        ColumnMeta("src", "mysql", "shop", "customers", "customer_id",
                   data_type="bigint", ordinal=1, comment="客户ID"),
        ColumnMeta("src", "mysql", "shop", "customers", "region",
                   data_type="varchar", ordinal=2, comment="销售区域"),
    ]
    joins = []
    if with_join:
        joins.append(JoinPathMeta(
            source_id="src", source_type="mysql",
            left_column_id="col:mysql:src:shop.orders.customer_id",
            right_column_id="col:mysql:src:shop.customers.customer_id",
            left_table_id="tbl:mysql:src:shop.orders",
            right_table_id="tbl:mysql:src:shop.customers",
            source=["declared"], evidence={"level": "declared"}, status="confirmed"))
    return MetadataSnapshot(
        "snapshot:src:run-1", "run-1",
        DataSourceMeta("src", "mysql", "mysql://db:3306/shop"),
        [DatabaseMeta("src", "mysql", "shop")],
        [
            TableMeta("src", "mysql", "shop", "orders", columns=orders),
            TableMeta("src", "mysql", "shop", "customers", columns=customers),
        ],
        joins=joins,
    )


# ==========================================================================
# 判定四条件（V1-V3 的判定面）
# ==========================================================================

def test_verdict_eligible_single_term_unique_link():
    """V1：别名精确命中（问句完整提及）+ 单术语 + 无歧义 + 链唯一 → 短路。"""
    term = _term_hit("t_gmv", "商品交易总额", lexical=1.0)
    verdict = shortcut.term_shortcut_verdict(
        _term_road([term]), _expansion([_metric_hit("commerce.gmv", "t_gmv")]))
    assert verdict.eligible is True
    assert verdict.reasons == (shortcut.REASON_ELIGIBLE,)
    assert verdict.metric_hit is not None and verdict.metric_hit.entity_id == "commerce.gmv"
    assert verdict.term is not None and verdict.term["definition"] == "商品交易总额的口径"


def test_verdict_vector_only_not_eligible():
    """V2：向量单独命中（无词法通道）→ 不短路（语义相似 ≠ 用户说的就是它）。"""
    term = _term_hit("t_gmv", "商品交易总额", lexical=None, vector=0.72)
    verdict = shortcut.term_shortcut_verdict(
        _term_road([term]), _expansion([_metric_hit("commerce.gmv", "t_gmv")]))
    assert verdict.eligible is False
    assert shortcut.REASON_NOT_LEXICAL in verdict.reasons


def test_verdict_multi_lexical_terms_not_eligible():
    """命中两处完整提及（「GMV 和订单数」）→ 不短路：短路只锁 Top1，会答一半。"""
    first = _term_hit("t_gmv", "商品交易总额", lexical=1.0, rrf=0.017, token="GMV")
    second = _term_hit("t_cnt", "订单数", lexical=1.0, rrf=0.016, token="订单数")
    verdict = shortcut.term_shortcut_verdict(
        _term_road([first, second]),
        _expansion([_metric_hit("commerce.gmv", "t_gmv"),
                    _metric_hit("commerce.order_cnt", "t_cnt")]))
    assert verdict.eligible is False
    assert shortcut.REASON_MULTI_TERM in verdict.reasons


def test_verdict_ambiguous_not_eligible():
    """V3：同分多口径（非 alias 命中）→ 歧义硬否决，哪怕链完整。"""
    # 同 rrf 分 + 非 alias 命中（like 档）→ mark_ambiguity 标 ambiguous
    gross = RecallHit(kind="term", entity_id="t_gross", label="实付金额(含退款)",
                      channels=[("lexical", 0.9)], matched_on=["like"], rrf_score=0.016,
                      payload={"term_id": "t_gross", "name": "实付金额(含退款)",
                               "definition": "含退款", "synonyms": []})
    net = RecallHit(kind="term", entity_id="t_net", label="实付金额(不含退款)",
                    channels=[("lexical", 0.9)], matched_on=["like"], rrf_score=0.016,
                    payload={"term_id": "t_net", "name": "实付金额(不含退款)",
                             "definition": "不含退款", "synonyms": []})
    verdict = shortcut.term_shortcut_verdict(
        _term_road([gross, net]), _expansion([_metric_hit("commerce.gmv", "t_gross")]))
    assert verdict.eligible is False
    assert shortcut.REASON_AMBIGUOUS in verdict.reasons


def test_verdict_no_link_and_forked_link():
    """链空（没建模）与链分叉（一术语多指标）各自不短路。"""
    term = _term_hit("t_x", "时效金额")
    empty = shortcut.term_shortcut_verdict(_term_road([term]), _expansion([]))
    assert empty.eligible is False and shortcut.REASON_NO_LINK in empty.reasons

    forked = shortcut.term_shortcut_verdict(
        _term_road([term]),
        _expansion([_metric_hit("m.a", "t_x"), _metric_hit("m.b", "t_x")]))
    assert forked.eligible is False and shortcut.REASON_LINK_FORKED in forked.reasons


def test_verdict_no_term_hit():
    verdict = shortcut.term_shortcut_verdict(_term_road([]), _expansion([]))
    assert verdict.eligible is False and verdict.reasons == (shortcut.REASON_NO_TERM,)


def test_verdict_links_only_count_own_term():
    """链归属按 term_id 精确匹配——别的术语的链不算自己的。"""
    term = _term_hit("t_gmv", "商品交易总额")
    verdict = shortcut.term_shortcut_verdict(
        _term_road([term]), _expansion([_metric_hit("commerce.other", "t_other")]))
    assert verdict.eligible is False and shortcut.REASON_NO_LINK in verdict.reasons


def test_gap_terms_lists_unlinked_terms():
    """V4 的字段面：命中但无链的术语进 gap_terms（带口径摘要）。"""
    linked = _term_hit("t_gmv", "商品交易总额")
    orphan = _term_hit("t_x", "时效金额")
    gaps = shortcut.gap_terms(
        _term_road([linked, orphan]), _expansion([_metric_hit("commerce.gmv", "t_gmv")]))
    assert [gap["term_id"] for gap in gaps] == ["t_x"]
    assert gaps[0]["definition"] == "时效金额的口径"


# ==========================================================================
# 召回路选跑
# ==========================================================================

def test_recall_all_roads_subset(monkeypatch):
    called: list[str] = []
    seen_ws: dict[str, str] = {}

    def _stub(road: str, with_ws: bool):
        def _run(*args, **kwargs):
            called.append(road)
            if with_ws:  # 末位参数即 workspace_id（三路均显式收尾参）
                seen_ws[road] = args[-1]
            return _term_road([])
        return _run

    monkeypatch.setattr(analysis_recall, "_recall_terms", _stub("terms", False))
    monkeypatch.setattr(analysis_recall, "_recall_metrics", _stub("metrics", True))
    monkeypatch.setattr(analysis_recall, "_recall_schema", _stub("schema", True))
    monkeypatch.setattr(analysis_recall, "_recall_values", _stub("values", True))

    out = analysis_recall.recall_all("问题", "ws", roads=("terms",))
    assert called == ["terms"] and set(out) == {"terms"}

    called.clear()
    analysis_recall.recall_all("问题", "ws", roads=("metrics", "schema", "values"))
    # 多路并行后调度顺序不保证，断言语义是「跑了哪几路」而非先后
    assert sorted(called) == ["metrics", "schema", "values"]

    called.clear()
    analysis_recall.recall_all("问题", "ws")
    assert sorted(called) == ["metrics", "schema", "terms", "values"]
    # F-048 ②：workspace_id 必须传到每一路（values 路漏传曾静默关闭向量通道）
    assert seen_ws == {"metrics": "ws", "schema": "ws", "values": "ws"}


def test_recall_all_unknown_road_raises():
    """路名拼错必须炸——静默空跑会被误读成「召回不到」。"""
    try:
        analysis_recall.recall_all("问题", "ws", roads=("term",))
    except ValueError as exc:
        assert "未知召回路" in str(exc)
    else:
        raise AssertionError("未知路名应抛 ValueError")


def test_recall_all_parallel_propagates_workspace_context(monkeypatch):
    """③并行化后 worker 线程必须看到主线程工作空间（ContextVar 快照注入）。

    glossary resolve 等内部回源靠 ``workspace_context.current_workspace()``，
    线程池不自动传播 ContextVar——漏注入则 worker 里拿到缺省工作空间，
    术语路会在错误空间上检索。resolve 打桩绕开真实注册表（本测试只关心
    值的传播，不关心工作空间解析）。
    """
    from dataswarm.knowledge.engine.common import workspace_context

    class _Ws:
        workspace_id = "parallel-ws"

    monkeypatch.setattr(workspace_context, "resolve", lambda wid=None: _Ws())
    seen: dict[str, str] = {}

    def _probe(road: str):
        def _job(*args, **kwargs):
            seen[road] = workspace_context.current_workspace().workspace_id
            return _term_road([])
        return _job

    monkeypatch.setattr(analysis_recall, "_recall_terms", _probe("terms"))
    monkeypatch.setattr(analysis_recall, "_recall_metrics", _probe("metrics"))
    monkeypatch.setattr(analysis_recall, "_recall_schema", _probe("schema"))
    monkeypatch.setattr(analysis_recall, "_recall_values", _probe("values"))

    token = workspace_context.set_current("parallel-ws")
    try:
        analysis_recall.recall_all("问题", "ws")
    finally:
        workspace_context.reset(token)
    assert seen == {"terms": "parallel-ws", "metrics": "parallel-ws",
                    "schema": "parallel-ws", "values": "parallel-ws"}


# ==========================================================================
# 短路包形态（V1 的包面）
# ==========================================================================

def _install_metric_store(monkeypatch):
    """选定指标回填依赖的 store / semantic_link 打桩。"""
    from dataswarm.knowledge.engine.metrics import semantic_link
    from dataswarm.knowledge.engine.metrics import store as metric_store

    from dataswarm.knowledge.engine.glossary import db as glossary_db
    monkeypatch.setattr(glossary_db, "get_term", lambda term_id: {
        "term_id": term_id, "name": term_id, "definition": "Current concept", "status": "active",
        "scope": {}, "synonyms_list": []})
    monkeypatch.setattr(metric_store, "get_def_by_key",
                        lambda ws, key: type("M", (), {
                            "metric_key": key, "status": "active", "name": key,
                            "current_revision_id": "rev-1"})())
    monkeypatch.setattr(metric_store, "get_revision",
                        lambda rid: type("R", (), {
                            "revision_id": rid, "status": "published",
                            "display_name": "GMV",
                            # 候选阶段白名单回读（build_packs）消费这两个属性
                            "allowed_dimensions": [], "time_grains": [],
                            "definition_payload": lambda self: {"unit": "CNY", "time_dimension": "orders.paid_at"}})())
    monkeypatch.setattr(metric_store, "get_active_release",
                        lambda ws: type("Rel", (), {"release_id": "rel-1",
                                                    "status": "active"})())
    monkeypatch.setattr(semantic_link, "build_semantic_context",
                        lambda ws, key, rid: type("Ctx", (), {
                            "label": "GMV", "unit": "CNY", "operator": "SUM",
                            "formula_summary": "SUM(amount_cny)",
                            "definition_ref": "", "time_field": "orders.created_at",
                            "group_by_fields": ("orders.region",), "dependencies": (),
                            "numerator": "", "denominator": "", "warnings": ()})())


def test_shortcut_pack_shape(monkeypatch):
    """短路包：无候选榜、选定指标即链指标、维值恒空、绑定列标 matched。"""
    _install_metric_store(monkeypatch)
    snapshots = {"src": _snapshot(with_join=True)}
    expansion = Expansion(graph_status="ok", graph_path="graph_read")
    graph_expand._add_column_candidate(
        expansion, snapshots, "col:mysql:src:shop.orders.amount_cny", "graph:usesColumn")
    graph_expand._expand_schema_neighborhood(
        expansion, snapshots, [hit.entity_id for hit in expansion.columns], [])

    refs = [type("Ref", (), {"source_id": "src", "snapshot_id": "snapshot:src:run-1"})()]
    packs = context_pack.build_shortcut_packs(
        {"term_id": "t_gmv", "name": "商品交易总额", "definition": "∑订单实付",
         "synonyms": [], "ambiguous": False, "matched_on": ["alias"]},
        "commerce.gmv", expansion, "ws", snapshots, refs)

    assert packs.metrics_candidates == []          # 候选甄别正是省掉的那步
    assert [m["metric_key"] for m in packs.metrics_selected] == ["commerce.gmv"]
    assert packs.metrics_selected[0]["group_by_fields"] == ["orders.region"]
    assert [term["term_id"] for term in packs.glossary] == ["t_gmv"]

    orders = next(p for p in packs.schema_tables if p.table == "orders")
    assert "amount_cny" in orders.column_names()      # 绑定列
    assert "order_id" in orders.column_names()        # 同表填充列
    bound = {c["name"]: c["matched"] for c in orders.columns}
    assert bound["amount_cny"] is True and bound["order_id"] is False
    assert all(c["value_candidates"] == [] for c in orders.columns)
    # join 边随绑定列种子带出（否则多表口径写不出 SQL）
    assert orders.joins and orders.joins[0]["level"] == "declared"


# ==========================================================================
# 漏斗编排（V1/V4/V8）
# ==========================================================================

def _install_context_env(monkeypatch, snapshots, refs):
    from dataswarm.knowledge.engine.analysis import field_context

    from dataswarm.knowledge.engine.glossary import db as glossary_db
    monkeypatch.setattr(glossary_db, "get_term", lambda term_id: {
        "term_id": term_id, "name": term_id, "definition": "Current concept", "status": "active",
        "scope": {}, "synonyms_list": []})
    monkeypatch.setattr(field_context.repository, "read_field_profiles", lambda *_: {})
    from dataswarm.knowledge.engine.metrics import semantic_link

    monkeypatch.setattr(semantic_link, "current_snapshots",
                        lambda warnings: (refs, snapshots))
    monkeypatch.setattr(service.workspace_context, "current_workspace",
                        lambda: type("W", (), {"workspace_id": "ws"})())
    # 开放分析开关固定关闭（默认态）——测试不读本机真实 config
    from dataswarm.knowledge.engine.knowledge import retrieval, selection
    from dataswarm.knowledge.engine.analysis import full_context
    monkeypatch.setattr(service.store, "get_active_release", lambda _ws: None)
    monkeypatch.setattr(full_context, "catalog", lambda *_args: (None, {"strategy": "hybrid_recall"}))
    monkeypatch.setattr(retrieval, "retrieve", lambda *_args, **_kwargs: {
        "strategy": "lexical+embedding", "channel_status": "no_hit", "hits": [], "warnings": []})
    monkeypatch.setattr(selection, "visible_assets", lambda **_kwargs: [])


def test_build_context_shortcut_route(monkeypatch):
    """V1 编排面：短路命中 → 只跑术语路，其余三路标 skipped。"""
    _install_metric_store(monkeypatch)
    snapshots = {"src": _snapshot()}
    refs = [type("Ref", (), {"source_id": "src", "snapshot_id": "snapshot:src:run-1"})()]
    _install_context_env(monkeypatch, snapshots, refs)

    roads_called: list[tuple[str, ...] | None] = []

    def _fake_recall_all(question, workspace_id, *, source_ids=None, roads=None,
                         glossary_terms=None):
        roads_called.append(roads)
        return {"terms": _term_road([_term_hit("t_gmv", "商品交易总额", lexical=1.0)])}

    monkeypatch.setattr(service.recall, "recall_all", _fake_recall_all)

    def _fake_expand(results, ws, snaps, *, seed_bound_columns=False, **_kwargs):
        if "terms" in results:
            return _expansion([_metric_hit("commerce.gmv", "t_gmv")])
        expansion = Expansion(graph_status="ok", graph_path="graph_read")
        graph_expand._add_column_candidate(
            expansion, snaps, "col:mysql:src:shop.orders.amount_cny", "graph:usesColumn")
        return expansion

    monkeypatch.setattr(service.graph_expand, "expand", _fake_expand)

    result = service.build_context("上个月 GMV 多少")
    assert result["route"] == shortcut.ROUTE_TERM_SHORTCUT
    assert result["route_reasons"] == [shortcut.REASON_ELIGIBLE]
    assert result["shortcut"]["metric_key"] == "commerce.gmv"
    assert roads_called == [("terms",)]                      # 只跑一路
    assert result["recall"]["metrics"]["channel_status"] == "skipped"
    assert result["recall"]["terms"]["channel_status"] == "ok"
    assert result["packs"]["metrics_candidates"] == []
    assert result["ambiguities"] == [] and result["gap_terms"] == []
    assert result["scale_gate"]["strategy"] == "hybrid_recall"
    assert "open_analysis" not in result


def test_build_context_full_context_skips_embedding_and_recall_roads(monkeypatch):
    snapshots = {"src": _snapshot()}
    refs = [type("Ref", (), {"source_id": "src", "snapshot_id": "snapshot:src:run-1"})()]
    _install_context_env(monkeypatch, snapshots, refs)
    from dataswarm.knowledge.engine.analysis import full_context
    from dataswarm.knowledge.engine.analysis.model import ContextPacks

    monkeypatch.setattr(full_context, "catalog", lambda *_args: (
        ContextPacks(), {"strategy": "full_context", "embedding_called": False,
                         "chars": 10, "token_upper_bound": 20, "max_chars": 100,
                         "max_tokens": 100}))
    monkeypatch.setattr(service.recall, "recall_all", lambda *_args, **_kwargs: (_ for _ in ()).throw(
        AssertionError("scale gate should run before EMB/recall")))
    result = service.build_context("分析")
    assert result["route"] == "full_context"
    assert all(result["recall"][road]["channel_status"] == "skipped"
               for road in ("terms", "metrics", "schema"))
    # The value road only reads the dictionary on a full read; nothing matches "分析" here.
    assert result["recall"]["values"]["channel_status"] == "no_hit"
    assert result["scale_gate"]["embedding_called"] is False
    assert "open_analysis" not in result


def test_build_context_full_recall_reuses_term_road(monkeypatch):
    """V4 编排面：判定不过 → 术语路结果复用、补跑三路、零候选标出口。"""
    snapshots = {"src": _snapshot()}
    refs = [type("Ref", (), {"source_id": "src", "snapshot_id": "snapshot:src:run-1"})()]
    _install_context_env(monkeypatch, snapshots, refs)
    from dataswarm.knowledge.engine.metrics import store as metric_store

    monkeypatch.setattr(metric_store, "get_active_release", lambda ws: None)

    roads_called: list[tuple[str, ...] | None] = []
    term_calls: list[int] = []

    def _fake_recall_all(question, workspace_id, *, source_ids=None, roads=None,
                         glossary_terms=None):
        roads_called.append(roads)
        if roads == ("terms",):
            term_calls.append(1)
            return {"terms": _term_road([_term_hit("t_x", "时效金额")])}
        return {"metrics": RoadResult("metric", (), "no_hit"),
                "schema": RoadResult("column", (), "no_hit"),
                "values": RoadResult("value", (), "no_hit")}

    monkeypatch.setattr(service.recall, "recall_all", _fake_recall_all)
    monkeypatch.setattr(service.graph_expand, "expand",
                        lambda results, ws, snaps, *, seed_bound_columns=False, **_kwargs: _expansion([]))

    result = service.build_context("近 30 天时效金额走势")
    assert result["route"] == shortcut.ROUTE_FULL_RECALL
    assert shortcut.REASON_NO_LINK in result["route_reasons"]
    assert shortcut.REASON_NO_METRIC_CANDIDATE in result["route_reasons"]
    assert roads_called == [("terms",), ("metrics", "schema", "values")]
    assert len(term_calls) == 1                              # 术语路不重跑
    assert [gap["term_id"] for gap in result["gap_terms"]] == ["t_x"]
    assert "shortcut" not in result
    assert "open_analysis" not in result


def test_build_context_recall_more_always_full(monkeypatch):
    """V8：补召回轮永远四路全跑，不走短路判定。"""
    snapshots = {"src": _snapshot()}
    refs = [type("Ref", (), {"source_id": "src", "snapshot_id": "snapshot:src:run-1"})()]
    _install_context_env(monkeypatch, snapshots, refs)
    from dataswarm.knowledge.engine.metrics import store as metric_store

    # 候选阶段白名单回读（build_packs）走真实 get_def_by_key 会连元数据库——
    # 返回 None 走「回读失败不阻断候选」路径，本测试只关心四路全跑
    monkeypatch.setattr(metric_store, "get_def_by_key", lambda ws, key: None)
    monkeypatch.setattr(metric_store, "get_active_release", lambda ws: None)

    roads_called: list[tuple[str, ...] | None] = []

    def _fake_recall_all(question, workspace_id, *, source_ids=None, roads=None,
                         glossary_terms=None):
        roads_called.append(roads)
        return {
            "terms": _term_road([_term_hit("t_gmv", "商品交易总额")]),
            "metrics": RoadResult("metric", (), "no_hit"),
            "schema": RoadResult("column", (), "no_hit"),
            "values": RoadResult("value", (), "no_hit"),
        }

    monkeypatch.setattr(service.recall, "recall_all", _fake_recall_all)
    monkeypatch.setattr(service.graph_expand, "expand",
                        lambda results, ws, snaps, *, seed_bound_columns=False, **_kwargs:
                        _expansion([_metric_hit("commerce.gmv", "t_gmv")]))

    result = service.build_context("成分文本", mode=service.MODE_RECALL_MORE)
    assert result["route"] == shortcut.ROUTE_FULL_RECALL
    assert result["route_reasons"][0] == shortcut.REASON_RECALL_MORE
    # 补召回不判定短路，但术语路仍先跑——扩展词要注入 schema 路
    assert roads_called == [("terms",), ("metrics", "schema", "values")]


def test_glossary_words_injected_into_schema_road(monkeypatch):
    """第三级增益：术语规范名/别名进 schema 路词法检索词（nl2sql 式桥接）。"""
    from dataswarm.knowledge.engine.metrics import semantic_link

    hit = RecallHit(kind="term", entity_id="t_gmv", label="商品交易总额",
                   channels=[("lexical", 0.9)], matched_on=["alias"],
                   payload={"term_id": "t_gmv", "name": "商品交易总额",
                            "definition": "∑订单实付", "synonyms": ["成交额", "GMV"]})
    assert analysis_recall.glossary_words(_term_road([hit])) == [
        "商品交易总额", "成交额", "GMV"]

    captured: dict[str, tuple] = {}
    monkeypatch.setattr(semantic_link, "current_snapshots", lambda warnings: ([], {}))

    def _fake_search_terms(question, cap=12, extra_terms=()):
        captured["extra"] = tuple(extra_terms)
        return []

    monkeypatch.setattr(semantic_link, "search_terms", _fake_search_terms)
    # 快照缺席会提前返回——改用非空快照路径验证注入
    monkeypatch.setattr(semantic_link, "current_snapshots",
                        lambda warnings: ([object()], {"src": _snapshot()}))
    monkeypatch.setattr(semantic_link, "lexical_schema_hits",
                        lambda snapshots, terms, limit=50: [])
    monkeypatch.setattr(semantic_link, "emb_schema_hits",
                        lambda ws, q, snapshots: ({}, []))

    analysis_recall.recall_all("成交规模多少", "ws", roads=("schema",),
                               glossary_terms=["商品交易总额", "成交额"])
    assert captured["extra"] == ("商品交易总额", "成交额")


# ==========================================================================
# 漏斗层级（设计 ⑥ 的 A/B/C 分流）与选中证据等级（设计 ⑫）
# ==========================================================================

def test_route_tier_abc():
    """A 直达 / B 命中但不够格 / C 术语未命中——B 与 C 的改进动作完全不同。"""
    eligible = shortcut.ShortcutVerdict(True, (shortcut.REASON_ELIGIBLE,))
    assert shortcut.route_tier(eligible) == shortcut.TIER_A_SHORTCUT

    not_modeled = shortcut.ShortcutVerdict(False, (shortcut.REASON_NO_LINK,))
    assert shortcut.route_tier(not_modeled) == shortcut.TIER_B_UNION

    no_term = shortcut.ShortcutVerdict(False, (shortcut.REASON_NO_TERM,))
    assert shortcut.route_tier(no_term) == shortcut.TIER_C_LEXICAL

    assert shortcut.route_tier(None) == shortcut.TIER_C_LEXICAL   # 补召回轮


def test_evidence_tier_confirmed_vs_scored():
    """选中证据与 G 等级正交：顺人工确认关系找到的才是 confirmed。"""
    from dataswarm.knowledge.engine.analysis.context_pack import CONFIRMED_TIER, SCORED_TIER, evidence_tier_of

    linked = _metric_hit("commerce.gmv", "t_gmv")        # graph:measuresConcept:*
    assert evidence_tier_of(linked) == CONFIRMED_TIER

    guessed = RecallHit(kind="metric", entity_id="commerce.other", label="other",
                        channels=[("lexical", 0.9)], matched_on=["lexical:name"])
    assert evidence_tier_of(guessed) == SCORED_TIER

    by_column = RecallHit(kind="metric", entity_id="commerce.x", label="x",
                          matched_on=["graph:usesColumn"])   # 图来的但不是术语背书
    assert evidence_tier_of(by_column) == SCORED_TIER


def test_verdict_exact_name_dominates_substring_rival():
    """问句写全了「商品交易总额」→ 精确命中 1.0 压过只蹭到子串的 0.9，可短路。

    实测缺陷回归：原来只数「有几个硬命中」，1.0 与 0.9 被当成平等两票，
    于是完整写出术语名反而永远走不了直达。
    """
    exact = _term_hit("t_gmv", "商品交易总额", lexical=1.0, rrf=1 / 61,
                      token="商品交易总额")
    substring = _term_hit("t_nmv", "净交易总额", lexical=0.9, rrf=1 / 62,
                          token="交易总额")
    verdict = shortcut.term_shortcut_verdict(
        _term_road([exact, substring]), _expansion([_metric_hit("olist.gmv", "t_gmv")]))
    assert verdict.eligible is True, f"条件未过: {verdict.reasons}"
    assert verdict.metric_hit is not None and verdict.metric_hit.entity_id == "olist.gmv"


def test_verdict_tie_on_same_mention_still_blocked():
    """同一处提及且分数并列（只写「交易总额」）→ 真分不清，澄清不短路。"""
    gross = _term_hit("t_gmv", "商品交易总额", lexical=0.9, rrf=1 / 61, token="交易总额")
    net = _term_hit("t_nmv", "净交易总额", lexical=0.9, rrf=1 / 62, token="交易总额")
    verdict = shortcut.term_shortcut_verdict(
        _term_road([gross, net]), _expansion([_metric_hit("olist.gmv", "t_gmv")]))
    assert verdict.eligible is False
    assert shortcut.REASON_AMBIGUOUS in verdict.reasons
    assert shortcut.REASON_MULTI_TERM not in verdict.reasons   # 不是两件事，是分不清


def test_verdict_two_full_names_is_multi_intent():
    """「商品交易总额和净交易总额对比」→ 两处提及，互不包含 → 多诉求不短路。"""
    gross = _term_hit("t_gmv", "商品交易总额", lexical=1.0, rrf=1 / 61,
                      token="商品交易总额")
    net = _term_hit("t_nmv", "净交易总额", lexical=1.0, rrf=1 / 62, token="净交易总额")
    verdict = shortcut.term_shortcut_verdict(
        _term_road([gross, net]), _expansion([_metric_hit("olist.gmv", "t_gmv")]))
    assert verdict.eligible is False
    assert shortcut.REASON_MULTI_TERM in verdict.reasons


def test_verdict_substring_fragment_alone_not_eligible():
    """LIKE 碎片单独命中不得短路（2026-10-15 14:26 实测事故回归）。

    问「……Top10 商品品类配送慢且评价低」，「商品」二字被术语「商品交易
    总额」的 LIKE 兜底层命中（问句词 ⊂ 术语名，方向与 alias 层相反），
    原判据只看「有词法通道且分 ≥0.70」→ 四条件全过 → 短路把选定指标
    锁成 GMV，全程跑偏（产物 G3）。碎片碰撞不构成「提及」——条件①只认
    alias 精确档（问句完整包含术语名/别名）。
    """
    fragment = _term_hit("t_gmv", "商品交易总额", lexical=0.9, token="商品")
    verdict = shortcut.term_shortcut_verdict(
        _term_road([fragment]), _expansion([_metric_hit("olist.gmv", "t_gmv")]))
    assert verdict.eligible is False
    assert shortcut.REASON_NOT_LEXICAL in verdict.reasons


def test_verdict_fragment_rival_does_not_block_shortcut():
    """碎片对手不算「另一处提及」：Top1 完整提及 + 竞争者仅碎片命中 → 仍短路。

    条件②只数完整提及（alias 档）——LIKE 碎片命中既不触发短路、也不
    阻断短路（问「商品交易总额趋势」时不应被只蹭到「商品」的其他术语拖住）。
    """
    exact = _term_hit("t_gmv", "商品交易总额", lexical=1.0, rrf=1 / 61,
                      token="商品交易总额")
    fragment = _term_hit("t_margin", "商品毛利率", lexical=0.9, rrf=1 / 62,
                         token="商品")
    verdict = shortcut.term_shortcut_verdict(
        _term_road([exact, fragment]), _expansion([_metric_hit("olist.gmv", "t_gmv")]))
    assert verdict.eligible is True, f"条件未过: {verdict.reasons}"
