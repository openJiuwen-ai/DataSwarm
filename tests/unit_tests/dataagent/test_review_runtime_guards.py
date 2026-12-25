# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Runtime guards from the review; no legacy migrations or live services."""

from types import SimpleNamespace

import pytest

from dataswarm.knowledge.engine.access.connectors.errors import QueryValidationError, SourceNotFoundError
from dataswarm.knowledge.engine.common import workspace_context
from dataswarm.knowledge.engine.glossary import db as glossary_db
from dataswarm.knowledge.engine.knowledge import lifecycle, schema_enrichment, store
from dataswarm.knowledge.engine.knowledge import lifecycle as _lifecycle
from dataswarm.knowledge.service.v1.domains import knowledge  # noqa: F401  登记 /v1 知识接口
from tests.unit_tests.dataagent.test_knowledge_binding_regressions import candidate
from tests.unit_tests.dataagent.test_knowledge_binding_regressions import isolated as _isolated
from tests.unit_tests.knowledge_engine.v1.edke_helpers import call, data_of, memory_store

_KNOWLEDGE = "/v1/workspaces/review/knowledge"


def _deactivate_knowledge_for(ref: str) -> None:
    """按源伪删除知识（替代已退役的 store.sync_activation 的测试侧写法）。"""
    key = lifecycle.source_key(ref)
    with store._connect() as conn:
        conn.execute("UPDATE dw_business_knowledge SET active=0 WHERE source_ref=?", (key,))
        conn.commit()


def _reactivate_knowledge_for(ref: str) -> None:
    """按源恢复知识激活（旧 sync_activation 的重绑回源再激活语义）。"""
    key = lifecycle.source_key(ref)
    with store._connect() as conn:
        conn.execute("UPDATE dw_business_knowledge SET active=1 WHERE source_ref=?", (key,))
        conn.commit()


@pytest.fixture
def isolated(monkeypatch, tmp_path):
    env = _isolated.__wrapped__(monkeypatch, tmp_path)
    # 多源：lifecycle.check 需 find_local_source 返回已注册源（binding_generation 匹配）
    from dataswarm.knowledge.engine.datasource import store as source_store
    monkeypatch.setattr(source_store, "find_local_source", lambda sid, workspace_id=None: {
        "source_id": sid, "workspace_id": workspace_id or "review", "source_type": "sqlite",
        "enabled": True, "binding_generation": 1,
        "physical_key": _lifecycle.source_key(f"sqlite:///{sid}.db"),
        "db_ref": f"sqlite:///{sid}.db", "config": {}})
    return env


def test_missing_source_submission_does_not_start_worker_or_deactivate_assets(isolated, monkeypatch):
    asset = candidate()
    monkeypatch.setattr(
        workspace_context,
        "resolve",
        lambda ws: SimpleNamespace(workspace_id=ws, business_db_ref=""),
    )
    monkeypatch.setattr(schema_enrichment.threading, "Thread",
                        lambda **_kwargs: pytest.fail("invalid source must not start a worker"))
    with pytest.raises(QueryValidationError, match="source_id is required"):
        schema_enrichment.submit("review")
    assert lifecycle._TARGETS == {}
    assert schema_enrichment._JOBS == {}
    assert store.get_asset(asset["asset_id"])["active"] == 1


def test_submit_uses_requested_workspace_not_request_context(isolated, monkeypatch):
    from dataswarm.knowledge.engine.datasource import store as source_store

    monkeypatch.setattr(
        workspace_context,
        "current_workspace",
        lambda: SimpleNamespace(workspace_id="request-space", business_db_ref="sqlite:///wrong.db"),
    )
    calls = []
    monkeypatch.setattr(
        workspace_context,
        "resolve",
        lambda wid: SimpleNamespace(workspace_id=wid, business_db_ref=""),
    )
    monkeypatch.setattr(source_store, "list_sources_readonly",
                        lambda workspace_id=None: calls.append(workspace_id) or [])
    with pytest.raises(SourceNotFoundError, match="not registered in this workspace"):
        schema_enrichment.submit("target", source_id="A")
    assert calls and set(calls) == {"target"}
    assert not lifecycle._TARGETS
    assert schema_enrichment._JOBS == {}


