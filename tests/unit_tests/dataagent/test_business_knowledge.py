# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
from __future__ import annotations

from pathlib import Path

from dataswarm.knowledge.engine.knowledge import documents, store
from dataswarm.knowledge.engine.knowledge.selection import resolve_for_plan


def _prepare(monkeypatch, tmp_path):
    db_path = tmp_path / "knowledge.db"
    monkeypatch.setenv("JIUWENSWARM_ORCH_DB", f"sqlite://{db_path}")
    monkeypatch.setenv("JIUWENSWARM_DEPLOY_SCHEMA_DIR", str(Path(__file__).resolve().parents[3] / "deploy" / "schema"))
    from dataswarm.knowledge.engine.common.schema.ensure import ensure_system_schema
    ensure_system_schema(f"sqlite://{db_path}")
    monkeypatch.setattr(store, "_workspace", lambda: "ws-test")
    from dataswarm.knowledge.engine.common import workspace_context
    from dataswarm.knowledge.engine.semantic import repository
    from dataswarm.knowledge.engine.semantic.model import ColumnMeta, DataSourceMeta, DatabaseMeta, MetadataSnapshot, TableMeta
    context = workspace_context.WorkspaceContext("ws-test", "ws-test", "", f"sqlite://{db_path}")
    monkeypatch.setattr(workspace_context, "current_workspace", lambda: context)
    conn = store._connect()
    try:
        conn.execute("INSERT INTO dw_datasources (source_id,workspace_id,physical_key,source_type,config,"
                     "db_ref,created_at,updated_at) VALUES ('source-test','ws-test','fixture','sqlite','{}',"
                     "'sqlite://business.db','now','now')")
        conn.commit()
    finally:
        conn.close()
    snapshot = MetadataSnapshot("fixture-snapshot", "fixture-run", DataSourceMeta("source-test", "sqlite", "sqlite://business.db"),
        [DatabaseMeta("source-test", "sqlite", "main")],
        [TableMeta("source-test", "sqlite", "main", "orders", columns=[
            ColumnMeta("source-test", "sqlite", "main", "orders", "customer_state", "text", "text", 1)])])
    repository.save_snapshot(snapshot, "published")
    conn = store._connect()
    try:
        conn.execute("UPDATE dw_datasources SET current_snapshot_id=? WHERE source_id='source-test'", (snapshot.snapshot_id,))
        conn.commit()
    finally:
        conn.close()

    from dataswarm.knowledge.engine.knowledge.documents import _persist_document
    document = {"document_id": "doc-test", "version_id": "dv-test", "text": "source evidence",
                "evidence": [{"evidence_id": "ev-test", "start": 0, "end": 15}],
                "source": {"source_id": "source-test", "name": "fixture.md", "sha256": "hash"},
                "metadata": {}, "quality": {}}
    _persist_document(document)
    return {"document_id": "doc-test", "document_version_id": "dv-test", "evidence_id": "ev-test",
            "evidence_span": {"start": 0, "end": 15}, "evidence_quote": "source evidence"}


def test_candidate_publishes_directly_and_approve_chain_stays_compatible(monkeypatch, tmp_path):
    source = _prepare(monkeypatch, tmp_path)

    rule = store.create_candidate({"asset_type": "rule", "title": "退款口径", "content": "剔除全额退款订单",
                                  "scope": {"metric_keys": ["net_sales"]},
                                  "source": source})
    assert rule["status"] == "candidate"
    # 一次人工审核即发布：candidate 直接 publish（resolution 即审核结论）
    published = store.transition(rule["asset_id"], "publish")
    assert published["status"] == "published"
    result = store.resolve_for_plan({"components": [{"selected_metrics": ["net_sales"]}]})
    assert [item["asset_id"] for item in result["rules"]] == [rule["asset_id"]]
    assert result["trace"]["rule_policy"] == "all_applicable"
    assert result["trace"]["g1_uses_examples"] is False

    # approve → publish 兼容链仍可用（存量 approved 资产、既有调用方）
    other = store.create_candidate({"asset_type": "rule", "title": "日期边界", "content": "使用支付日期",
                                    "scope": {"metric_keys": ["net_sales"]}, "source": source})
    approved = store.transition(other["asset_id"], "approve")
    assert approved["status"] == "approved"
    assert store.transition(other["asset_id"], "publish")["status"] == "published"


def test_candidate_filter_includes_approved_compat_state(monkeypatch, tmp_path):
    source = _prepare(monkeypatch, tmp_path)
    rule = store.create_candidate({"asset_type": "rule", "title": "日期边界", "content": "使用支付日期",
                                   "scope": {"metric_keys": ["net_sales"]}, "source": source})
    store.transition(rule["asset_id"], "approve")
    # 「待审核」筛选呈现归入 approved 存量（前端三态展示依赖此行为）
    page = store.list_assets_page(status="candidate")
    assert [a["asset_id"] for a in page["assets"]] == [rule["asset_id"]]
    assert page["status_counts"]["approved"] == 1


