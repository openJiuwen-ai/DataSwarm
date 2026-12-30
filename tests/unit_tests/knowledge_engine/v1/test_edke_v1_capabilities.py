# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""/v1 能力分离：企业只读消费主体直接调用写接口也在服务端被拒绝。

G5 的企业权限底线：只读消费主体可读知识、管理自己的会话、发起分析；编辑 Working Copy、
发布/导入 Release、写指标/术语/知识/数据源/看板/巡检、改设置与管理空间等接口都必须由服务端
在参数校验、幂等和数据面之前拒绝（403 ACCESS_DENIED）。本文件核对能力分类与全部登记接口。
"""

from __future__ import annotations

import re

import pytest

from dataswarm.knowledge.service.v1 import registry
from tests.unit_tests.knowledge_engine.v1.edke_helpers import (
    READONLY_CONSUMER_CAPABILITIES,
    call_on,
    readonly_consumer,
)

READ_ONLY_CAPABILITIES = frozenset({
    "analysis:read", "dashboard:read", "glossary:read", "inspection:read", "knowledge:read",
    "metrics:read", "release:read", "semantic:read", "session:read", "source:read",
    "workspace:metadata-read", "workspace:read",
})
CONSUMER_WRITABLE_CAPABILITIES = frozenset({"analysis:run", "session:manage"})
FORBIDDEN_CAPABILITIES = frozenset({
    "analysis:host", "dashboard:write", "glossary:admin", "glossary:write", "inspection:write",
    "knowledge:admin", "knowledge:publish", "knowledge:write", "metrics:publish", "metrics:write",
    "release:export", "release:import", "release:publish", "semantic:collect", "semantic:curate",
    "settings:manage",
    "source:configure", "working-copy:write", "workspace:admin",
})
CONSUMER_KEY_WRITES = {
    "createDataSource", "createDashboard", "createGlossaryTerm", "createInspectionFixPlan",
    "createKnowledgeAsset", "createMetric", "createWorkspace", "importRelease", "publishMetricRelease",
    "publishRelease", "replaceEmbeddingSettings", "startSemanticRun", "updateSemanticWorkbench",
    "validateWorkingCopy",
}


@pytest.fixture(scope="module")
def operations():
    return registry.load().operations()


def test_every_registered_capability_is_classified(operations):
    """新增能力必须同时归类为只读、消费写（会话/分析）或禁止，避免漏进只读主体或被矩阵漏测。"""
    declared = {operation.capability for operation in operations}
    classified = READ_ONLY_CAPABILITIES | CONSUMER_WRITABLE_CAPABILITIES | FORBIDDEN_CAPABILITIES
    assert declared <= classified, sorted(declared - classified)
    assert READONLY_CONSUMER_CAPABILITIES == READ_ONLY_CAPABILITIES | CONSUMER_WRITABLE_CAPABILITIES
    assert READONLY_CONSUMER_CAPABILITIES.isdisjoint(FORBIDDEN_CAPABILITIES)
    assert FORBIDDEN_CAPABILITIES <= declared, sorted(FORBIDDEN_CAPABILITIES - declared)


def test_mutating_operations_do_not_rely_on_read_only_capabilities(operations):
    for operation in operations:
        if operation.side_effects or operation.method in {"PUT", "PATCH", "DELETE"}:
            assert operation.capability not in READ_ONLY_CAPABILITIES, operation.operation_id


def test_readonly_consumer_is_denied_every_forbidden_operation(operations):
    """缺能力的直接调用在路由第 2 步统一 403，不会走到参数校验、消息体解析或数据面。"""
    consumer = readonly_consumer()
    denied = [operation for operation in operations if not consumer.allows(operation.capability)]
    assert {operation.capability for operation in denied} == FORBIDDEN_CAPABILITIES
    assert {operation.operation_id for operation in denied} >= CONSUMER_KEY_WRITES
    allowed_side_effects = {
        operation.operation_id for operation in operations
        if operation.side_effects and consumer.allows(operation.capability)
    }
    assert allowed_side_effects == {"createSession", "closeSession"}

    for operation in denied:
        sample = re.sub(r"\{[^}]+\}", "x1", operation.path)
        status, payload = call_on(
            registry.load(), operation.method, sample,
            headers={"Idempotency-Key": "readonly-denied"}, principal=consumer,
        )
        assert status == 403, (operation.operation_id, status, payload)
        assert payload["error"]["code"] == "ACCESS_DENIED", operation.operation_id
        assert payload["error"]["details"] == {"operation": operation.operation_id}
        assert "data" not in payload


def test_production_registry_rejects_an_operation_without_capability():
    from dataswarm.knowledge.service.v1.router import route
    from tests.unit_tests.knowledge_engine.v1.edke_helpers import isolated_router

    with isolated_router() as fresh:
        route("GET", "/v1/unprotected", operation_id="unprotected", summary="x")(lambda req: {})
        with pytest.raises(ValueError, match="must declare a capability"):
            registry._ensure_declared_capabilities(fresh)