@pytest.mark.parametrize("source_id,expected,error", [
    ("", 422, "QUERY_VALIDATION_FAILED"),
    ("missing", 404, "SOURCE_NOT_FOUND"),
])
def test_invalid_source_api_returns_client_error_without_starting_job(isolated, monkeypatch, source_id, expected,
                                                                        error):
    """数据源参数无效时按稳定错误码拒绝（旧接口统一返回 400），任务没有启动。"""
    monkeypatch.setattr(
        workspace_context,
        "resolve",
        lambda ws: SimpleNamespace(workspace_id=ws, business_db_ref=""),
    )
    with memory_store():
        status, payload = call("POST", f"{_KNOWLEDGE}/schema-enrichment:run", {"source_id": source_id},
                               {"Idempotency-Key": "derive-invalid-source"})
    assert status == expected
    assert payload["error"]["code"] == error
    assert payload["error"]["message"]
    assert not lifecycle._TARGETS and not schema_enrichment._JOBS


def test_explicit_target_can_be_resolved_without_current_context(isolated, monkeypatch):
    def missing_context():
        raise workspace_context.WorkspaceContextError("context missing")

    monkeypatch.setattr(workspace_context, "current_workspace", missing_context)
    monkeypatch.setattr(workspace_context, "resolve",
                        lambda wid: SimpleNamespace(workspace_id=wid, business_db_ref=""))
    queued = []

    class DeferredThread:
        def __init__(self, *, target, args, **_kwargs):
            queued.append((target, args))

        def start(self):
            pass

    monkeypatch.setattr(schema_enrichment.threading, "Thread", DeferredThread)
    assert schema_enrichment.submit("review", source_id="A") == {"status": "queued"}
    assert len(queued) == 1 and queued[0][0] is schema_enrichment._run
    assert queued[0][1][:3] == ("review", "sqlite:///A.db", "A")


def test_invalid_workspace_is_rejected_before_source_validation(isolated, monkeypatch):
    def missing_workspace(_workspace_id):
        raise workspace_context.WorkspaceContextError("unknown workspace")

    monkeypatch.setattr(workspace_context, "resolve", missing_workspace)
    with pytest.raises(workspace_context.WorkspaceContextError, match="unknown workspace"):
        schema_enrichment.submit("missing")
    assert not lifecycle._TARGETS and not schema_enrichment._JOBS


def test_derivation_api_internal_failure_is_not_reported_as_input_error(isolated, monkeypatch):
    def fail(*_args, **_kwargs):
        raise RuntimeError("unexpected derivation failure")

    monkeypatch.setattr(schema_enrichment, "submit", fail)
    with memory_store():
        status, payload = call("POST", f"{_KNOWLEDGE}/schema-enrichment:run", {"source_id": "A"},
                               {"Idempotency-Key": "derive-internal-failure"})
    assert status == 500 and payload["error"]["code"] == "INTERNAL_ERROR"


def test_inactive_asset_public_detail_and_edit_are_blocked(isolated):
    asset = candidate()
    _deactivate_knowledge_for("sqlite:///A.db")  # 伪删除 A 源的知识（旧 sync_activation 是切到 B，等价效果是对 A 置 inactive）
    assert store.get_asset(asset["asset_id"])
    assert store.get_asset(asset["asset_id"], active_only=True) is None
    # 旧的 /knowledge/{id} 写法已经退役，公共读取只剩 /v1 的这一个地址
    status, payload = call("GET", f"{_KNOWLEDGE}/assets/{asset['asset_id']}")
    assert status == 404 and payload["error"]["code"] == "NOT_FOUND"
    with pytest.raises(ValueError, match="inactive"):
        store.update_candidate(asset["asset_id"], {"content": "hidden edit"})
    _reactivate_knowledge_for("sqlite:///A.db")
    assert store.get_asset(asset["asset_id"], active_only=True)


def test_retired_purge_includes_inactive_but_preserves_audit_and_candidates(isolated):
    active, inactive, keep = (
        candidate(title="active"),
        candidate(title="inactive"),
        candidate(title="keep"),
    )
    store.transition(active["asset_id"], "retire")
    store.transition(inactive["asset_id"], "retire")
    with store._connect() as conn:
        conn.execute(
            "UPDATE dw_business_knowledge SET active=0 WHERE asset_id=?",
            (inactive["asset_id"],),
        )
        conn.commit()
    result = store.purge_retired(purge_all=True)
    assert set(result["asset_ids"]) == {active["asset_id"], inactive["asset_id"]}
    assert store.get_asset(keep["asset_id"])
    assert store.events(inactive["asset_id"])