def test_example_is_filtered_after_plan_compatibility(monkeypatch, tmp_path):
    source = _prepare(monkeypatch, tmp_path)
    example = store.create_candidate({"asset_type": "example", "title": "净销售额样例", "content": "SELECT ...",
                                     "scope": {"metric_keys": ["net_sales"], "dimensions": ["state"]},
                                     "source": source})
    store.transition(example["asset_id"], "approve")
    store.transition(example["asset_id"], "publish")
    picked = store.resolve_for_plan({"components": [{"selected_metrics": ["net_sales"], "dimensions": ["state"]}]})
    skipped = store.resolve_for_plan({"components": [{"selected_metrics": ["gross_sales"], "dimensions": ["state"]}]})
    assert len(picked["examples"]) == 1
    assert not skipped["examples"]
    assert skipped["trace"]["examples_rejected"][0]["reason"] == "metric_mismatch"


def test_rule_resolution_is_complete_per_component_and_examples_are_bounded(monkeypatch, tmp_path):
    source = _prepare(monkeypatch, tmp_path)
    rule_a = store.create_candidate({"asset_type": "rule", "title": "净额口径", "content": "排除退款",
                                     "scope": {"metric_keys": ["net_sales"]}, "source": source})
    rule_b = store.create_candidate({"asset_type": "rule", "title": "日期边界", "content": "使用支付日期",
                                     "scope": {"metric_keys": ["net_sales"]}, "source": source})
    example = store.create_candidate({"asset_type": "example", "title": "净额SQL", "content": "SELECT SUM(net_sales)",
                                      "scope": {"metric_keys": ["net_sales"]}, "source": source})
    for item in (rule_a, rule_b, example):
        store.transition(item["asset_id"], "approve")
        store.transition(item["asset_id"], "publish")
    monkeypatch.setenv("KNOWLEDGE_EXAMPLE_MAX_CHARS", "1")
    result = resolve_for_plan({"components": [{"component_id": "c1", "selected_metrics": ["net_sales"]},
                                                {"component_id": "c2", "selected_metrics": ["other"]}]})
    assert {x["asset_id"] for x in result["components"]["c1"]["rules"]} == {rule_a["asset_id"], rule_b["asset_id"]}
    assert not result["components"]["c1"]["examples"]
    assert result["trace"]["examples_rejected"][0]["reason"] == "example_budget"
    assert result["trace"]["g1_uses_examples"] is False


def test_semantica_parser_preserves_exact_evidence_spans(monkeypatch, tmp_path):
    import hashlib
    monkeypatch.setenv("JIUWENSWARM_KNOWLEDGE_IMPORT_DIR", str(tmp_path))
    monkeypatch.setattr(store, "_workspace", lambda: "ws-test")
    monkeypatch.setattr(documents, "_find_version_by_hash", lambda _digest, _source_id: None)
    monkeypatch.setattr(documents, "_persist_document", lambda _payload: None)
    file_path = tmp_path / "policy.md"
    file_path.write_text("# Sales\nExclude fully refunded orders.", encoding="utf-8")
    parsed = documents.parse(file_path)
    assert parsed["source"]["parser"] == "semantica.DocumentParser@0.7"
    assert parsed["source"]["sha256"] == hashlib.sha256(file_path.read_bytes()).hexdigest()
    assert parsed["evidence"]
    for evidence in parsed["evidence"]:
        assert parsed["text"][evidence["start"]:evidence["end"]] == evidence["text"]
    repeated = documents.parse(file_path)
    assert repeated["source"]["sha256"] == parsed["source"]["sha256"]


def test_semantica_html_parse_normalizes_dataclass_result(monkeypatch, tmp_path):
    """semantica 0.7 HTML 解析器返回 HTMLData dataclass 而非 dict：parse 边界归一化，
    否则取正文时抛 'HTMLData' object has no attribute 'get'。"""
    monkeypatch.setenv("JIUWENSWARM_KNOWLEDGE_IMPORT_DIR", str(tmp_path))
    monkeypatch.setattr(store, "_workspace", lambda: "ws-test")
    monkeypatch.setattr(documents, "_find_version_by_hash", lambda _digest, _source_id: None)
    monkeypatch.setattr(documents, "_persist_document", lambda _payload: None)
    file_path = tmp_path / "page.html"
    file_path.write_text(
        "<html><head><title>制度</title></head><body><h1>标题</h1><p>正文内容。</p></body></html>",
        encoding="utf-8",
    )
    parsed = documents.parse(file_path)
    assert "正文内容" in parsed["text"]
    assert parsed["evidence"]
    assert parsed["metadata"]["title"] == "制度"


