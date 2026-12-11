# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""EMB 向量召回通道测试（增补设计 D3）。

网络红线：全部用例注入**确定性向量桩**，不打真实嵌入端点（conftest 的
``_emb_off_by_default`` 已默认关通道，本文件的 ``emb_on`` 显式开启并打桩）。

桩不是随机向量而是**语义轴单位向量**——随机向量与任何查询的余弦都在 floor
以下，什么都测不到。语义轴模拟真实嵌入模型的跨语种能力：词面不同
（``channel`` vs ``渠道``）但语义相近 → 余弦高。这样才能验证「字面零命中、
EMB 单独把候选顶过 0.60 阈值」这条 D3 的核心主张。
"""
from __future__ import annotations

import dataclasses
import json
import math

import pytest

from dataswarm.knowledge.engine.metrics import embedding, semantic_link, versioning
from dataswarm.knowledge.engine.metrics.embedding import EmbedOutcome
from tests.unit_tests.web.conftest import OSSIE_EXAMPLE, WORKSPACE, write_published_snapshot

GMV = "commerce.gmv"
PAID_ORDERS = "commerce.paid_order_count"


def _semantic_recall_fake(tables_by_question: dict[str, list[dict]]):
    """FAISS 召回桩：问题 → 固定表级命中（深集成后 S 入口 EMB 走语义层 FAISS）。

    单测不打真实 faiss（Windows OpenBLAS 红线）；桩返回 vector_store.recall
    的输出结构，列命中经 semantic_link 的快照索引还原成稳定 node_id。
    """
    from dataswarm.knowledge.engine.semantic import vector_store

    def _recall(workspace_id: str, source_id: str, question: str, *, limit: int = 20):
        tables = tables_by_question.get(question, [])
        return {"tables": [dict(t) for t in tables], "query_vectors": [], "warnings": []}

    return _recall, vector_store


def _spec_json(metric: str) -> str:
    """意图解析层的桩响应：按地区汇总的 QuerySpec。"""
    return json.dumps({
        "spec": {"metrics": [metric], "group_by": ["orders.region"],
                 "time": {"dimension": "orders.paid_at", "start": "2026-08-01",
                          "end_exclusive": "2026-09-01"}},
        "clarifications": []})

# 语义轴 → 别名。别名覆盖中英文两侧，模拟 bge-m3 的跨语种对齐能力。
# 别名要**足够具体**：曾用裸 "order" 做「订单」轴别名，结果 "orders.channel"
# 里的子串 order 让每条列文档都多吃一个轴，余弦被稀释到 0.707（校准后 0.59，
# 差 0.01 不过阈值）——真实嵌入按概念对齐，不会这么字面。
_AXES: dict[str, tuple[str, ...]] = {
    "渠道": ("渠道", "channel", "通路"),
    "金额": ("金额", "amount", "钱", "成交额", "gmv"),
    "客单价": ("客单价", "aov", "平均每单"),
    "地区": ("地区", "region", "区域"),
    "时间": ("时间", "paid_at", "日期", "月份"),
    "状态": ("状态", "pay_status"),
    "订单": ("订单", "order_count", "单量", "笔数", "下单", "几单"),
}
_AXIS_ORDER = sorted(_AXES)


def _axis_vector(text: str) -> tuple[float, ...]:
    """文本 → 语义轴单位向量（无命中则零向量）。"""
    low = text.lower()
    hits = {ax for ax in _AXIS_ORDER if any(a in low for a in _AXES[ax])}
    if not hits:
        return tuple(0.0 for _ in _AXIS_ORDER)
    weight = 1.0 / math.sqrt(len(hits))
    return tuple(weight if ax in hits else 0.0 for ax in _AXIS_ORDER)


class _FakeEmbed:
    """确定性嵌入桩，记录调用文本以便断言缓存复用。"""

    def __init__(self, error: str = "") -> None:
        self.error = error
        self.texts: list[str] = []

    def __call__(self, texts, *, timeout_s: int = 20) -> EmbedOutcome:
        batch = list(texts)
        self.texts.extend(batch)
        if self.error:
            return EmbedOutcome(error=self.error)
        # texts 必须回带（与真实 embed_texts 同契约）：多向量归因靠它
        return EmbedOutcome(vectors=tuple(_axis_vector(t) for t in batch),
                            model="fake-emb", dims=len(_AXIS_ORDER),
                            texts=tuple(batch))

    @property
    def calls(self) -> int:
        return len(self.texts)


@pytest.fixture
def emb_on(monkeypatch, tmp_path):
    """开启 EMB 通道并注入向量桩；缓存目录钉在 tmp（绝不写真实 home）。

    Returns:
        ``_FakeEmbed`` 实例（可断言嵌入了哪些文本）。
    """
    fake = _FakeEmbed()
    monkeypatch.setenv("DATASWARM_METRICS_EMB_ENABLED", "true")
    monkeypatch.setenv("DATASWARM_METRICS_EMB_DIR", str(tmp_path / "emb-root"))
    monkeypatch.setattr(embedding, "emb_available", lambda: True)
    monkeypatch.setattr(embedding, "emb_model", lambda: "fake-emb")
    monkeypatch.setattr(embedding, "embed_texts", fake)
    # 进程内 memo 是模块级状态，且 demo 的 snapshot_id 是内容哈希（各测试相同）
    # → 不清就会跨测试命中，让「缓存文件已写出」这类断言空过
    embedding._INDEX_MEMO.clear()
    # 问句向量缓存同理（F-048 ①）：不清则同问句测试吃到前一个测试的缓存
    embedding._QUERY_VEC_CACHE.clear()
    yield fake
    embedding._INDEX_MEMO.clear()
    embedding._QUERY_VEC_CACHE.clear()


def _publish(e2e, extra_column: str | None = None):
    """导入 + 确认候选映射 + 发布（可选先给业务库加一列无指标绑定的列）。"""
    if extra_column:
        import sqlite3

        with sqlite3.connect(str(e2e["tmp_path"] / "business.db")) as conn:
            conn.execute(f"ALTER TABLE orders ADD COLUMN {extra_column} TEXT")
    versioning.import_ossie(
        OSSIE_EXAMPLE.read_text(encoding="utf-8"), WORKSPACE, target_db_type="sqlite",
        datasource_resolver=lambda alias: e2e["business_ref"] if alias == "biz_sales" else None)
    from dataswarm.knowledge.engine.metrics import store

    revision_ids = [r.revision_id for m in store.list_defs(WORKSPACE)
                    for r in store.list_revisions(m.metric_id)]
    for revision_id in revision_ids:
        for mapping in store.list_concept_maps(revision_id, status="candidate"):
            if mapping.relation_type in ("numerator", "denominator"):
                versioning.confirm_mapping(mapping.mapping_id, confirmed_by="emb-test")
    write_published_snapshot(e2e)
    versioning.publish_release(WORKSPACE, revision_ids, graph_adapter=e2e["graph_adapter"],
                               label="emb", published_by="t")
    return store.get_active_release(WORKSPACE).release_id


# ==========================================================================
# 校准：常量必须钉住实测锚点
# ==========================================================================
def test_calibrate_uses_measured_anchors(monkeypatch):
    """校准映射钉住实测分布：off-topic 归零、强命中越过 0.60 阈值。

    锚点来自真实 bge-m3 实测（模块 docstring 表）：裸列名语料的 off-topic
    上界 0.478 必须归零，富语料强命中 0.712 必须 ≥0.60 才能单独触发路由。
    """
    monkeypatch.delenv(embedding.EMB_FLOOR_ENV, raising=False)
    monkeypatch.delenv(embedding.EMB_CEIL_ENV, raising=False)
    assert embedding.calibrate(0.478) == 0.0, "off-topic 上界必须归零"
    assert embedding.calibrate(0.417) == 0.0
    assert embedding.calibrate(0.50) == 0.0
    assert embedding.calibrate(0.712) == pytest.approx(0.606, abs=0.01)
    assert embedding.calibrate(0.787) == pytest.approx(0.82, abs=0.01)
    assert embedding.calibrate(0.85) == 1.0
    assert embedding.calibrate(0.99) == 1.0, "上界封顶"
    # 单调不减
    samples = [embedding.calibrate(x / 100) for x in range(30, 100)]
    assert samples == sorted(samples)


def test_calibrate_bounds_overridable_by_env(monkeypatch):
    """换模型后可用 env 重设 floor/ceil，不必改代码；非法值退回默认。"""
    monkeypatch.setenv(embedding.EMB_FLOOR_ENV, "0.30")
    monkeypatch.setenv(embedding.EMB_CEIL_ENV, "0.70")
    assert embedding.calibrate(0.30) == 0.0
    assert embedding.calibrate(0.50) == pytest.approx(0.5)
    assert embedding.calibrate(0.70) == 1.0

    monkeypatch.setenv(embedding.EMB_FLOOR_ENV, "不是数字")
    assert embedding.calibrate(0.30) == 0.0, "非法 floor 必须退回默认而不是崩"


def test_calibrate_degenerate_bounds_return_zero(monkeypatch):
    """floor ≥ ceil（误配）→ 一律 0 分，绝不放大成 1.0 污染召回。"""
    monkeypatch.setenv(embedding.EMB_FLOOR_ENV, "0.9")
    monkeypatch.setenv(embedding.EMB_CEIL_ENV, "0.5")
    assert embedding.calibrate(0.95) == 0.0
    assert embedding.calibrate(0.7) == 0.0


# ==========================================================================
# 降级：未配置 / 调用失败都只关通道，不阻断召回
# ==========================================================================
def test_emb_disabled_records_unavailable_and_still_recalls(e2e):
    """通道关闭（conftest 默认）→ schema 侧记 unavailable，指标词法照常。"""
    _publish(e2e)
    from dataswarm.knowledge.engine.metrics import store

    warnings: list[str] = []
    _refs, snapshots = semantic_link.current_snapshots(warnings)
    _hits, _confidence = semantic_link.schema_recall(
        WORKSPACE, "支付成交额", snapshots, warnings=warnings)
    assert embedding.WARN_UNAVAILABLE in warnings
    lexical = {m.metric_key for m, _s, _via
               in store.search_defs(WORKSPACE, "支付成交额")}
    assert lexical, "词法路必须照常工作"
    assert GMV in lexical


def _set_embed_node(monkeypatch, node: dict) -> None:
    """让引擎配置里的 embed 节点返回指定的内容，不读磁盘。"""
    monkeypatch.setattr(embedding, "_embed_node", lambda: node)


def test_emb_kill_switch_overrides_config(monkeypatch):
    """``DATASWARM_METRICS_EMB_ENABLED=false`` 优先于已配置的嵌入模型。"""
    _set_embed_node(monkeypatch, {"api_key": "k", "base_url": "https://emb.example/v1", "model": "m"})
    monkeypatch.setenv("DATASWARM_METRICS_EMB_ENABLED", "false")
    assert embedding.emb_available() is False
    monkeypatch.setenv("DATASWARM_METRICS_EMB_ENABLED", "true")
    assert embedding.emb_available() is True


_EMB_VARS = ("EMBED_KEY", "EMBED_API_KEY", "EMBED_BASE", "EMBED_BASE_URL",
             "EMBED_MODEL", "EMBEDDING_MODEL")


def test_embed_settings_env_wins_over_engine_config(monkeypatch):
    """嵌入模型的三项配置：环境变量优先，其次是引擎配置文件的 embed 节点，缺的项逐项补齐。"""
    _set_embed_node(
        monkeypatch, {"api_key": "k-config", "base_url": "https://emb.example/v1", "model": "m-config"})
    for var in _EMB_VARS:
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("EMBED_API_KEY", "k-env")
    assert embedding.embed_settings() == {
        "api_key": "k-env", "base_url": "https://emb.example/v1", "model": "m-config"}
    monkeypatch.setenv("EMBEDDING_MODEL", "m-env")
    assert embedding.emb_model() == "m-env"


def test_embed_settings_without_any_configuration(monkeypatch):
    _set_embed_node(monkeypatch, {})
    for var in _EMB_VARS:
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("DATASWARM_METRICS_EMB_ENABLED", "true")
    assert embedding.embed_settings() == {"api_key": "", "base_url": "", "model": ""}
    assert embedding.emb_available() is False


class _FakeEmbeddingService:
    """记录引擎的嵌入客户端发出的请求，并按 OpenAI 兼容接口的格式应答。"""

    def __init__(self, status: int = 200, payload: dict | None = None) -> None:
        self.status = status
        self.payload = payload
        self.requests: list[tuple[str, dict, dict]] = []

    async def __aenter__(self) -> "_FakeEmbeddingService":
        return self

    async def __aexit__(self, *_args) -> bool:
        return False

    async def post(self, url, headers=None, json=None):
        import httpx

        self.requests.append((url, headers, json))
        data = [{"index": index, "embedding": [float(len(text)), 1.0]} for index, text in enumerate(json["input"])]
        return httpx.Response(self.status, json=self.payload or {"data": data}, request=httpx.Request("POST", url))


def _use_embedding_service(monkeypatch, service: _FakeEmbeddingService) -> None:
    monkeypatch.setattr(embedding.httpx, "AsyncClient", lambda **_kwargs: service)
    monkeypatch.setenv("DATASWARM_METRICS_EMB_ENABLED", "true")
    _set_embed_node(monkeypatch, {"api_key": "k", "base_url": "https://emb.example/v1/embeddings", "model": "bge"})
    for var in _EMB_VARS:
        monkeypatch.delenv(var, raising=False)


def test_embed_texts_calls_openai_compatible_endpoint_in_batches(monkeypatch):
    service = _FakeEmbeddingService()
    _use_embedding_service(monkeypatch, service)
    monkeypatch.setattr(embedding, "EMB_BATCH", 2)

    outcome = embedding.embed_texts(["a", "bb", "ccc"])

    assert outcome.ok and outcome.model == "bge" and outcome.dims == 2
    assert outcome.vectors == ((1.0, 1.0), (2.0, 1.0), (3.0, 1.0))
    assert outcome.texts == ("a", "bb", "ccc")
    # 地址末尾的 /embeddings 会被去掉再拼接；每批最多 EMB_BATCH 条
    assert [request[0] for request in service.requests] == ["https://emb.example/v1/embeddings"] * 2
    assert service.requests[0][1]["Authorization"] == "Bearer k"
    assert service.requests[0][2] == {"model": "bge", "input": ["a", "bb"], "encoding_format": "float"}
    assert service.requests[1][2]["input"] == ["ccc"]


def test_embed_texts_reports_endpoint_failures_without_raising(monkeypatch):
    service = _FakeEmbeddingService(status=500, payload={"error": "quota exceeded"})
    _use_embedding_service(monkeypatch, service)

    outcome = embedding.embed_texts(["a"])

    assert not outcome.ok and outcome.vectors == ()
    assert outcome.error.startswith("emb_failed:RuntimeError")


def test_embed_texts_rejects_incomplete_answers(monkeypatch):
    service = _FakeEmbeddingService(payload={"data": [{"index": 0, "embedding": [1.0]}]})
    _use_embedding_service(monkeypatch, service)

    outcome = embedding.embed_texts(["a", "b"])

    assert not outcome.ok and outcome.vectors == ()
    assert outcome.error == "emb_failed:RuntimeError"


def test_cosine_similarity():
    assert embedding.cosine([1, 0], [0, 1]) == 0.0
    assert embedding.cosine([1, 2], [2, 4]) == pytest.approx(1.0)
    assert embedding.cosine([1, 0], [-1, 0]) == pytest.approx(-1.0)
    assert embedding.cosine([1], [1, 2]) == 0.0, "维度不等"
    assert embedding.cosine([], []) == 0.0
    assert embedding.cosine([0, 0], [1, 1]) == 0.0, "零向量"


def test_embed_failure_degrades_with_warning(e2e, monkeypatch):
    """语义层检索失败（如余额不足/超时）→ 记降级 warning，不抛、指标词法照常。"""
    _publish(e2e)
    from dataswarm.knowledge.engine.metrics import store
    from dataswarm.knowledge.engine.semantic import vector_store

    def _boom(*args, **kwargs):
        raise RuntimeError("emb down")

    monkeypatch.setattr(vector_store, "recall", _boom)
    warnings: list[str] = []
    _refs, snapshots = semantic_link.current_snapshots(warnings)
    _hits, _confidence = semantic_link.schema_recall(
        WORKSPACE, "支付成交额", snapshots, warnings=warnings)
    assert "semantic_vector_recall_failed:RuntimeError" in warnings
    lexical = {m.metric_key for m, _s, _via
               in store.search_defs(WORKSPACE, "支付成交额")}
    assert lexical, "失败只关 EMB 通道，词法结果必须还在"
    assert GMV in lexical


# ==========================================================================
# M 入口：EMB 单独把词法零命中的指标顶过阈值
# ==========================================================================
def test_emb_schema_hit_propagates_to_metric(e2e, emb_on, monkeypatch):
    """S→M：「卖了多少钱」FAISS 命中 amount_cny 列，经绑定反查传导到 GMV。

    这是 R2 的 EMB 版本：指标名一个词都没提，靠 schema 语义命中（语义层
    FAISS 召回，桩注入）+ propagate_to_metrics 传导拿到指标。
    """

    release_id = _publish(e2e)
    question = "卖了多少钱"
    recall, vector_store = _semantic_recall_fake({question: [{
        "table_name": "orders", "score": 0.0,
        "columns": [{"column_name": "amount_cny", "score": 0.90, "emb_via": question}],
    }]})
    monkeypatch.setattr(vector_store, "recall", recall)

    warnings: list[str] = []
    _refs, snapshots = semantic_link.current_snapshots(warnings)
    schema_hits, _confidence = semantic_link.schema_recall(
        WORKSPACE, question, snapshots, warnings=warnings)
    assert [h.logical for h in schema_hits] == ["orders.amount_cny"]
    assert schema_hits[0].matched_on == ("emb",)
    release = versioning_release(release_id)
    propagated = semantic_link.propagate_to_metrics(
        WORKSPACE, release, snapshots, schema_hits)
    assert propagated.get(GMV, 0.0) > 0.0, "EMB schema 命中必须传导到指标"


def test_weak_schema_hits_do_not_propagate(e2e, emb_on):
    """噪声级 schema 命中不得传导到指标（回归：真机实测到的误澄清事故）。

    真机 bge-m3 + metrics-demo 上，「各销售渠道的订单量分布」的弱 schema 命中
    （校准后 0.05）经传导以近零值激活 W_SCHEMA 通道；置信度是「有信号通道的
    加权均值」，于是词法 0.90 的强命中被稀释到 0.57 → 误澄清。
    """
    release_id = _publish(e2e)
    _refs, snapshots = semantic_link.current_snapshots()
    release = versioning_release(release_id)
    column = snapshots["biz_sales"].tables[0].columns
    amount = next(c for c in column if c.name == "amount_cny")
    strong = semantic_link.SchemaHit(
        node_id=amount.node_id, node_type="col",
        label="amount_cny", logical="orders.amount_cny",
        score=0.90, matched_on=("emb",))
    weak = dataclasses.replace(strong, score=semantic_link.SCHEMA_PROPAGATE_MIN - 0.01)

    propagated = semantic_link.propagate_to_metrics(
        WORKSPACE, release, snapshots, [strong])
    assert GMV in propagated, "真信号必须传导（R2 依赖它）"
    assert propagated[GMV] == pytest.approx(0.90 * semantic_link.SCHEMA_PROPAGATION)

    assert semantic_link.propagate_to_metrics(
        WORKSPACE, release, snapshots, [weak]) == {}, "噪声级命中不得传导"


def versioning_release(release_id: str):
    """按 id 取 release（weak 传导测试用）。"""
    from dataswarm.knowledge.engine.metrics import store

    release = store.get_release(release_id)
    assert release is not None
    return release


# ==========================================================================
# S 入口：EMB 单独触发 R3（用户原始场景「用户ID/渠道分布」）
# ==========================================================================
def test_emb_only_schema_hit_routes_r3(e2e, emb_on, monkeypatch):
    """纯中文问「各销售渠道」，catalog 里只有裸列名 channel → 仅 FAISS 能命中。"""
    _publish(e2e, extra_column="channel")
    question = "各销售渠道的取值分布"

    # 对照：无 FAISS 命中 + 字面零命中 → schema 召回零命中（词法救不了）
    monkeypatch.setattr(embedding, "emb_available", lambda: False)
    warnings: list[str] = []
    _refs, snapshots = semantic_link.current_snapshots(warnings)
    off_hits, _off_conf = semantic_link.schema_recall(
        WORKSPACE, question, snapshots, warnings=warnings)
    assert not off_hits, "无 EMB 时字面零命中，schema 召回为空"
    monkeypatch.setattr(embedding, "emb_available", lambda: True)

    recall, vector_store = _semantic_recall_fake({question: [{
        "table_name": "orders", "score": 0.0,
        "columns": [{"column_name": "channel", "score": 0.90, "emb_via": question}],
    }]})
    monkeypatch.setattr(vector_store, "recall", recall)

    warnings = []
    hits, confidence = semantic_link.schema_recall(
        WORKSPACE, question, snapshots, warnings=warnings)
    assert hits, "FAISS 命中必须能接回快照对象"
    top = hits[0]
    assert top.logical == "orders.channel"
    assert top.matched_on == ("emb",)
    assert top.node_type == "col"
    assert confidence > 0.0
    # R3 信号：schema 强命中 + 无指标绑定（传导为空，explore 端点消费，
    # 不在指标层执行——传导断言见 test_metrics_v4_routing R3）


def test_emb_and_lexical_schema_hits_merge_by_max(e2e, emb_on, monkeypatch):
    """词法与 EMB 命中同一节点时取 max，不重复计两个命中。"""
    _publish(e2e, extra_column="channel")
    question = "channel 渠道的取值分布"
    recall, vector_store = _semantic_recall_fake({question: [{
        "table_name": "orders", "score": 0.0,
        # 语义轴满格命中（校准分 1.0）> 词法精确命中 0.95，验证取 max 归并
        "columns": [{"column_name": "channel", "score": 1.0, "emb_via": "渠道"}],
    }]})
    monkeypatch.setattr(vector_store, "recall", recall)
    # 字面含 channel（词法命中）+ 语义含渠道（FAISS 命中）→ 同一节点
    warnings: list[str] = []
    _refs, snapshots = semantic_link.current_snapshots(warnings)
    hits, _confidence = semantic_link.schema_recall(
        WORKSPACE, question, snapshots, warnings=warnings)
    channel_hits = [h for h in hits if h.logical == "orders.channel"]
    assert len(channel_hits) == 1, "同节点必须合并成一条"
    assert "emb" in channel_hits[0].matched_on
    assert channel_hits[0].score > 0.95, "归并取 max（EMB 1.0 > 词法 0.95）"


# ==========================================================================
# 缓存：embed 一次召回多次（增量、按 scope、模型变更作废）
# ==========================================================================
def test_vector_cache_reused_across_calls(e2e, emb_on, tmp_path):
    """第二次召回只嵌查询向量组（整句+短语），文档向量全部走缓存。"""
    release_id = _publish(e2e, extra_column="channel")
    docs = embedding.metric_docs(WORKSPACE)
    embedding.load_or_build(workspace_id=WORKSPACE, scope_id=f"metric-{release_id}",
                            docs=docs, warnings=[])
    cold = emb_on.calls
    assert cold > 1, "冷启动应嵌入文档 + 查询向量组"

    emb_on.texts.clear()
    # 问句向量缓存（F-048 ①）是另一层正交机制（同问句跨调用复用）；
    # 本测试聚焦文档向量的 scope 缓存——清掉问句缓存，热路径才会
    # 重新嵌「查询向量组」，原断言力度不变。
    embedding._QUERY_VEC_CACHE.clear()
    embedding.query_vectors("支付成交额")
    warm = list(emb_on.texts)
    assert warm and warm[0] == "支付成交额", "首向量必须是整句原文"
    phrases = embedding._query_phrases("支付成交额")
    assert set(warm) <= {"支付成交额"} | set(phrases), \
        f"热路径只该嵌查询向量组（整句+短语），实得 {warm}"
    assert all("commerce" not in t or t == "支付成交额" for t in warm), "文档向量不得重嵌"

    cache_dir = tmp_path / "emb-root" / WORKSPACE
    assert list(cache_dir.glob("metric-*.json")), "metric scope 缓存必须落盘"
    # schema 侧向量已并轨语义层 FAISS（深集成），metrics 侧只缓存 metric scope


def test_process_memo_skips_cache_file_parsing(e2e, emb_on, monkeypatch):
    """文档集与模型都没变 → 走进程内 memo，不再解析缓存文件。

    缓存是 JSON 浮点（实测 ≈23KB/节点·1024 维），800 列的库约 18MB；
    每次召回都 json.loads 一遍是秒级开销。
    """
    docs = [("k1", "成交额 gmv"), ("k2", "订单数 order")]
    first = embedding.load_or_build(workspace_id=WORKSPACE, scope_id="memo-scope",
                                    docs=docs, warnings=[])
    assert first is not None and len(first) == 2

    def _boom(*args, **kwargs):
        raise AssertionError("memo 命中时不该再读缓存文件")

    monkeypatch.setattr(embedding, "_read_cache", _boom)
    second = embedding.load_or_build(workspace_id=WORKSPACE, scope_id="memo-scope",
                                     docs=docs, warnings=[])
    assert second is first, "同文档集同模型必须复用同一份索引"

    # 文档变了 → memo 失效，回到读文件 + 增量嵌入路径
    monkeypatch.setattr(embedding, "_read_cache", lambda *a, **k: {})
    emb_on.texts.clear()
    changed = embedding.load_or_build(
        workspace_id=WORKSPACE, scope_id="memo-scope",
        docs=[("k1", "成交额 gmv"), ("k2", "订单笔数")], warnings=[])
    assert changed is not None and changed is not first
    assert "订单笔数" in emb_on.texts, "变更的文档必须重嵌"


def test_cache_is_incremental_on_doc_change(e2e, emb_on, tmp_path):
    """文档变更后只重嵌变更项，其余复用缓存。"""
    _publish(e2e)
    docs = [("k1", "成交额 gmv"), ("k2", "订单数 order"), ("k3", "客单价 aov")]
    index = embedding.load_or_build(workspace_id=WORKSPACE, scope_id="unit-scope",
                                    docs=docs, warnings=[])
    assert index is not None and len(index) == 3
    assert emb_on.calls == 3

    emb_on.texts.clear()
    changed = [("k1", "成交额 gmv"), ("k2", "订单笔数 order count"), ("k3", "客单价 aov")]
    index2 = embedding.load_or_build(workspace_id=WORKSPACE, scope_id="unit-scope",
                                     docs=changed, warnings=[])
    assert emb_on.texts == ["订单笔数 order count"], "只重嵌变更的那一条"
    assert index2 is not None and len(index2) == 3


def test_cache_invalidated_when_model_changes(e2e, emb_on, monkeypatch):
    """换模型 → 向量空间不可比，整份缓存作废重嵌。"""
    docs = [("k1", "成交额 gmv"), ("k2", "订单数 order")]
    embedding.load_or_build(workspace_id=WORKSPACE, scope_id="model-scope",
                            docs=docs, warnings=[])
    assert emb_on.calls == 2

    monkeypatch.setattr(embedding, "emb_model", lambda: "another-model")
    emb_on.texts.clear()
    index = embedding.load_or_build(workspace_id=WORKSPACE, scope_id="model-scope",
                                    docs=docs, warnings=[])
    assert sorted(emb_on.texts) == ["成交额 gmv", "订单数 order"], "换模型必须全量重嵌"
    assert index is not None and index.model == "another-model"


def test_docs_cap_warns_and_truncates(e2e, emb_on, monkeypatch):
    """文档超上限 → 截断 + 记 emb_docs_capped，不静默吞掉规模问题。"""
    monkeypatch.setattr(embedding, "EMB_MAX_DOCS", 2)
    docs = [(f"k{i}", f"文本 {i}") for i in range(5)]
    warnings: list[str] = []
    index = embedding.load_or_build(workspace_id=WORKSPACE, scope_id="cap-scope",
                                    docs=docs, warnings=warnings)
    assert embedding.WARN_DOCS_CAPPED in warnings
    assert index is not None and len(index) == 2
    assert emb_on.calls == 2


def test_rank_drops_below_floor_and_caps_topk():
    """floor 以下不进结果；结果按分数降序且受 top-k 限制。"""
    entries = tuple(
        embedding.VectorEntry(key=f"k{i}", doc_hash=str(i), vector=_axis_vector(text))
        for i, text in enumerate(
            ["channel 渠道", "region 地区", "amount 金额", "paid_at 时间",
             "pay_status 状态", "order 订单", "客单价 aov", "无关文本", "另一条无关"])
    )
    index = embedding.VectorIndex(scope_id="s", model="fake-emb", dims=len(_AXIS_ORDER),
                                  entries=entries)
    ranked = embedding.rank(index, [_axis_vector("渠道分布")], limit=3)
    assert ranked[0][0] == "k0" and ranked[0][1] == pytest.approx(1.0)
    assert len(ranked) == 1, "无关文档余弦为 0，必须被 floor 丢掉而不是凑满 top-k"
    assert embedding.rank(index, ()) == []


# ==========================================================================
# 文档清单与脱敏红线
# ==========================================================================
# （schema_docs 发布期清单两用例随探查链路退役删除：深集成后 schema 侧 EMB
#  走语义层 FAISS（vector_store.recall），metrics 侧只缓存 metric scope）


def test_metric_docs_exclude_expression_and_credentials(e2e, emb_on, tmp_path):
    """脱敏红线：缓存与文档里不得出现表达式原文、连接串、凭据。"""
    _publish(e2e)
    from dataswarm.knowledge.engine.metrics import store

    release_id = store.get_active_release(WORKSPACE).release_id
    embedding.load_or_build(workspace_id=WORKSPACE, scope_id=release_id,
                            docs=embedding.metric_docs(WORKSPACE), warnings=[])

    docs = dict(embedding.metric_docs(WORKSPACE))
    assert GMV in docs
    blob = "\n".join(docs.values())
    cache_dir = tmp_path / "emb-root" / WORKSPACE
    blob += "\n" + "\n".join(
        p.read_text(encoding="utf-8") for p in cache_dir.glob("*.json"))
    for forbidden in ("CASE WHEN", "SUM(", "sqlite://", "password", "api_key"):
        assert forbidden not in blob, f"{forbidden} 泄漏进 EMB 文档/缓存"


def test_cache_written_atomically_without_tmp_leftovers(e2e, emb_on, tmp_path):
    """原子写：不留 .tmp 残留文件，且缓存可被重新读回。"""
    _publish(e2e)
    embedding.load_or_build(workspace_id=WORKSPACE, scope_id="atomic",
                            docs=[("k1", "成交额 gmv")], warnings=[])
    cache_dir = tmp_path / "emb-root" / WORKSPACE
    assert list(cache_dir.glob("*.tmp")) == []
    raw = json.loads((cache_dir / "atomic.json").read_text(encoding="utf-8"))
    assert raw["model"] == "fake-emb"
    assert "k1" in raw["entries"]


def test_corrupt_cache_is_rebuilt_not_fatal(e2e, emb_on, tmp_path):
    """缓存文件损坏 → 当空重建，不抛异常。"""
    cache_dir = tmp_path / "emb-root" / WORKSPACE
    cache_dir.mkdir(parents=True, exist_ok=True)
    (cache_dir / "broken.json").write_text("{ not json", encoding="utf-8")
    index = embedding.load_or_build(workspace_id=WORKSPACE, scope_id="broken",
                                    docs=[("k1", "成交额 gmv")], warnings=[])
    assert index is not None and len(index) == 1


def test_no_docs_records_index_empty(e2e, emb_on):
    """无文档可嵌 → 记 emb_index_empty 并返回 None，不发请求。"""
    warnings: list[str] = []
    index = embedding.load_or_build(workspace_id=WORKSPACE, scope_id="empty",
                                    docs=[], warnings=warnings)
    assert index is None
    assert embedding.WARN_INDEX_EMPTY in warnings
    assert emb_on.calls == 0


# ==========================================================================
# 多向量查询：jieba 短语抗语义稀释
# ==========================================================================
def test_query_phrases_joins_recover_split_terms():
    """jieba 把「客单价」切成「客」+「单价」（实测），相邻连缀必须拼回来。"""
    phrases = embedding._query_phrases("2026年8月各地区支付客单价")
    assert "客单价" in phrases, "不连缀则被切碎的指标词永远拼不回来"
    assert "支付客单价" in phrases
    assert "各地区" in phrases
    assert not any(p.isdigit() for p in phrases), "纯数字片段不得做查询向量"
    assert "2026年" not in phrases and "8月" not in phrases, "日期片段不得做查询向量"
    assert len(phrases) <= embedding._QUERY_PHRASE_CAP


def test_query_vectors_batches_question_and_phrases(emb_on):
    """查询向量组 = 整句在前 + 短语，且一次批量调用完成。"""
    question = "2026年8月各地区支付客单价"
    outcome = embedding.query_vectors(question)
    assert outcome.ok
    assert outcome.texts[0] == question, "首向量必须是整句原文"
    assert list(outcome.texts[1:]) == embedding._query_phrases(question)
    assert emb_on.texts == list(outcome.texts), "必须一次批量嵌入，不逐条发请求"


def test_query_vectors_reuses_same_question(emb_on):
    """F-048 ①：同 (模型, 问句) 只实算一次——四路共享同一次远程嵌入。"""
    question = "上月华东大区的成交规模走势"
    first = embedding.query_vectors(question)
    second = embedding.query_vectors(question)
    assert first.ok and second.ok
    assert first is second, "同问句必须命中缓存（返回同一对象）"
    assert emb_on.calls == len(first.texts), "批量嵌入只发一次"
    embedding.query_vectors("另一个问句各算各的")
    assert emb_on.calls > len(first.texts)


def test_query_vectors_failure_not_cached(emb_on, monkeypatch):
    """失败结果不进缓存：通道恢复后同问句必须能重试成功。"""
    state = {"failing": True}
    failing = _FakeEmbed(error="emb_failed:RuntimeError")

    def _switch(texts, *, timeout_s: int = 20):
        if state["failing"]:
            return failing(texts, timeout_s=timeout_s)
        return emb_on(texts, timeout_s=timeout_s)

    monkeypatch.setattr(embedding, "embed_texts", _switch)
    question = "刚失败过的问题"
    first = embedding.query_vectors(question)
    assert not first.ok
    state["failing"] = False
    second = embedding.query_vectors(question)
    assert second.ok, "失败不得缓存，重试必须重新实算"


def test_rank_max_over_query_vectors_beats_dilution():
    """抗稀释：整句被维度词摊到 0.59，短语向量顶回 1.0，且胜出索引可归因。"""
    doc = embedding.VectorEntry(key="k1", doc_hash="h", vector=_axis_vector("客单价 aov"))
    index = embedding.VectorIndex(scope_id="s", model="fake-emb", dims=len(_AXIS_ORDER),
                                  entries=(doc,))
    whole = _axis_vector("各地区的客单价")   # {地区,客单价} → cos 0.707 → 0.59
    phrase = _axis_vector("客单价")          # {客单价}     → cos 1.0   → 1.0
    single = embedding.rank(index, [whole])
    multi = embedding.rank(index, [whole, phrase])
    assert single[0][1] == pytest.approx(0.5917, abs=0.01), "只给整句时仍被稀释"
    assert multi[0][1] == 1.0
    assert multi[0][2] == 1, "胜出向量索引必须可归因到短语"


def test_recall_carries_query_vectors_and_attribution(e2e, emb_on):
    """查询向量组形态：整句首位 + 短语扩充（召回明细/UI 归因的数据源）。"""
    _publish(e2e)

    question = "卖了多少钱"
    outcome = embedding.query_vectors(question)
    assert outcome.ok, "向量组生成必须成功"
    assert outcome.texts[0] == question, "首向量必须是整句原文"
    assert len(outcome.texts) > 1, "应含短语向量"
    # 逐命中归因（emb_via 指向查询向量组）在 R3/S→M 用例经 schema_recall 断言


def test_phrase_vectors_use_higher_floor():
    """同一余弦 0.59：整句向量给分、短语向量归零（实测噪声事故的对治）。

    多向量模式下「怎么申请年假」的短语向量把无关文档顶到余弦 0.597；
    若短语沿用整句 floor 0.50，噪声会以 0.28 漏进召回。
    """
    _whole, _ceil, phrase_floor = embedding._sim_bounds()
    ch = _AXIS_ORDER.index("渠道")
    other = _AXIS_ORDER.index("金额")
    noisy = [0.0] * len(_AXIS_ORDER)
    noisy[ch], noisy[other] = 0.59, 0.807  # 与渠道轴文档的余弦 ≈0.59
    doc = _axis_vector("channel 渠道")

    score_whole, idx_whole, raw = embedding.score_against([noisy], doc)
    assert raw == pytest.approx(0.59, abs=0.01)
    assert score_whole > 0, "整句向量在整句 floor 上应给分"
    assert idx_whole == 0

    zero = [0.0] * len(_AXIS_ORDER)
    score_phrase, _idx, _raw = embedding.score_against([zero, noisy], doc)
    assert score_phrase == 0.0, "同一余弦作为短语向量（2 号位）必须被更高 floor 归零"
    assert phrase_floor > embedding.EMB_SIM_FLOOR


def test_search_terms_drops_date_fragments_before_cap():
    """带日期问句的前 N 个 2-gram 全是日期残片，真词不得被 cap 挤掉。

    实测事故：「2026年8月各地区支付客单价」旧截断取前 8 个词 =
    20/02/26/6年/年8/8月/月各/各地，「支付/客单/单价」全被挤掉 →
    图通道恒零（召回表「图」列全横杠）。
    """
    terms = semantic_link.search_terms("2026年8月各地区支付客单价")
    assert "支付" in terms and "客单" in terms and "单价" in terms
    assert not any(t.isdigit() for t in terms)
    assert not any(len(t) == 2 and any(c.isdigit() for c in t) for t in terms)
    assert len(terms) <= 12


def test_vector_floor_effective_value_parity(monkeypatch):
    """E6b：VECTOR_FLOOR（knowledge.roads，召回门槛）与 metrics 侧实际生效
    下限的**有效值口径**一致。

    不做常量对常量断言（EMB_SIM_FLOOR 有 env 覆盖通道而 VECTOR_FLOOR 没有，
    只断言常量相等会在 env 设置时给出「已锁死」的假绿——R-15）；改为 unset
    env 后断言 ``_sim_bounds()`` 的实际生效 floor 与 VECTOR_FLOOR 相等。
    env 覆盖造成的两侧分叉是已登记缺陷，收敛方向（给 analysis 同款通道或
    metrics 统一下发）另行立项。
    """
    from dataswarm.knowledge.engine.knowledge.roads import VECTOR_FLOOR

    monkeypatch.delenv(embedding.EMB_FLOOR_ENV, raising=False)
    assert embedding._sim_bounds()[0] == VECTOR_FLOOR