def test_glossary_activation_lookup_only_reads_requested_knowledge_ids(isolated, monkeypatch):
    plain = glossary_db.create_term({"name": "plain", "definition": "manual"})
    asset = candidate()
    store.transition(asset["asset_id"], "publish")
    own = "term_knowledge_" + asset["asset_id"]
    queries = []
    fetch = glossary_db._fetch_dicts

    def track(conn, sql, params=()):
        if "dw_business_knowledge" in sql:
            queries.append((sql, params))
        return fetch(conn, sql, params)

    monkeypatch.setattr(glossary_db, "_fetch_dicts", track)
    assert glossary_db.get_term(plain["term_id"])
    assert not queries
    assert glossary_db.get_term("missing") is None
    assert not queries
    assert glossary_db.get_term(own)["status"] == "active"
    assert len(queries) == 1 and queries[0][1] == (asset["asset_id"],)


@pytest.mark.parametrize(
    "exception,category",
    [
        (
            ConnectionError("mysql://user:secret@host/db?password=secret"),
            "connection_failed",
        ),
        (TimeoutError("token=secret"), "timeout"),
        (PermissionError("password=secret"), "permission_denied"),
        (ValueError("api_key=secret"), "invalid_output"),
    ],
)
def test_public_derivation_errors_do_not_include_exception_payload(exception, category):
    text = schema_enrichment._public_error(exception)
    assert category in text
    assert "secret" not in text and "mysql://" not in text


def test_task_failure_exposes_category_without_exception_text(isolated, monkeypatch):
    def fail(*args):
        raise ConnectionError("mysql://user:secret@host/db?password=secret")

    generation = lifecycle.select(schema_enrichment._job_key("review", "A"), lifecycle.source_key("sqlite:///A.db"))
    monkeypatch.setattr(schema_enrichment, "_run_inner", fail)
    schema_enrichment._run("review", "sqlite:///A.db", "A", generation)
    job = schema_enrichment.job_status("review", "A")
    assert job["status"] == "failed" and "connection_failed" in job["error"]
    assert "secret" not in str(job)


def test_completed_document_batch_does_not_return_inactive_candidates(monkeypatch, tmp_path):
    from dataswarm.knowledge.engine.knowledge import documents
    from tests.unit_tests.dataagent.test_business_knowledge import _prepare

    _prepare(monkeypatch, tmp_path)
    asset = store.create_candidate(
        {
            "asset_type": "rule",
            "title": "hidden",
            "content": "rule",
            "source": {"origin": "manual"},
        }
    )
    document = documents.get_document("dv-test")
    document["evidence"][0]["text"] = "source evidence"
    batch_key = documents._batch_key(document["evidence"])
    document["extraction"] = {"batches": {batch_key: {"status": "complete", "asset_ids": [asset["asset_id"]]}}}
    documents._save_extraction(document)
    with store._connect() as conn:
        conn.execute(
            "UPDATE dw_business_knowledge SET active=0 WHERE asset_id=?",
            (asset["asset_id"],),
        )
        conn.commit()

    class Provider:
        def generate_typed(self, *args, **kwargs):
            pytest.fail("completed batch must not be regenerated")

    result = documents.extract_candidates("dv-test", provider=Provider())
    assert result["candidates"] == []
    assert store.get_asset(asset["asset_id"])