def test_parse_empty_text_raises_by_root_cause(monkeypatch, tmp_path):
    """空正文按根因给稳定错误码：纯图/扫描 PDF → pdf_has_no_text_layer，其余 → document_text_empty。"""
    import pytest
    import semantica.parse

    monkeypatch.setenv("JIUWENSWARM_KNOWLEDGE_IMPORT_DIR", str(tmp_path))
    monkeypatch.setattr(store, "_workspace", lambda: "ws-test")

    class _EmptyParser:
        def parse_document(self, file_path, file_type=None):
            return {"text": "", "metadata": {}}

    monkeypatch.setattr(semantica.parse, "DocumentParser", _EmptyParser)
    from dataswarm.knowledge.engine.knowledge import document_limits
    monkeypatch.setattr(document_limits, "parse_bounded_pdf", lambda _path: {"text": "", "metadata": {}})

    txt = tmp_path / "empty.txt"
    txt.write_text("", encoding="utf-8")
    with pytest.raises(ValueError, match="document_text_empty"):
        documents.parse(txt)

    pdf = tmp_path / "scan.pdf"
    pdf.write_bytes(b"%PDF-1.4\n%%EOF")
    with pytest.raises(ValueError, match="pdf_has_no_text_layer"):
        documents.parse(pdf)


def test_conflicting_candidates_need_resolution_before_approval(monkeypatch, tmp_path):
    source = _prepare(monkeypatch, tmp_path)
    left = store.create_candidate({"asset_type": "rule", "title": "订单口径", "content": "按下单日",
                                   "scope": {"metric_keys": ["orders"]}, "source": source})
    right = store.create_candidate({"asset_type": "rule", "title": "订单口径", "content": "按支付日",
                                    "scope": {"metric_keys": ["orders"]}, "source": source})
    store.transition(left["asset_id"], "approve", resolution="owner selected order-date policy")
    store.transition(left["asset_id"], "publish")
    try:
        store.transition(right["asset_id"], "approve")
        assert False, "conflicting candidate must require a resolution"
    except ValueError as error:
        assert "conflict" in str(error)
    approved = store.transition(right["asset_id"], "approve", resolution="owner selected payment-date policy")
    assert approved["status"] == "approved"


def test_semantica_typed_extraction_rejects_fabricated_source_spans(monkeypatch, tmp_path):
    source = _prepare(monkeypatch, tmp_path)
    original_persist = documents._persist_document
    _ = original_persist
    document = {"document_id": "doc-test", "version_id": "dv-extract", "text": "source evidence",
                "evidence": [{"evidence_id": "ev-extract", "start": 0, "end": 15, "text": "source evidence"}],
                "source": {**source, "source_id": "", "name": "fixture.md", "sha256": "hash"},
                "metadata": {}, "quality": {}}
    from dataswarm.knowledge.engine.common.meta_db import _connect, _exec, _now
    import json
    conn = _connect()
    try:
        _exec(conn, "INSERT INTO dw_knowledge_documents "
                    "(version_id,workspace_id,document_id,source_id,name,sha256,"
                    "status,payload_json,created_at,updated_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?)",
              ("dv-extract", "ws-test", "doc-test", "", "fixture.md", "hash", "candidate",
               json.dumps(document), _now(), _now()))
        conn.commit()
    finally:
        conn.close()

    class FakeProvider:
        def generate_typed(self, _prompt, schema, **_kwargs):
            assert "evidence_id=ev-extract" in _prompt
            assert '"MappingEntry"' in _prompt
            assert '"field_refs"' in _prompt
            class Response:
                def model_dump(self):
                    return {"assets": [
                        {"asset_type": "rule", "title": "grounded", "content": "valid",
                         "scope": {"workspace_wide": True},
                         "evidence_quote": "source", "evidence_start": 0, "evidence_end": 6, "confidence": 0.9},
                        {"asset_type": "rule", "title": "fabricated", "content": "bad", "scope": {},
                         "evidence_quote": "invented", "evidence_start": 0, "evidence_end": 8, "confidence": 0.9}]}
            return Response()
    result = documents.extract_candidates("dv-extract", provider=FakeProvider())
    assert [item["title"] for item in result["candidates"]] == ["grounded"]
    assert result["invalid_candidates"][0]["reason"] == "evidence_quote_not_found"
    assert result["invalid_candidates"][0]["quote"] == "invented"
    saved = documents.get_document("dv-extract")
    batch = next(iter(saved["extraction"]["batches"].values()))
    assert batch["invalid_candidates"] == result["invalid_candidates"]


def test_review_scope_update_persists_mapping_field_alignment(monkeypatch, tmp_path):
    from types import SimpleNamespace
    from dataswarm.knowledge.engine.metrics import semantic_link
    from dataswarm.knowledge.engine.semantic.model import ColumnMeta, TableMeta

    source = _prepare(monkeypatch, tmp_path)
    column = ColumnMeta(source_id="src", source_type="mysql", database="db", table="orders", name="state")
    table = TableMeta(source_id="src", source_type="mysql", database="db", name="orders", columns=[column])
    monkeypatch.setattr(semantic_link, "current_snapshots", lambda _: ([], {"src": SimpleNamespace(tables=[table])}))
    candidate = store.create_candidate({"asset_type": "mapping", "title": "Region", "content": "SP = Southeast",
        "source": source, "payload": {"field_refs": ["state"], "entries": [
            {"code": "SP", "label": "Southeast", "evidence_ref": "ev-test"}]}})
    updated = store.update_candidate(candidate["asset_id"], {
        "scope": {"source_ids": ["src"], "column_ids": ["orders.state"]}})
    assert updated["payload"]["field_refs"] == ["orders.state"]
    assert store.get_asset(candidate["asset_id"])["payload"] == updated["payload"]


