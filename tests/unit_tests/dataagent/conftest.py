# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""dataagent 单测环境隔离：默认关闭向量/嵌入通道（网络 + faiss 双红线）。

对齐 ``tests/unit_tests/web/conftest.py`` 的 ``_emb_off_by_default``：开发机
可能已配置真实嵌入端点（``config/.env`` 的 embed 段），不关会让单测真打
端点（网络 + 计费 + 不确定性）；且 Windows 上 faiss 链接的 OpenBLAS 多线程
预分配会 hard crash（test_glossary_sync.py 模块 docstring 的既有教训）。
需要向量层的用例显式开启并注入确定性桩（``vector_env`` / web 侧 ``emb_on``
模式）。

三条通道逐一处理：

- ``DATASWARM_METRICS_EMB_ENABLED=false``：metrics 与 semantic 的
  ``emb_available()`` 显式关闭优先 → 采集挂载的向量同步走 ``skipped``；
- glossary 的 ``_embedding_configured`` 是独立判定（读平台 embed 配置，
  不吃上述 env），须单独打桩；
- 向量目录钉 tmp：绝不写真实 ``data/``。
"""
import pytest


@pytest.fixture(autouse=True)
def _analysis_service_transport(request, monkeypatch):
    """Existing behavior tests use the real service owner with an in-process transport.

    HTTP authentication and process isolation are covered separately. Batch assertions
    now inspect the service-owned batch, never a production rail's local executor.
    """
    if request.module.__name__.rsplit(".", 1)[-1] not in {
        "test_analysis_task_execution", "test_analysis_query_sharing",
        "test_analysis_question_anchor", "test_analysis_review_findings",
    }:
        return
    from contextlib import nullcontext
    from dataswarm.knowledge.client import analysis_rail as adapter
    from dataswarm.knowledge.client.analysis_client import AnalysisClient
    from dataswarm.knowledge.service import analysis_session as service
    from dataswarm.knowledge.engine.analysis import fetch_service, runtime_api
    from dataswarm.knowledge.engine.common import workspace_context
    from jiuwenswarm.agents.harness.common.rails import analysis_runtime_rail as assembly

    monkeypatch.setattr(service, "_SESSIONS", {})
    original_start = fetch_service.start

    def start(body):
        return original_start({"session_id": "owner", **body})

    monkeypatch.setattr(fetch_service, "start", start)
    monkeypatch.setattr(adapter, "runtime_api", runtime_api, raising=False)

    def owner(rail):
        metadata = adapter.get_session_metadata(rail.session_id) or {}
        wid = metadata.get("workspace_id") or workspace_context.current_workspace().workspace_id
        execution = service._session(rail.session_id, wid)
        execution.analysis_id = rail.analysis_id
        execution._analysis_skill_loaded = rail._analysis_skill_loaded
        return execution

    class ServiceRail(adapter.AnalysisRuntimeRail):
        def _service_owner(self):
            return owner(self)

        @property
        def _fetch_batch(self):
            return owner(self)._fetch_batch

        def _collect_workers(self, **kwargs):
            return owner(self)._collect_workers(**kwargs)

        def _data_workspace_scope(self):
            return nullcontext()

    monkeypatch.setattr(adapter, "AnalysisRuntimeRail", ServiceRail)
    monkeypatch.setattr(assembly, "AnalysisRuntimeRail", ServiceRail)

    def call(_client, operation, **body):
        wid = body.get("workspace_id") or workspace_context.current_workspace().workspace_id
        execution = service._session(body["session_id"], wid)
        # Fixtures already install a scoped workspace, including intentionally
        # isolated cases without a real workspace registry.
        return service._handle(execution, operation, body)

    monkeypatch.setattr(AnalysisClient, "call", call)


@pytest.fixture(autouse=True)
def _vector_channels_off_by_default(monkeypatch, tmp_path):
    from pathlib import Path

    monkeypatch.setenv("JIUWENSWARM_DEPLOY_SCHEMA_DIR", str(Path(__file__).resolve().parents[3] / "deploy/schema"))
    monkeypatch.setenv("DATASWARM_METRICS_EMB_ENABLED", "false")
    monkeypatch.setenv("DATASWARM_SEMANTIC_VECTOR_DIR", str(tmp_path / "semantic-vectors"))
    from dataswarm.knowledge.engine.glossary import sync as glossary_sync

    monkeypatch.setattr(glossary_sync, "_embedding_configured", lambda: False)


@pytest.fixture()
def semantic_db(monkeypatch, tmp_path):
    """tmp sqlite 元库（跑真 DDL）：repository/采集线单测共用。

    从 test_semantic_vector_store.py 提升而来（阶段 A 起多处复用，原文件内
    定义保留不动）。
    """
    from dataswarm.knowledge.engine.common.schema.ensure import ensure_system_schema

    db_path = tmp_path / "semantic.db"
    monkeypatch.setenv("JIUWENSWARM_ORCH_DB", f"sqlite://{db_path}")
    ensure_system_schema(f"sqlite://{db_path}")
    return db_path


@pytest.fixture(autouse=True)
def _conflict_llm_stub_by_default(monkeypatch):
    """单测默认不打真实 LLM：冲突判定的 LLM 边界返回高置信 independent。

    T8 后 ``publication.publish_authority_asset`` 会走 ``conflict_judge.evaluate``，
    既有的自动发布用例若真打网关会把单测拖成分钟级（且 CI 无网关）。
    需要特定判定的用例自行 monkeypatch ``conflict_judge._call_llm`` / ``evaluate``，
    会覆盖本桩；真实 LLM 冒烟另用环境变量门控。
    """
    import os

    from dataswarm.knowledge.engine.knowledge import conflict_judge

    if os.environ.get("RUN_REAL_LLM") == "1":
        # 真实模型冒烟：显式退出，避免 autouse 桩把真实调用也桩住
        return
    monkeypatch.setattr(
        conflict_judge,
        "_call_llm",
        lambda prompt: '{"relation": "independent", "confidence": 0.95, "reason": "unit-test stub"}',
        raising=False,
    )