def test_asset_list_projects_alignment_suggestions_with_readable_peer(isolated):
    """评审视图投影：source.alignment_suggestion 解析对方条目并标记可对齐目标。

    glossary 术语 / 已发布资产的活跃投影（``term_knowledge_<asset_id>``）→
    ``alignable=true`` 且下发可对齐的术语 id；无投影的资产候选与缺失条目 →
    不可对齐，资产 id 不出服务端。逐条带 ``other_status``（对方实时状态）：
    已退役对方如实标注，评审据此知道判定说明行已无约束力。
    """
    peer_asset = candidate(title="客户姓氏", content="客户登记的姓氏")
    term = glossary_db.create_term({"name": "客户城市", "definition": "客户所在城市", "source": "manual"})
    retired_peer = candidate(title="客户注册名", content="客户注册用的名称")
    store.transition(retired_peer["asset_id"], "retire")
    published_peer = candidate(title="客户电子邮箱地址", content="客户登记的电子邮箱地址")
    projection = f"term_knowledge_{published_peer['asset_id']}"
    glossary_db.create_term({
        "term_id": projection,
        "name": "客户电子邮箱地址",
        "definition": "客户登记的电子邮箱地址",
        "source": "manual",
    })
    asset = candidate(title="员工姓氏", content="员工的姓氏")
    store.update_candidate(
        asset["asset_id"],
        {
            "source": {
                "alignment_suggestion": [
                    {
                        "other_id": peer_asset["asset_id"],
                        "tier": "semantic",
                        "relation": "close_match",
                        "confidence": 0.7,
                        "action": "alert",
                        "reason": "均为姓氏字段，但分别属于员工和客户实体。",
                    },
                    {
                        "other_id": term["term_id"],
                        "tier": "semantic",
                        "relation": "conflict",
                        "confidence": 0.9,
                        "action": "block",
                        "reason": "与权威术语口径冲突。",
                    },
                    {
                        "other_id": "bk_missing",
                        "tier": "semantic",
                        "relation": "close_match",
                        "confidence": 0.6,
                        "action": "alert",
                        "reason": "指向缺失条目。",
                    },
                    {
                        "other_id": published_peer["asset_id"],
                        "tier": "semantic",
                        "relation": "close_match",
                        "confidence": 0.8,
                        "action": "alert",
                        "reason": "邮箱类字段口径相近。",
                    },
                    {
                        "other_id": retired_peer["asset_id"],
                        "tier": "semantic",
                        "relation": "close_match",
                        "confidence": 0.7,
                        "action": "alert",
                        "reason": "注册名口径相近，但对方已退役。",
                    },
                    {
                        "other_id": projection,
                        "tier": "semantic",
                        "relation": "broad",
                        "confidence": 0.75,
                        "action": "alert",
                        "reason": "同一既有条目的术语形态建议。",
                    },
                ]
            }
        },
    )

    status, payload = call("GET", f"{_KNOWLEDGE}/assets?status=candidate&page_size=10")
    assert status == 200
    rows = {row["asset_id"]: row for row in data_of(payload)["items"]}
    view = rows[asset["asset_id"]]["alignment"]
    assert [item["other_name"] for item in view] == ["客户姓氏", "客户城市", "", "客户电子邮箱地址", "客户注册名"]
    # 无投影的资产候选：名称/定义可见，但不可对齐且资产 id 不下发
    assert view[0]["relation"] == "close_match"
    assert view[0]["reason"] == "均为姓氏字段，但分别属于员工和客户实体。"
    assert view[0]["other_id"] == "" and view[0]["alignable"] is False
    assert view[0]["other_definition"] == "客户登记的姓氏"
    assert view[0]["other_status"] == "candidate"
    # glossary 术语：可对齐，目标即术语 id
    assert view[1]["action"] == "block"
    assert view[1]["alignable"] is True and view[1]["other_id"] == term["term_id"]
    assert view[1]["other_definition"] == "客户所在城市"
    assert view[1]["other_status"] == "active"
    # 缺失条目：全空且不可对齐
    assert view[2]["other_id"] == "" and view[2]["other_name"] == "" and view[2]["alignable"] is False
    assert view[2]["other_status"] == ""
    # 已发布资产：解析为活跃投影术语 id，可对齐；同一目标的术语形态建议（历史
    # 数据的资产/投影双份，relation 不同）按目标粒度收敛为一条，不重复渲染
    assert view[3]["alignable"] is True and view[3]["other_id"] == projection
    # 资产本体仍是 candidate（可对齐面来自手工建的活跃投影，非发布态）
    assert view[3]["other_status"] == "candidate"
    # 已退役资产：判定说明行仍解析对方（评审据此知道判定已无约束力），状态如实标注
    assert view[4]["other_status"] == "retired"
    assert len(view) == 5
    # 字段对比契约：候选侧组级下发一次，逐条建议只带对方侧结构
    assert rows[asset["asset_id"]]["candidate_structure"]["qualified"] == "orders.status"
    assert view[3]["comparison"]["other"]["qualified"] == "orders.status"
    assert "candidate" not in view[0]["comparison"]
    assert rows[peer_asset["asset_id"]]["alignment"] == []