def test_mapping_names_normalized_on_create_and_review_without_changing_evidence(monkeypatch, tmp_path):
    from dataswarm.knowledge.engine.knowledge import retrieval

    source = {**_prepare(monkeypatch, tmp_path), "synonyms": ["区域归属"]}
    content = "东南地区（Sudeste）：SP、RJ、MG、ES；南部地区（Sul）：PR、SC、RS"
    asset = store.create_candidate({"asset_type": "mapping", "title": "客户所在州", "content": content,
                                   "source": source})
    assert {"东南地区", "Sudeste", "南部地区", "Sul", "区域归属"} <= set(asset["source"]["synonyms"])
    assert asset["content"] == content and asset["payload"] == {}
    assert asset["source"]["evidence_quote"] == source["evidence_quote"]
    assert "东南地区" in retrieval._lexical_names(asset)
    updated = store.update_candidate(asset["asset_id"], {"content": "西部地区：W1、W2"})
    assert set(updated["source"]["synonyms"]) == {"区域归属", "西部地区"}
    definition = store.create_candidate({"asset_type": "mapping", "title": "定义", "content": "口径：全状态",
                                        "source": source})
    assert "口径" not in definition["source"]["synonyms"]


def test_published_mapping_uses_existing_embedding_channel(monkeypatch, tmp_path):
    from dataswarm.knowledge.engine.knowledge import retrieval
    source = _prepare(monkeypatch, tmp_path)
    mapping = store.create_candidate({"asset_type": "mapping", "title": "省份归属", "content": "收货地址映射到省份维度",
                                      "scope": {"source_ids": ["source-test"], "column_ids": ["orders.customer_state"]},
                                      "source": source})
    rule = store.create_candidate({"asset_type": "rule", "title": "省份口径", "content": "按收货省份统计",
                                   "scope": {"metric_keys": ["net_sales"]}, "source": source})
    for asset in (mapping, rule):
        store.transition(asset["asset_id"], "approve")
        store.transition(asset["asset_id"], "publish")

    class Outcome:
        ok = True
        vectors = ((1.0,),)
        error = ""

    class Index:
        entries = [object()]

    monkeypatch.setattr(retrieval.embedding, "emb_available", lambda: True)
    monkeypatch.setattr(retrieval.embedding, "query_vectors", lambda _q: Outcome())
    monkeypatch.setattr(retrieval.embedding, "load_or_build", lambda **_kwargs: Index())
    monkeypatch.setattr(retrieval.embedding, "rank", lambda *_args, **_kwargs: [(mapping["asset_id"], 0.75, 0)])
    result = retrieval.retrieve("哪些是省份归属", "ws-test", source_ids=["source-test"])
    # 主名「省份归属」词法确定性命中；EMB 补充口语/跨语言近邻
    assert result["strategy"] == "lexical+embedding"
    assert result["hits"][0]["asset_id"] == mapping["asset_id"]
    assert result["hits"][0]["matched_on"] == ["lexical"]
    assert result["hits"][0]["source"]["evidence_id"] == source["evidence_id"]


def test_mapping_content_contrast_lines_are_lexical_keys(monkeypatch, tmp_path):
    """mapping 的对照行（「东南地区（Sudeste）= SP、RJ…」）左侧词是词法键——
    LLM 蒸馏的标题不含用户查询词（kbi-07 闭环实证：标题匹配 no_hit，
    SQL 靠模型自身地理知识落地），检索价值在对照表而不在标题。"""
    from dataswarm.knowledge.engine.knowledge import retrieval
    source = _prepare(monkeypatch, tmp_path)
    mapping = store.create_candidate({"asset_type": "mapping",
                                      "title": "巴西五大区州映射（customer_state → 区域）",
                                      "content": "东南地区（Sudeste）= SP、RJ、MG、ES\n南部地区（Sul）= PR、SC、RS",
                                      "scope": {"column_ids": ["orders.customer_state"]},
                                      "source": source})
    store.transition(mapping["asset_id"], "approve")
    store.transition(mapping["asset_id"], "publish")
    # 标题主名「巴西五大区州映射」不在问题里，对照行键「东南地区」命中
    result = retrieval.retrieve("统计东南地区的支付总额", "ws-test", source_ids=["source-test"])
    hits = [hit for hit in result["hits"] if hit["asset_id"] == mapping["asset_id"]]
    assert hits and hits[0]["matched_on"] == ["lexical"]
    # 对照行键剥括号注：问题用全称带括号也能命中（NFKC 归一后子串）
    assert retrieval.retrieve("南部地区（Sul）的订单量", "ws-test",
                              source_ids=["source-test"])["hits"]
    # 冒号不作为对照分隔：定义句左侧不当键（「口径」不误命中）
    definitional = store.create_candidate({"asset_type": "mapping", "title": "区域口径说明",
                                           "content": "口径：全状态统计",
                                           "scope": {"column_ids": ["orders.customer_state"]},
                                           "source": source})
    store.transition(definitional["asset_id"], "approve")
    store.transition(definitional["asset_id"], "publish")
    result = retrieval.retrieve("订单口径是什么", "ws-test", source_ids=["source-test"])
    assert all(hit["asset_id"] != definitional["asset_id"] for hit in result["hits"])