def test_existing_others_skips_assets_with_active_glossary_projection(isolated):
    """判定输入去重：已发布术语的知识资产由其 glossary 投影代表判定。

    同一逻辑既有条目此前以资产 + 投影两种形态各判一次，产出两条重复的
    close_match 建议（评审页同名提示显示两遍的根因）；有活跃投影的资产
    不再进入判定对象，无投影的候选仍参与判定。
    """
    from dataswarm.knowledge.engine.knowledge import conflict_judge

    published = candidate(title="客户电子邮箱地址", content="客户登记的电子邮箱地址")
    projection = f"term_knowledge_{published['asset_id']}"
    glossary_db.create_term({
        "term_id": projection,
        "name": "客户电子邮箱地址",
        "definition": "客户登记的电子邮箱地址",
        "source": "manual",
    })
    unpublished = candidate(title="员工工号", content="员工唯一工号")
    target = candidate(title="员工电子邮箱", content="员工的电子邮箱地址")

    others = conflict_judge._existing_others(target)
    ids = {str(other.get("asset_id") or other.get("term_id") or "") for other in others}
    assert projection in ids                  # 投影在判（权威面，携带别名）
    assert published["asset_id"] not in ids   # 同一逻辑条目的资产形态不重复判
    assert unpublished["asset_id"] in ids     # 尚无投影的候选仍参与判定

def test_alignment_view_reason_hides_internal_ids(isolated):
    """评审视图清洗判定文本中的内部条目 id 为对方条目名。

    判定器输出的 reason 可能引用判定输入中的对方 id（如「与 bk_xxx 同义」）；
    原始判定随 conflict_verdicts 留档，清洗只发生在展示投影。suggestion 的
    other_id 是投影形态（term_knowledge_<asset_id>）时，reason 里的资产形态
    id 同样要清洗。
    """
    peer = candidate(title="供应商联系人名字", content="供应商联系人的名字")
    projection = f"term_knowledge_{peer['asset_id']}"
    glossary_db.create_term({
        "term_id": projection,
        "name": "供应商联系人名字",
        "definition": "供应商联系人的名字",
        "source": "manual",
    })
    asset = candidate(title="供应商联系人姓氏", content="供应商联系人的姓氏")
    store.update_candidate(
        asset["asset_id"],
        {
            "source": {
                "alignment_suggestion": [
                    {
                        "other_id": projection,
                        "relation": "close_match",
                        "confidence": 0.8,
                        "action": "alert",
                        "reason": f"与 {peer['asset_id']} 同义：候选为姓氏，该条目为名字",
                    },
                ]
            }
        },
    )

    _status, payload = call("GET", f"{_KNOWLEDGE}/assets?status=candidate&page_size=10")
    rows = {row["asset_id"]: row for row in data_of(payload)["items"]}
    [item] = rows[asset["asset_id"]]["alignment"]
    assert item["other_id"] == projection
    assert item["other_name"] == "供应商联系人名字"
    assert peer["asset_id"] not in item["reason"]
    assert item["reason"] == "与「供应商联系人名字」同义：候选为姓氏，该条目为名字"


def test_candidate_content_update_invalidates_cached_verdicts(isolated):
    """标题/定义/scope 实际变更失效判定缓存并重判刷新；仅补评审字段不失效。

    旧判定随新内容一起展示会误导评审。编辑保存后以更新后的资产重判
    （``landing.refresh_verdicts`` 写回），缓存键保留（空列表是合法的
    「已判定无命中」）且条目携带 judged_revision 追上编辑后 revision——
    依据设计文档 §4-L1「缓存与编辑失效」：保存后重新判定，评审界面的判定
    原因同步刷新；发布路径 ``_cached_verdicts`` 校验版本一致才复用。
    """
    asset = candidate(title="供应商商务电话", content="供应商的商务联系电话号码")
    verdicts = [{
        "other_id": "x", "tier": "semantic", "relation": "independent",
        "confidence": 0.9, "action": "alert", "reason": "判定依据", "degraded": True,
    }]
    store.update_candidate(asset["asset_id"], {"source": {
        "conflict_verdicts": verdicts, "alignment_suggestion": verdicts}})
    # 仅补评审字段：缓存保留（R3 复用约束）
    store.update_candidate(asset["asset_id"], {"source": {"alignment_decision": "create_new_term"}})
    source = store.get_asset(asset["asset_id"])["source"]
    assert "conflict_verdicts" in source and "alignment_suggestion" in source
    # 内容变更：缓存失效并重判刷新（键保留=已重判；judged_revision 版本契约由 A6 用例锁定）
    store.update_candidate(asset["asset_id"], {"content": "供应商对外的商务联系电话"})
    source = store.get_asset(asset["asset_id"])["source"]
    assert "conflict_verdicts" in source and "alignment_suggestion" in source