def test_selected_mapping_contributes_reviewed_scope_to_rule_resolution(monkeypatch, tmp_path):
    source = _prepare(monkeypatch, tmp_path)
    mapping = store.create_candidate({"asset_type": "mapping", "title": "高价值客户", "content": "客户分群",
                                      "scope": {"metric_keys": ["net_sales"], "column_ids": ["orders.customer_state"]},
                                      "source": source})
    rule = store.create_candidate({"asset_type": "rule", "title": "高价值计算规则", "content": "按净销售额计算",
                                   "scope": {"metric_keys": ["net_sales"]}, "source": source})
    for asset in (mapping, rule):
        store.transition(asset["asset_id"], "approve")
        store.transition(asset["asset_id"], "publish")
    picked = resolve_for_plan({"components": [{"material_refs": [f"mapping:{mapping['asset_id']}"]}]})
    assert [item["asset_id"] for item in picked["rules"]] == [rule["asset_id"]]


def test_undeclared_plan_source_does_not_reject_scoped_rules(monkeypatch, tmp_path):
    """单源工作空间计划常不带 source_id：未声明的源不得拒掉按源限定适用范围的规则。"""
    source = _prepare(monkeypatch, tmp_path)
    rule = store.create_candidate({"asset_type": "rule", "title": "净额口径", "content": "排除退款",
                                   "scope": {"metric_keys": ["net_sales"], "source_ids": ["source-test"]},
                                   "source": source})
    store.transition(rule["asset_id"], "approve")
    store.transition(rule["asset_id"], "publish")
    undeclared = resolve_for_plan({"components": [{"selected_metrics": ["net_sales"]}]})
    assert [item["asset_id"] for item in undeclared["rules"]] == [rule["asset_id"]]
    declared_matching = resolve_for_plan({"source_id": "source-test",
                                          "components": [{"selected_metrics": ["net_sales"]}]})
    assert [item["asset_id"] for item in declared_matching["rules"]] == [rule["asset_id"]]
    declared_other = resolve_for_plan({"source_id": "source-other",
                                       "components": [{"selected_metrics": ["net_sales"]}]})
    assert not declared_other["rules"]
    assert declared_other["trace"]["examples_rejected"][0]["reason"] == "source_scope_mismatch"


def test_update_merges_review_fields_into_source(monkeypatch, tmp_path):
    """评审只补 alignment 字段不得抹掉蒸馏写入的证据链（否则 publish 门禁才报错且不指根因）。"""
    source = _prepare(monkeypatch, tmp_path)
    term = store.create_candidate({"asset_type": "term", "title": "GMV", "content": "成交总额",
                                   "scope": {}, "source": source})
    updated = store.update_candidate(term["asset_id"], {"source": {"alignment_decision": "create_new_term"}})
    for key in ("document_version_id", "evidence_id", "evidence_quote", "evidence_span"):
        assert updated["source"][key] == source[key]
    assert updated["source"]["alignment_decision"] == "create_new_term"


def test_extraction_locates_quotes_with_markdown_marks_stripped(monkeypatch, tmp_path):
    """LLM 引用常剥掉 ** 粗体/行首记号再引：服务端归一化定位并把 span 映射回原文。"""
    _prepare(monkeypatch, tmp_path)
    evidence_text = "2. **四类白名单**：只有 enum / range / regex / cross 四种形态。"
    document = {"document_id": "doc-md", "version_id": "dv-md", "text": evidence_text,
                "evidence": [{"evidence_id": "ev-md", "start": 0, "end": len(evidence_text),
                              "text": evidence_text, "section": ""}],
                "source": {"source_id": "", "name": "fixture.md", "sha256": "hash"},
                "metadata": {}, "quality": {}}
    import json as _json
    from dataswarm.knowledge.engine.common.meta_db import _connect, _exec, _now
    conn = _connect()
    try:
        _exec(conn, "INSERT INTO dw_knowledge_documents "
                    "(version_id,workspace_id,document_id,source_id,name,sha256,"
                    "status,payload_json,created_at,updated_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?)",
              ("dv-md", "ws-test", "doc-md", "", "fixture.md", "hash", "candidate",
               _json.dumps(document, ensure_ascii=False), _now(), _now()))
        conn.commit()
    finally:
        conn.close()

    class StrippingProvider:
        def generate_typed(self, _prompt, schema, **_kwargs):
            class Response:
                def model_dump(self):
                    return {"assets": [
                        {"asset_type": "rule", "title": "规则类型白名单", "content": "四种形态",
                         "scope": {"workspace_wide": True},
                         "evidence_quote": "四类白名单：只有 enum / range / regex / cross 四种形态。",
                         "evidence_start": -1, "evidence_end": -1, "confidence": 0.9}]}
            return Response()
    result = documents.extract_candidates("dv-md", provider=StrippingProvider())
    assert len(result["candidates"]) == 1
    saved = result["candidates"][0]["source"]
    span_text = document["text"][saved["evidence_span"]["start"]:saved["evidence_span"]["end"]]
    # quote 锚定原文切片（含 ** 记号），与 span 恒一致——发布门禁按此复核
    assert span_text == saved["evidence_quote"]
    assert span_text.startswith("四类白名单") and span_text.endswith("四种形态。")


def test_parse_derives_sections_from_markdown_headings(monkeypatch, tmp_path):
    """chunker 不产 section 元数据：parse 就地按标题推导每个 evidence 的所属章节。"""
    monkeypatch.setenv("JIUWENSWARM_KNOWLEDGE_IMPORT_DIR", str(tmp_path))
    monkeypatch.setattr(store, "_workspace", lambda: "ws-test")
    monkeypatch.setattr(documents, "_find_version_by_hash", lambda _digest, _source_id: None)
    monkeypatch.setattr(documents, "_persist_document", lambda _payload: None)
    file_path = tmp_path / "sections.md"
    file_path.write_text("# 标题A\n正文一\n\n## 标题B\n正文二\n", encoding="utf-8")
    parsed = documents.parse(file_path)
    assert parsed["evidence"]
    assert all(evidence["section"] in {"标题A", "标题B"} for evidence in parsed["evidence"])
    body_b = [e for e in parsed["evidence"] if "正文二" in e["text"]]
    assert body_b and body_b[0]["section"] == "标题B"


def test_publish_normalization_does_not_inject_empty_scope_keys():
    """scope 归一化只碰已声明的键：不得给发布后的 scope 塞 table_ids:[]/column_ids:[] 空键。"""
    from unittest import mock
    from dataswarm.knowledge.engine.knowledge import publication

    class Column:
        name = "customer_state"
        node_id = "col:orders.customer_state"
        status = "active"

    class Table:
        name = "orders"
        node_id = "tbl:orders"
        status = "active"
        columns = [Column()]

    class Snapshot:
        tables = [Table()]

    # from ..metrics import semantic_link 先取真实包属性，须直接 patch 该模块函数
    with mock.patch("dataswarm.knowledge.engine.metrics.semantic_link.current_snapshots",
                    return_value=({}, {"s": Snapshot()})):
        asset = {"asset_type": "rule", "scope": {"column_ids": ["orders.customer_state"]},
                 "source": {}, "asset_id": "bk-x"}
        normalized = publication.normalize_scope_refs(asset)
    assert normalized["scope"] == {"column_ids": ["col:orders.customer_state"]}
    assert "table_ids" not in normalized["scope"]


def test_delete_document_cascades_candidate_retirement(monkeypatch, tmp_path):
    _prepare(monkeypatch, tmp_path)
    from dataswarm.knowledge.engine.knowledge import documents as docs
    document = docs.get_document("dv-test")
    assert document is not None
    rule = store.create_candidate({"asset_type": "rule", "title": "退款口径", "content": "剔除全额退款订单",
                                   "scope": {"metric_keys": ["net_sales"]},
                                   "source": {"document_version_id": "dv-test", "evidence_id": "ev-test",
                                              "evidence_quote": "source evidence"}})
    store.transition(rule["asset_id"], "approve")
    result = docs.delete_document("dv-test")
    assert result["retired_candidates"] == [rule["asset_id"]] and not result["retire_failed"]
    assert store.get_asset(rule["asset_id"])["status"] == "retired"
    assert docs.get_document("dv-test") is None
    try:
        docs.delete_document("dv-test")
        assert False, "second delete must raise"
    except ValueError:
        pass


def test_list_documents_returns_extraction_summary(monkeypatch, tmp_path):
    _prepare(monkeypatch, tmp_path)
    from dataswarm.knowledge.engine.knowledge import documents as docs
    docs._save_extraction({**docs.get_document("dv-test"),
                           "quality": {"chunk_count": 1, "character_count": 15,
                                       "status": "warn", "issue_codes": ["empty_pages"],
                                       "empty_units": [{"kind": "page", "number": 2}]},
                           "cleaning": {"version": "document-cleaning-v1",
                                        "transforms": {"blank_lines_removed": 4}},
                           "extraction": {"status": "partial",
                                          "batches": {"b1": {"status": "complete"},
                                                      "b2": {"status": "failed"}}}})
    rows = docs.list_documents()
    row = next(r for r in rows if r["version_id"] == "dv-test")
    assert row["name"] == "fixture.md"
    assert row["chunk_count"] == 1 and row["extraction_status"] == "partial"
    assert row["extraction_failed_batches"] == 1
    assert not ({"quality_status", "quality_issue_codes", "empty_units", "blank_compacted",
                 "cleaning_version"} & row.keys())