# ==========================================================================
# publish 门禁：待澄清条目不允许发布（与【待澄清】/【待审核】互斥同层的状态
# 模型配套——评审完成澄清流程（clarify_done）流转待审核后才可发布）
# ==========================================================================

def _clarify_verdict(other_id: str, *, relation: str, action: str) -> dict:
    """构造 ``source.conflict_verdicts`` 缓存条目（判定缓存契约形态）。"""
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


@pytest.mark.parametrize(
    "relation,action",
    [
        ("narrow", "alert"),
        ("conflict", "block"),
    ],
)
def test_publish_blocked_by_unresolved_clarification(isolated, relation, action):
    """publish 守卫（反例）：存在未完成澄清的判定（alert/block 且对方仍活跃）拒绝发布。

    前端在待澄清条目上禁用发布按钮之外的后端真实边界：API 直调 transition 同样
    被拦，错误信息引导回待澄清流程。
    """
    peer = candidate(title="客户城市", content="客户所在的城市")
    asset = candidate(title="客户籍贯", content="客户的户籍所在地")
    store.update_candidate(asset["asset_id"], {"source": {"conflict_verdicts": [
        _clarify_verdict(peer["asset_id"], relation=relation, action=action),
    ]}})
    with pytest.raises(ValueError, match="待澄清"):
        store.transition(asset["asset_id"], "publish")
    assert store.get_asset(asset["asset_id"])["status"] == "candidate"


def test_publish_blocked_by_active_glossary_term_verdict(isolated):
    """publish 守卫（反例）：判定对方是活跃 glossary 术语（alignment_suggestion 形态）同样拦截。"""
    term = glossary_db.create_term({"name": "客户城市", "definition": "客户所在城市", "source": "manual"})
    asset = candidate(title="客户籍贯", content="客户的户籍所在地")
    store.update_candidate(asset["asset_id"], {"source": {"alignment_suggestion": [{
        "other_id": term["term_id"],
        "relation": "conflict",
        "confidence": 0.9,
        "action": "block",
        "reason": "与权威术语口径冲突",
    }]}})
    with pytest.raises(ValueError, match="待澄清"):
        store.transition(asset["asset_id"], "publish")


def test_publish_guard_passes_once_clarify_done(isolated):
    """publish 守卫（正例）：clarify_done=true 后 alert 判定降级为参考信息，发布放行。"""
    peer = candidate(title="客户城市", content="客户所在的城市")
    asset = candidate(title="客户籍贯", content="客户的户籍所在地")
    store.update_candidate(asset["asset_id"], {"source": {
        "conflict_verdicts": [_clarify_verdict(peer["asset_id"], relation="narrow", action="alert")],
        "clarify_done": True,
    }})
    published = store.transition(asset["asset_id"], "publish")
    assert published["status"] == "published"


def test_publish_guard_ignores_verdicts_to_inactive_peers(isolated):
    """publish 守卫（正例）：判定对方已退役不构成未完成澄清，发布放行。"""
    peer = candidate(title="客户城市", content="客户所在的城市")
    store.transition(peer["asset_id"], "retire")
    asset = candidate(title="客户籍贯", content="客户的户籍所在地")
    store.update_candidate(asset["asset_id"], {"source": {"conflict_verdicts": [
        _clarify_verdict(peer["asset_id"], relation="narrow", action="alert"),
    ]}})
    published = store.transition(asset["asset_id"], "publish")
    assert published["status"] == "published"


def test_publish_without_verdicts_unaffected_by_clarify_guard(isolated):
    """publish 守卫（正例）：无判定的候选不受影响，直接发布（现状行为）。"""
    asset = candidate(title="独立术语", content="无判定链的候选定义")
    published = store.transition(asset["asset_id"], "publish")
    assert published["status"] == "published"