def test_manual_candidate_publishes_without_document_evidence(monkeypatch, tmp_path):
    _prepare(monkeypatch, tmp_path)
    manual = store.create_candidate({"asset_type": "rule", "title": "人工规则", "content": "营收口径剔除测试订单",
                                     "scope": {"metric_keys": ["net_sales"]},
                                     "source": {"origin": "manual"}})
    store.transition(manual["asset_id"], "approve")
    # 编辑会把 approved 退回 candidate（编辑需重新评审），revision 递增（approve 与 update 各 +1）
    updated = store.update_candidate(manual["asset_id"], {"title": "人工规则v2"})
    assert updated["status"] == "candidate" and updated["revision"] > manual["revision"]
    store.transition(manual["asset_id"], "approve")
    published = store.transition(manual["asset_id"], "publish")
    assert published["status"] == "published"


def test_list_assets_page_filters_and_counts(monkeypatch, tmp_path):
    _prepare(monkeypatch, tmp_path)
    for index in range(3):
        store.create_candidate({"asset_type": "rule", "title": f"规则{index}", "content": "c",
                                "scope": {"metric_keys": ["net_sales"]},
                                "source": {"document_id": "doc-test", "document_version_id": "dv-test",
                                           "evidence_id": "ev-test", "evidence_span": {"start": 0, "end": 15},
                                           "evidence_quote": "source evidence"}})
    published = store.create_candidate({"asset_type": "mapping", "title": "映射", "content": "c",
                                        "scope": {"column_ids": ["orders.customer_state"]},
                                        "source": {"document_id": "doc-test",
                                                   "document_version_id": "dv-test",
                                                   "evidence_id": "ev-test",
                                                   "evidence_span": {"start": 0, "end": 15},
                                                   "evidence_quote": "source evidence"}})
    store.transition(published["asset_id"], "approve")
    store.transition(published["asset_id"], "publish")
    # 分页：每页 2 条取第 1 页
    page1 = store.list_assets_page(page=1, page_size=2)
    assert len(page1["assets"]) == 2 and page1["total"] == 4
    # 筛选下推：published 只 1 条
    only_published = store.list_assets_page(status="published", page=1, page_size=2)
    assert [a["asset_id"] for a in only_published["assets"]] == [published["asset_id"]]
    assert only_published["total"] == 1
    # 全库分组计数（不受筛选影响）
    assert page1["status_counts"] == {"candidate": 3, "published": 1}
    assert page1["type_counts"] == {"rule": 3, "mapping": 1}
    # page_size<=0 兼容旧调用方：全量
    full = store.list_assets_page(status="candidate")
    assert len(full["assets"]) == 3
    # 退役条目：status_counts 保留（「已退役」chip），type_counts 与 active 视图不含
    retired = store.create_candidate({"asset_type": "rule", "title": "退役规则", "content": "c",
                                      "scope": {"workspace_wide": True}, "source": {"origin": "manual"}})
    from dataswarm.knowledge.engine.common.meta_db import _connect, _exec
    conn = _connect()
    try:
        _exec(conn, "UPDATE dw_business_knowledge SET status='retired',updated_at=? WHERE asset_id=?",
              ("2000-01-01T00:00:00+0800", retired["asset_id"]))
        conn.commit()
    finally:
        conn.close()
    active = store.list_assets_page(status="active", page=1, page_size=10)
    assert retired["asset_id"] not in [asset["asset_id"] for asset in active["assets"]]
    assert active["total"] == 4
    assert active["type_counts"] == {"rule": 3, "mapping": 1}
    assert active["status_counts"] == {"candidate": 3, "published": 1, "retired": 1}


def test_distilled_rule_gets_scope_suggestions(monkeypatch, tmp_path):
    _prepare(monkeypatch, tmp_path)
    from dataswarm.knowledge.engine.knowledge import documents as docs

    class _Result:
        def model_dump(self):
            return {"assets": [{"asset_type": "rule", "title": "客服工作量统计去重规则",
                                "content": "统计时按会话 ID 去重，净销售额报表同样适用。",
                                "scope": {}, "evidence_index": 0, "evidence_quote": "source evidence",
                                "evidence_start": 0, "evidence_end": 15, "confidence": 0.8}]}

    batch = [{"evidence_id": "ev-test", "start": 0, "end": 15, "text": "source evidence", "section": ""}]
    candidates, invalid = docs._save_candidates(
        _Result(), batch, docs.get_document("dv-test"), {}, "dv-test",
        catalog={"metric_names": [("net_sales", "净销售额")], "term_names": []})
    assert not invalid and len(candidates) == 1
    hints = candidates[0]["source"].get("suggested_scope")
    assert hints and hints[0]["kind"] == "metric" and hints[0]["key"] == "net_sales"


def test_distilled_quote_with_typographic_quotes_matches_ascii_source(monkeypatch, tmp_path):
    """模型把原文 ASCII 引号改写成中文弯引号时仍应命中，并锚回原文切片。"""
    _prepare(monkeypatch, tmp_path)
    from dataswarm.knowledge.engine.knowledge import documents as docs

    text = '这家厂的"合格数"数的是终检合格，返修后复检通过的也算了进去。'

    class _Result:
        def model_dump(self):
            return {"assets": [{"asset_type": "rule", "title": "良品率只认首次检验",
                                "content": "开会时说的良品率只认首次检验。", "scope": {},
                                "evidence_index": 0,
                                "evidence_quote": "这家厂的“合格数”数的是终检合格，返修后复检通过的也算了进去。",
                                "evidence_start": 0, "evidence_end": 5, "confidence": 0.8}]}

    batch = [{"evidence_id": "ev-test", "start": 10, "end": 10 + len(text), "text": text, "section": ""}]
    candidates, invalid = docs._save_candidates(
        _Result(), batch, docs.get_document("dv-test"), {}, "dv-test",
        catalog={"metric_names": [], "term_names": []})
    assert not invalid and len(candidates) == 1
    source = candidates[0]["source"]
    assert source["evidence_quote"] == text
    assert source["evidence_span"] == {"start": 10, "end": 10 + len(text)}


def test_rule_with_bound_scope_gets_no_suggestions(monkeypatch, tmp_path):
    _prepare(monkeypatch, tmp_path)
    from dataswarm.knowledge.engine.knowledge import documents as docs

    class _Result:
        def model_dump(self):
            return {"assets": [{"asset_type": "rule", "title": "客服工作量统计去重规则",
                                "content": "统计时按会话 ID 去重。", "scope": {"metric_keys": ["net_sales"]},
                                "evidence_index": 0, "evidence_quote": "source evidence",
                                "evidence_start": 0, "evidence_end": 15, "confidence": 0.8}]}

    batch = [{"evidence_id": "ev-test", "start": 0, "end": 15, "text": "source evidence", "section": ""}]
    candidates, _invalid = docs._save_candidates(
        _Result(), batch, docs.get_document("dv-test"), {}, "dv-test",
        catalog={"metric_names": [("net_sales", "净销售额")], "term_names": []})
    assert "suggested_scope" not in candidates[0]["source"]


def test_rule_with_unresolvable_scope_still_gets_suggestions(monkeypatch, tmp_path):
    """幻觉 metric key / 裸列名读侧解析不到 = 没绑 → 仍要给建议（冷启动 E2E 实测回归）。

    蒸馏会自填看似已绑的键：metric key 目录里不存在、column 无 table. 前缀
    （发布钉扎匹配不上）。旧门控只查键存在与否，被这类键短路。
    """
    _prepare(monkeypatch, tmp_path)
    from dataswarm.knowledge.engine.knowledge import documents as docs

    class _Result:
        def model_dump(self):
            return {"assets": [
                {"asset_type": "rule", "title": "品类占比口径", "content": "净销售额按品类拆分。",
                 "scope": {"metric_keys": ["品类销售占比"]}, "evidence_index": 0,
                 "evidence_quote": "source evidence", "evidence_start": 0, "evidence_end": 15, "confidence": 0.8},
                {"asset_type": "rule", "title": "品类维度口径", "content": "按 product_category_name 拆分。",
                 "scope": {"column_ids": ["product_category_name"]}, "evidence_index": 0,
                 "evidence_quote": "source evidence", "evidence_start": 0, "evidence_end": 15, "confidence": 0.8},
                {"asset_type": "rule", "title": "订单状态口径", "content": "按订单状态拆分。",
                 "scope": {"column_ids": ["orders.order_status"]}, "evidence_index": 0,
                 "evidence_quote": "source evidence", "evidence_start": 0, "evidence_end": 15, "confidence": 0.8},
            ]}

    batch = [{"evidence_id": "ev-test", "start": 0, "end": 15, "text": "source evidence", "section": ""}]
    candidates, _invalid = docs._save_candidates(
        _Result(), batch, docs.get_document("dv-test"), {}, "dv-test",
        catalog={"metric_names": [("net_sales", "净销售额")],
                 "term_names": [("term_knowledge_x", ["product_category_name"])]})
    by_title = {c["title"]: c for c in candidates}
    # 幻觉 metric key：内容可匹配真实指标 → 建议该指标
    hints = by_title["品类占比口径"]["source"].get("suggested_scope")
    assert hints and hints[0]["kind"] == "metric" and hints[0]["key"] == "net_sales"
    # 裸列名（无表前缀）：内容可匹配已发布术语 → 建议该术语
    hints = by_title["品类维度口径"]["source"].get("suggested_scope")
    assert hints and hints[0]["kind"] == "term" and hints[0]["key"] == "term_knowledge_x"
    # table.column 形态可解析 → 无建议
    assert "suggested_scope" not in by_title["订单状态口径"]["source"]
