# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""/v1 的业务知识接口。候选和文档走测试进程自己的临时元库。

评审列表四种形态（逐候选、按组、待澄清、待审核）的筛选口径，由就地迁移的老用例覆盖
（``tests/unit_tests/dataagent/test_knowledge_grouped_listing.py`` 等）。这里只锁定 ``/v1``
自己的契约：envelope、游标分页、幂等、请求体声明、稳定错误码和状态码；需要业务层抛出
某种失败的用例，替身的是对应的业务函数。
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from dataswarm.knowledge.engine.access.connectors.errors import SourceNotFoundError
from dataswarm.knowledge.engine.common import workspace_context
from dataswarm.knowledge.engine.knowledge import documents, extraction_jobs, schema_enrichment, store
from dataswarm.knowledge.engine.knowledge.document_cleaning import DocumentQualityError
from dataswarm.knowledge.engine.knowledge.extraction_admission import AdmissionRequired
from dataswarm.knowledge.service.v1 import registry, retired, router
from dataswarm.knowledge.service.v1.domains import knowledge
from dataswarm.knowledge.service.v1.request import Principal, V1Request
from tests.unit_tests.dataagent.fixtures.knowledge_fixture import (
    WORKSPACE,
    prepare_metadata_db,
    seed_candidate,
    seed_document,
)
from tests.unit_tests.knowledge_engine.v1.edke_helpers import call, call_on, data_of

TEMPLATE = "/v1/workspaces/{workspace_id}/knowledge"
ROOT = TEMPLATE.replace("{workspace_id}", WORKSPACE)
LEGACY_PREFIX = "/api/dataagent/knowledge"
#: 基线上旧接口的完整清单，每个旧地址写成 ``"METHOD /路径"``
INVENTORY = Path(__file__).with_name("legacy_routes.txt")
#: 只能读知识库的调用方
READER = Principal("reader", capabilities=frozenset({knowledge.CAP_READ}))
UPLOAD_LIMIT = 42 * 1024 * 1024
#: 引擎以 DocumentQualityError 抛出的质量码（document_quality_blocked 是按文字识别的，另有一处用例）
ENGINE_QUALITY_CODES = sorted(set(knowledge.QUALITY_CODES) - {"document_quality_blocked"})


def _legacy_inventory() -> set[str]:
    return {line.strip() for line in INVENTORY.read_text(encoding="utf-8").splitlines() if not line.startswith("#")}


def _is_knowledge(route: str) -> bool:
    return route.partition(" ")[2].startswith(LEGACY_PREFIX)


@pytest.fixture()
def knowledge_env(monkeypatch, tmp_path):
    """临时元库 + 工作空间桩：路由解析路径里的工作空间时拿到的是同一个上下文。"""
    monkeypatch.setenv("KNOWLEDGE_RETIRED_RETENTION_DAYS", "0")
    prepare_metadata_db(monkeypatch, tmp_path)
    context = workspace_context.current_workspace()
    monkeypatch.setattr(workspace_context, "resolve", lambda workspace_id=None: context)
    monkeypatch.setattr(workspace_context, "set_current", lambda workspace_id=None: None)
    monkeypatch.setattr(workspace_context, "reset", lambda token: None)
    return tmp_path


def _term(title: str, content: str) -> dict:
    return seed_candidate({
        "asset_type": "term", "title": title, "content": content,
        "scope": {"workspace_wide": True}, "source": {"origin": "manual"},
    })


def _rule_without_scope(title: str) -> dict:
    """手工录入、没有适用范围的规则：发布前必须先绑定适用范围，属于【待澄清】。"""
    return seed_candidate({
        "asset_type": "rule", "title": title, "content": title, "scope": {}, "source": {"origin": "manual"},
    })


def _issues(payload: dict) -> list[tuple[str, str]]:
    """校验失败的字段位置和原因（说明文字不在断言里）。"""
    return [(field["name"], field["reason"]) for field in payload["error"]["details"]["fields"]]


def test_every_knowledge_operation_is_registered_with_its_legacy_route():
    registry.load()
    operations = [item for item in registry.ROUTER.operations() if item.path.startswith(f"{TEMPLATE}/")]
    assert {f"{item.method} {item.path[len(TEMPLATE):]}" for item in operations} == {
        "GET /assets", "GET /assets/{asset_id}", "POST /assets", "POST /assets/{asset_id}:clone",
        "PATCH /assets/{asset_id}", "POST /assets/{asset_id}:transition",
        "GET /documents", "GET /documents/{version_id}/candidates", "DELETE /documents/{version_id}",
        "POST /documents:parse", "POST /documents:upload", "POST /documents:extract",
        "POST /documents/{version_id}:extract",
        "GET /retired/sources", "POST /retired:purge",
        "POST /schema-enrichment:run", "POST /schema-enrichment:cancel",
    }
    taken = {route for item in operations for route in item.legacy}
    assert taken == {
        "GET /api/dataagent/knowledge", "GET /api/dataagent/knowledge/assets",
        "GET /api/dataagent/knowledge/assets/{id}", "POST /api/dataagent/knowledge/assets",
        "POST /api/dataagent/knowledge/assets/{id}/clone-candidate", "POST /api/dataagent/knowledge/assets/{id}/update",
        "POST /api/dataagent/knowledge/assets/{id}/transition",
        "GET /api/dataagent/knowledge/documents", "GET /api/dataagent/knowledge/documents/{id}/candidates",
        "DELETE /api/dataagent/knowledge/documents/{id}",
        "POST /api/dataagent/knowledge/documents/parse", "POST /api/dataagent/knowledge/documents/upload",
        "POST /api/dataagent/knowledge/documents/extract",
        "POST /api/dataagent/knowledge/documents/{id}/candidates/extract",
        "GET /api/dataagent/knowledge/retired/sources", "POST /api/dataagent/knowledge/retired/purge",
        "POST /api/dataagent/knowledge/schema-enrichment/run", "POST /api/dataagent/knowledge/schema-enrichment/cancel",
    }
    # 基线清单里业务知识库的旧接口每一条都有归宿：被这里接手、在 retired.py 里登记退役，
    # 或者属于知识提取设置（实例设置那一组接口接手）。旧地址的写法与清单逐字一致。
    inventory = {route for route in _legacy_inventory() if _is_knowledge(route)}
    gone = {route for route in retired.RETIRED_LEGACY_ROUTES if _is_knowledge(route)}
    assert inventory == taken | gone | {
        "GET /api/dataagent/knowledge/extraction-config", "POST /api/dataagent/knowledge/extraction-config",
        "DELETE /api/dataagent/knowledge/extraction-config",
    }
    assert gone == {
        "GET /api/dataagent/knowledge/{id}", "POST /api/dataagent/knowledge/schema-candidates/derive",
        "POST /api/dataagent/knowledge/resolve",
    }


def test_listing_returns_a_cursor_page_with_review_projections(knowledge_env):
    plain = _term("物流单号", "运单的物流编号")
    pending = _rule_without_scope("日期边界")

    status, payload = call("GET", f"{ROOT}/assets")

    assert status == 200
    page = data_of(payload)
    assert set(page) == {
        "workspace_id", "items", "next_page_token", "total", "status_counts", "type_counts", "pending_count",
    }
    assert page["workspace_id"] == WORKSPACE and page["total"] == 2 and page["next_page_token"] == ""
    rows = {row["asset_id"]: row for row in page["items"]}
    assert set(rows) == {plain["asset_id"], pending["asset_id"]}
    for row in rows.values():
        assert {"conflicts", "alignment", "candidate_structure", "scope_issues", "resolution_pending",
                "template_draft"} <= set(row)
    assert rows[pending["asset_id"]]["resolution_pending"] is True
    assert rows[plain["asset_id"]]["resolution_pending"] is False
    assert page["pending_count"] == 1
    assert page["status_counts"] == {"candidate": 2} and page["type_counts"] == {"rule": 1, "term": 1}


def test_listing_pages_with_a_cursor_bound_to_the_filters(knowledge_env):
    ids = {_term(title, title)["asset_id"] for title in ("术语甲", "术语乙", "术语丙")}

    status, payload = call("GET", f"{ROOT}/assets?page_size=2")
    page = data_of(payload)
    assert status == 200 and len(page["items"]) == 2 and page["total"] == 3
    assert page["next_page_token"]

    status, payload = call("GET", f"{ROOT}/assets?page_size=2&page_token={page['next_page_token']}")
    last = data_of(payload)
    assert status == 200 and len(last["items"]) == 1 and last["next_page_token"] == "" and last["total"] == 3
    assert {row["asset_id"] for row in page["items"] + last["items"]} == ids

    # 带着上一页的游标却换了筛选条件：前后两页口径对不上
    status, payload = call("GET", f"{ROOT}/assets?status=candidate&page_size=2&page_token={page['next_page_token']}")
    assert status == 400 and payload["error"]["code"] == "INVALID_PAGE_TOKEN"

    listing = registry.ROUTER.match("GET", f"{ROOT}/assets")[0]
    assert listing.page_size == (50, 500)


def test_legacy_paging_parameters_are_replaced_by_the_cursor(knowledge_env):
    _term("物流单号", "运单的物流编号")

    status, payload = call("GET", f"{ROOT}/assets?page=1&page_size=10&workspace_id=other")

    assert status == 422 and payload["error"]["code"] == "VALIDATION_FAILED"
    assert _issues(payload) == [("page", "unknown_parameter"), ("workspace_id", "unknown_parameter")]
    # 评审页一直在用的 1/0 开关按布尔值解析，含义不变
    status, payload = call("GET", f"{ROOT}/assets?grouped=1")
    assert status == 200 and data_of(payload)["total_groups"] == 1


def test_grouped_listing_pages_by_group(knowledge_env):
    pair = {_term("订单状态", "源 A 的订单状态")["asset_id"], _term("订单状态", "源 B 的订单状态")["asset_id"]}
    single = _term("客户姓名", "客户的姓名")["asset_id"]

    status, payload = call("GET", f"{ROOT}/assets?grouped=1&page_size=1")
    page = data_of(payload)
    assert status == 200
    assert set(page) == {
        "workspace_id", "items", "next_page_token", "total", "total_groups", "status_counts", "type_counts",
        "pending_count",
    }
    assert page["total_groups"] == 2 and page["total"] == 3 and len(page["items"]) == 1
    assert set(page["items"][0]) == {"members", "member_count", "title"}
    assert page["next_page_token"]

    status, payload = call("GET", f"{ROOT}/assets?grouped=1&page_size=1&page_token={page['next_page_token']}")
    last = data_of(payload)
    assert status == 200 and len(last["items"]) == 1 and last["next_page_token"] == ""
    assert last["total_groups"] == 2 and last["total"] == 3

    seen = [{member["asset_id"] for member in group["members"]} for group in page["items"] + last["items"]]
    titled = {group["title"]: group for group in page["items"] + last["items"]}
    assert sorted(seen, key=len) == [{single}, pair]
    assert titled["订单状态"]["member_count"] == 2
    # 组里的成员是完整的候选，带逐候选形态下的全部投影
    members = [member for group in page["items"] + last["items"] for member in group["members"]]
    assert all({"conflicts", "alignment", "resolution_pending"} <= set(member) for member in members)


def test_pending_only_and_exclude_pending_forms(knowledge_env):
    pending = _rule_without_scope("日期边界")
    plain = _term("物流单号", "运单的物流编号")

    status, payload = call("GET", f"{ROOT}/assets?resolution_pending=1")
    page = data_of(payload)
    assert status == 200
    assert [row["asset_id"] for row in page["items"]] == [pending["asset_id"]] and page["total"] == 1
    assert "filtered_total" not in page and "total_groups" not in page

    # 待审核：total 仍是排除前的数量（页签计数），filtered_total 才是分页窗口的行数
    status, payload = call("GET", f"{ROOT}/assets?exclude_pending=1")
    page = data_of(payload)
    assert status == 200
    assert [row["asset_id"] for row in page["items"]] == [plain["asset_id"]]
    assert page["total"] == 2 and page["filtered_total"] == 1 and page["pending_count"] == 1
    # 过滤后只剩一页：游标直接到底，不会像旧的页码那样翻出一个空窗口
    assert page["next_page_token"] == ""


def test_asset_detail_wraps_the_asset_and_hides_inactive_rows(knowledge_env):
    asset = _term("订单状态", "订单当前所处的阶段")

    status, payload = call("GET", f"{ROOT}/assets/{asset['asset_id']}")
    assert status == 200
    detail = data_of(payload)["asset"]
    assert set(data_of(payload)) == {"workspace_id", "asset"}
    assert detail["asset_id"] == asset["asset_id"] and detail["title"] == "订单状态"
    assert {"conflicts", "events", "incoming_references"} <= set(detail)
    assert [event["action"] for event in detail["events"]] == ["create"]

    # 随数据源停用的条目对公共读取不可见
    with store._connect() as conn:
        conn.execute("UPDATE dw_business_knowledge SET active=0 WHERE asset_id=?", (asset["asset_id"],))
        conn.commit()
    status, payload = call("GET", f"{ROOT}/assets/{asset['asset_id']}")
    assert status == 404 and payload["error"]["code"] == "NOT_FOUND"
    status, payload = call("GET", f"{ROOT}/assets/bk_missing")
    assert status == 404 and payload["error"]["code"] == "NOT_FOUND"


def test_create_needs_an_idempotency_key_and_replays(knowledge_env):
    body = {"asset_type": "term", "title": "订单状态", "content": "订单当前所处的阶段", "source": {"origin": "manual"}}
    key = {"Idempotency-Key": "create-asset-1"}

    status, payload = call("POST", f"{ROOT}/assets", body)
    assert status == 400 and payload["error"]["code"] == "IDEMPOTENCY_KEY_REQUIRED"

    status, payload = call("POST", f"{ROOT}/assets", body, key)
    assert status == 201
    created = data_of(payload)
    assert set(created) == {"workspace_id", "asset"}
    assert created["workspace_id"] == WORKSPACE
    assert created["asset"]["status"] == "candidate" and created["asset"]["asset_id"].startswith("bk_")
    assert created["asset"]["scope"] == {} and created["asset"]["source"] == {"origin": "manual"}

    status, payload = call("POST", f"{ROOT}/assets", body, key)
    assert status == 201 and data_of(payload) == created
    status, payload = call("POST", f"{ROOT}/assets", {**body, "title": "另一个"}, key)
    assert status == 409 and payload["error"]["code"] == "IDEMPOTENCY_CONFLICT"

    status, payload = call("GET", f"{ROOT}/assets")
    assert [row["asset_id"] for row in data_of(payload)["items"]] == [created["asset"]["asset_id"]]


def test_create_rejects_undeclared_and_invalid_fields(knowledge_env):
    def submit(body: dict, key: str) -> tuple[int, dict]:
        return call("POST", f"{ROOT}/assets", body, {"Idempotency-Key": key})

    status, payload = submit({"asset_type": "term", "title": "x", "content": "y", "asset_id": "bk_fixed"}, "create-1")
    assert status == 422
    assert _issues(payload) == [("body.asset_id", "unknown_field")]
    status, payload = submit({"asset_type": "insight", "title": "x", "content": "y"}, "create-2")
    assert status == 422
    assert _issues(payload) == [("body.asset_type", "enum")]
    status, payload = submit({"asset_type": "term", "content": "y"}, "create-3")
    assert status == 422 and _issues(payload) == [("body.title", "missing")]
    # 过了字段声明、没过业务层校验：422，说明文字保留原文
    status, payload = submit({"asset_type": "term", "title": "x", "content": "y", "scope": {"table_ids": "orders"}},
                             "create-4")
    assert status == 422 and payload["error"]["code"] == "VALIDATION_FAILED"
    assert payload["error"]["message"].startswith("scope.table_ids must be an array")


def test_transition_declares_its_actions_and_keeps_gate_messages(knowledge_env):
    asset = _rule_without_scope("日期边界")

    def act(body: dict, key: str, asset_id: str | None = None) -> tuple[int, dict]:
        return call("POST", f"{ROOT}/assets/{asset_id or asset['asset_id']}:transition", body, {"Idempotency-Key": key})

    status, payload = act({"action": "archive"}, "transition-1")
    assert status == 422 and _issues(payload) == [("body.action", "enum")]
    # 发布门禁：没有适用范围的规则不能发布；说明文字是给评审页用的原文
    status, payload = act({"action": "publish"}, "transition-2")
    assert status == 422 and payload["error"]["code"] == "VALIDATION_FAILED"
    assert payload["error"]["message"].startswith("rule requires reviewed applicability")
    status, payload = act({"action": "retire", "actor": "reviewer"}, "transition-3")
    assert status == 200 and data_of(payload)["asset"]["status"] == "retired"
    status, payload = act({"action": "approve"}, "transition-4", "bk_missing")
    assert status == 404 and payload["error"]["code"] == "NOT_FOUND"


def test_update_and_clone(knowledge_env):
    asset = _term("订单状态", "订单当前所处的阶段")

    status, payload = call("PATCH", f"{ROOT}/assets/{asset['asset_id']}", {"title": "订单状态（修订）", "actor": "r"})
    assert status == 200
    updated = data_of(payload)["asset"]
    assert updated["title"] == "订单状态（修订）" and updated["content"] == asset["content"]
    assert updated["revision"] == asset["revision"] + 1
    # 没传的字段保持不变
    status, payload = call("PATCH", f"{ROOT}/assets/{asset['asset_id']}", {"source": {"alignment_decision": "x"}})
    assert status == 200 and data_of(payload)["asset"]["title"] == "订单状态（修订）"
    status, payload = call("PATCH", f"{ROOT}/assets/{asset['asset_id']}", {"status": "published"})
    assert status == 422 and _issues(payload) == [("body.status", "unknown_field")]
    status, payload = call("PATCH", f"{ROOT}/assets/bk_missing", {"title": "x"})
    assert status == 404 and payload["error"]["code"] == "NOT_FOUND"

    # 只能以已发布或已过时的规则、映射或示例为底稿新建修订
    status, payload = call("POST", f"{ROOT}/assets/{asset['asset_id']}:clone", {"actor": "r"},
                           {"Idempotency-Key": "clone-1"})
    assert status == 422 and payload["error"]["code"] == "VALIDATION_FAILED"
    assert payload["error"]["message"] == "only published or outdated knowledge can be cloned for revision"


def test_extraction_admission_is_reported_as_a_409_with_the_estimate(knowledge_env, monkeypatch):
    def refused(version_ids: list[str], *, estimate_fingerprint: str = "") -> dict:
        raise AdmissionRequired({
            "workspace_id": WORKSPACE, "decision": "confirmation_required", "estimated_batches": 201,
            "estimate_fingerprint": "fp-1", "documents": [],
        })

    monkeypatch.setattr(extraction_jobs, "submit_extraction", refused)
    status, payload = call("POST", f"{ROOT}/documents:extract", {"version_ids": ["dv-1"]},
                           {"Idempotency-Key": "extract-1"})
    assert status == 409
    # 错误码是业务层 decision 的大写形式；估算放在 details 里，供调用方确认后重新提交
    assert payload["error"] == {
        "code": "CONFIRMATION_REQUIRED", "message": "这次抽取的模型调用量较大，需要确认估算后重新提交",
        "retryable": False, "details": {"estimated_batches": 201, "estimate_fingerprint": "fp-1"},
    }

    # 确认估算之后：指纹原样交给业务层，任务入队后立即返回 202
    seen: list[tuple[list[str], str]] = []

    def accepted(version_ids: list[str], *, estimate_fingerprint: str = "") -> dict:
        seen.append((version_ids, estimate_fingerprint))
        return {"queued": ["dv-1"], "skipped": [{"version_id": "dv-2", "reason": "not_found"}]}

    monkeypatch.setattr(extraction_jobs, "submit_extraction", accepted)
    status, payload = call("POST", f"{ROOT}/documents:extract",
                           {"version_ids": ["dv-1", "dv-2"], "estimate_fingerprint": "fp-1"},
                           {"Idempotency-Key": "extract-2"})
    assert status == 202 and data_of(payload) == {
        "workspace_id": WORKSPACE, "queued": ["dv-1"], "skipped": [{"version_id": "dv-2", "reason": "not_found"}],
    }
    assert seen == [(["dv-1", "dv-2"], "fp-1")]


def test_single_document_extraction_shares_the_gate_and_reports_missing_documents(knowledge_env, monkeypatch):
    def refused(version_id: str, *, estimate_fingerprint: str = "") -> dict:
        raise AdmissionRequired({"workspace_id": WORKSPACE, "decision": "extraction_scope_too_large",
                                 "estimated_batches": 2400, "estimate_fingerprint": "fp-2", "documents": []})

    monkeypatch.setattr(documents, "get_document", lambda version_id: {"version_id": version_id})
    monkeypatch.setattr(documents, "extract_candidates", refused)
    status, payload = call("POST", f"{ROOT}/documents/dv-1:extract", {"estimate_fingerprint": "stale"},
                           {"Idempotency-Key": "extract-single-1"})
    assert status == 409 and payload["error"]["code"] == "EXTRACTION_SCOPE_TOO_LARGE"
    assert payload["error"]["details"] == {"estimated_batches": 2400, "estimate_fingerprint": "fp-2"}

    def blocked(version_id: str, *, estimate_fingerprint: str = "") -> dict:
        raise ValueError("document_quality_blocked")

    monkeypatch.setattr(documents, "extract_candidates", blocked)
    status, payload = call("POST", f"{ROOT}/documents/dv-1:extract", {}, {"Idempotency-Key": "extract-single-2"})
    assert status == 422 and payload["error"]["code"] == "DOCUMENT_QUALITY_BLOCKED"
    assert payload["error"]["message"] == "文档没有通过质量检查，无法开始知识抽取"

    # 文档版本不存在：404，不再是「校验失败」
    monkeypatch.setattr(documents, "get_document", lambda version_id: None)
    status, payload = call("POST", f"{ROOT}/documents/bk_missing:extract", {}, {"Idempotency-Key": "extract-single-3"})
    assert status == 404 and payload["error"]["code"] == "NOT_FOUND"


@pytest.mark.parametrize("business", ENGINE_QUALITY_CODES)
def test_document_quality_rejection_is_reported_with_the_public_code(knowledge_env, monkeypatch, business):
    """质量拒绝是 422：对外的码是业务层小写码的大写形式，说明和质量结论原样给出。"""
    detail = f"文档质量检查未通过：{business}"

    def rejected(file_name: str, content_base64: str, *, source_id: str = "") -> dict:
        raise DocumentQualityError(business, detail, {"status": "block"})

    monkeypatch.setattr(documents, "upload_and_parse", rejected)
    status, payload = call("POST", f"{ROOT}/documents:upload", {"file_name": "说明.txt", "content_base64": "YQ=="},
                           {"Idempotency-Key": f"upload-{business}"})
    assert status == 422
    assert payload["error"] == {
        "code": business.upper(), "message": detail, "retryable": False, "details": {"quality": {"status": "block"}},
    }
    assert payload["error"]["code"] == knowledge.QUALITY_CODES[business]


def test_validation_failures_outside_the_quality_check_keep_their_message(knowledge_env, monkeypatch):
    """质量检查之外的普通校验失败：422 VALIDATION_FAILED，说明文字保留原文。"""

    def oversized(file_name: str, content_base64: str, *, source_id: str = "") -> dict:
        raise ValueError("upload must be between 1 byte and 30 MiB")

    monkeypatch.setattr(documents, "upload_and_parse", oversized)
    status, payload = call("POST", f"{ROOT}/documents:upload", {"file_name": "说明.txt", "content_base64": "YQ=="},
                           {"Idempotency-Key": "upload-oversized"})
    assert status == 422 and payload["error"]["code"] == "VALIDATION_FAILED"
    assert payload["error"]["message"] == "upload must be between 1 byte and 30 MiB"


def test_every_document_quality_code_the_engine_raises_is_registered():
    """引擎会抛出的质量码，在接口模块里都有对应的大写稳定错误码：引擎新增质量码时要同步加一行。

    没登记的码在接口层构不成稳定错误，会变成 500。
    """
    raise_site = re.compile(r'(?:DocumentQualityError|_raise_quality)\(\s*"([a-z_]+)"')
    raised: set[str] = set()
    for path in sorted(Path(documents.__file__).parent.rglob("*.py")):
        raised.update(raise_site.findall(path.read_text(encoding="utf-8")))
    # 表的键是业务层的小写码：引擎抛出的那些，外加按文字识别的 document_quality_blocked
    assert raised == set(ENGINE_QUALITY_CODES)
    assert set(knowledge.QUALITY_CODES) == set(ENGINE_QUALITY_CODES) | {"document_quality_blocked"}
    for operation in ("parse", "upload"):
        errors = registry.ROUTER.match("POST", f"{ROOT}/documents:{operation}")[0].errors
        assert {knowledge.QUALITY_CODES[code] for code in raised} <= set(errors)


def test_knowledge_error_codes_use_the_spelling_of_the_rest_of_the_api():
    """对外错误码只有一种写法：大写字母加下划线；业务层的小写码不出现在任何接口的错误声明里。"""
    registry.load()
    declared = {code for item in registry.ROUTER.operations() if item.path.startswith(f"{TEMPLATE}/")
                for code in item.errors}
    assert all(re.fullmatch(r"[A-Z][A-Z0-9_]*", code) for code in declared), sorted(declared)
    business = set(knowledge.QUALITY_CODES) | {"confirmation_required", "extraction_scope_too_large"}
    assert not declared & business
    assert {*knowledge.QUALITY_CODES.values(), "CONFIRMATION_REQUIRED", "EXTRACTION_SCOPE_TOO_LARGE"} <= declared
    for decision, public in (("confirmation_required", "CONFIRMATION_REQUIRED"),
                             ("extraction_scope_too_large", "EXTRACTION_SCOPE_TOO_LARGE")):
        assert public == decision.upper() and public in declared


def test_parse_passes_the_path_and_source_and_reports_import_errors(knowledge_env, monkeypatch):
    seen: list[tuple[str, str]] = []

    def parse(path: str, *, source_id: str = "") -> dict:
        seen.append((path, source_id))
        return {"version_id": "dv-9", "text": "正文", "quality": {"status": "pass"}}

    monkeypatch.setattr(documents, "parse", parse)
    status, payload = call("POST", f"{ROOT}/documents:parse", {"path": "/imports/说明.md", "source_id": "A"},
                           {"Idempotency-Key": "parse-1"})
    assert status == 201
    assert data_of(payload) == {
        "workspace_id": WORKSPACE, "version_id": "dv-9", "text": "正文", "quality": {"status": "pass"},
    }
    assert seen == [("/imports/说明.md", "A")]

    def outside(path: str, *, source_id: str = "") -> dict:
        raise ValueError("document must be inside configured import directory: /imports")

    monkeypatch.setattr(documents, "parse", outside)
    status, payload = call("POST", f"{ROOT}/documents:parse", {"path": "/etc/passwd"},
                           {"Idempotency-Key": "parse-2"})
    assert status == 422 and payload["error"]["code"] == "VALIDATION_FAILED"
    assert payload["error"]["message"] == "document must be inside configured import directory: /imports"


def test_upload_accepts_42_mib_while_other_operations_take_the_default_limit(knowledge_env):
    upload = registry.ROUTER.match("POST", f"{ROOT}/documents:upload")[0]
    create = registry.ROUTER.match("POST", f"{ROOT}/assets")[0]
    assert upload.max_body_bytes == UPLOAD_LIMIT == knowledge.UPLOAD_MAX_BODY_BYTES
    assert create.max_body_bytes is None

    # 上传接口的上限：路由在解析请求体之前按字节数拒绝；这里直接构造请求，跳过助手的 JSON 编码
    response = router.dispatch(V1Request(
        method="POST", path=f"{ROOT}/documents:upload",
        raw_body=b'{"content_base64":"' + b"A" * UPLOAD_LIMIT + b'"}',
        headers={"content-type": "application/json", "idempotency-key": "upload-limit"},
    ))
    assert response.status == 413 and response.body["error"]["details"] == {"limit_bytes": UPLOAD_LIMIT}
    assert response.body["error"]["code"] == "PAYLOAD_TOO_LARGE"

    status, payload = call("POST", f"{ROOT}/assets",
                           {"asset_type": "example", "title": "x", "content": "x" * (1024 * 1024)},
                           {"Idempotency-Key": "create-limit"})
    assert status == 413
    assert payload["error"] == {
        "code": "PAYLOAD_TOO_LARGE", "retryable": False, "details": {"limit_bytes": 1024 * 1024},
        "message": f"请求体超过这个接口的上限（{1024 * 1024} 字节）",
    }


def test_documents_are_listed_read_and_deleted(knowledge_env):
    kept = seed_document(text="退款按原渠道原路退回。", name="退款说明.md")
    removed = seed_document(text="订单状态指订单当前所处的阶段。", name="订单说明.md")

    status, payload = call("GET", f"{ROOT}/documents")
    assert status == 200
    page = data_of(payload)
    assert set(page) == {"workspace_id", "items", "next_page_token", "total"} and page["total"] == 2
    rows = {row["version_id"]: row for row in page["items"]}
    assert set(rows) == {kept["document_version_id"], removed["document_version_id"]}
    assert set(rows[kept["document_version_id"]]) == {
        "version_id", "document_id", "source_id", "name", "sha256", "status", "created_at", "updated_at", "path",
        "chunk_count", "character_count", "extraction_status", "extraction_error", "extraction_failed_batches",
    }
    assert rows[kept["document_version_id"]]["name"] == "退款说明.md"

    status, payload = call("GET", f"{ROOT}/documents?page_size=1")
    page = data_of(payload)
    assert len(page["items"]) == 1 and page["next_page_token"]
    status, payload = call("GET", f"{ROOT}/documents?page_size=1&page_token={page['next_page_token']}")
    last = data_of(payload)
    assert {row["version_id"] for row in page["items"] + last["items"]} == set(rows)
    assert last["next_page_token"] == ""

    status, payload = call("GET", f"{ROOT}/documents/{kept['document_version_id']}/candidates")
    assert status == 200
    assert set(data_of(payload)) == {"workspace_id", "document"}
    assert data_of(payload)["document"]["text"] == "退款按原渠道原路退回。"

    status, payload = call("DELETE", f"{ROOT}/documents/{removed['document_version_id']}")
    assert status == 200
    assert data_of(payload) == {
        "workspace_id": WORKSPACE, "version_id": removed["document_version_id"],
        "retired_candidates": [], "retire_failed": [],
    }
    status, payload = call("GET", f"{ROOT}/documents/{removed['document_version_id']}/candidates")
    assert status == 404 and payload["error"]["code"] == "NOT_FOUND"
    status, payload = call("DELETE", f"{ROOT}/documents/{removed['document_version_id']}")
    assert status == 404 and payload["error"]["code"] == "NOT_FOUND"
    status, payload = call("GET", f"{ROOT}/documents")
    assert [row["version_id"] for row in data_of(payload)["items"]] == [kept["document_version_id"]]


def test_retired_sources_and_purge(knowledge_env):
    def from_document(title: str, version_id: str) -> dict:
        asset = seed_candidate({
            "asset_type": "term", "title": title, "content": title, "scope": {"workspace_wide": True},
            "source": {"origin": "manual", "document_version_id": version_id, "name": f"{version_id}.md"},
        })
        store.transition(asset["asset_id"], "retire")
        return asset

    first = from_document("旧口径甲", "dv-a")
    second = from_document("旧口径乙", "dv-a")
    manual = _term("物流单号", "运单的物流编号")

    status, payload = call("GET", f"{ROOT}/retired/sources")
    page = data_of(payload)
    assert status == 200 and set(page) == {"workspace_id", "items", "next_page_token", "total"}
    # 人工退役的条目没有来源文档，不出现在这里
    assert page["items"] == [{"document_version_id": "dv-a", "name": "dv-a.md", "count": 2}] and page["total"] == 1

    # 三个条件至少给一个，防止误清空
    status, payload = call("POST", f"{ROOT}/retired:purge", {}, {"Idempotency-Key": "purge-1"})
    assert status == 422 and payload["error"]["code"] == "VALIDATION_FAILED"
    assert payload["error"]["message"] == "purge requires older_than_days, document_version_id, or all=true"
    status, payload = call("POST", f"{ROOT}/retired:purge", {"document_version_id": "dv-a"},
                           {"Idempotency-Key": "purge-2"})
    assert status == 200
    assert data_of(payload) == {"workspace_id": WORKSPACE, "deleted": 2,
                                "asset_ids": [first["asset_id"], second["asset_id"]]}
    status, payload = call("GET", f"{ROOT}/retired/sources")
    assert data_of(payload)["items"] == []
    assert store.get_asset(manual["asset_id"])["status"] == "candidate"


def test_derivation_run_and_cancel(knowledge_env, monkeypatch):
    """提交派生任务：转去后台的才是 202，当场就有结论的是 200；取消固定 202。"""
    calls: list[tuple[str, str]] = []
    outcomes = iter(("queued", "already_running", "superseded", "not_applicable"))

    def submit(workspace_id: str, *, db_ref: str = "", source_id: str = "") -> dict:
        calls.append((workspace_id, source_id))
        return {"status": next(outcomes)}

    monkeypatch.setattr(schema_enrichment, "submit", submit)
    monkeypatch.setattr(schema_enrichment, "derivation_status", lambda workspace_id, source_id="": {
        "status": "running", "source_id": source_id,
    })
    for outcome, expected in (("queued", 202), ("already_running", 202), ("superseded", 200), ("not_applicable", 200)):
        status, payload = call("POST", f"{ROOT}/schema-enrichment:run", {"source_id": "A"},
                               {"Idempotency-Key": f"derive-{outcome}"})
        assert status == expected, outcome
        assert data_of(payload) == {
            "workspace_id": WORKSPACE, "status": outcome,
            "knowledge_derivation": {"status": "running", "source_id": "A"},
        }
    assert calls == [(WORKSPACE, "A")] * 4
    # 声明的成功状态码是 202；上面两种当场有结论的情况是处理函数当次改成的 200
    assert registry.ROUTER.match("POST", f"{ROOT}/schema-enrichment:run")[0].success_status == 202
    # 同一个幂等键重放：连同当次的状态码一起重放
    status, payload = call("POST", f"{ROOT}/schema-enrichment:run", {"source_id": "A"},
                           {"Idempotency-Key": "derive-not_applicable"})
    assert status == 200 and data_of(payload)["status"] == "not_applicable"

    # 数据源不存在：404（旧接口统一按 400 返回）
    def missing(*_args: object, **_kwargs: object) -> dict:
        raise SourceNotFoundError("source not found")

    monkeypatch.setattr(schema_enrichment, "submit", missing)
    status, payload = call("POST", f"{ROOT}/schema-enrichment:run", {"source_id": "ghost"},
                           {"Idempotency-Key": "derive-ghost"})
    assert status == 404 and payload["error"]["code"] == "SOURCE_NOT_FOUND"

    monkeypatch.setattr(schema_enrichment, "cancel", lambda workspace_id, source_id="": {"status": "not_running"})
    status, payload = call("POST", f"{ROOT}/schema-enrichment:cancel", {"source_id": "A"},
                           {"Idempotency-Key": "derive-cancel"})
    assert status == 202
    assert data_of(payload) == {
        "workspace_id": WORKSPACE, "status": "not_running",
        "knowledge_derivation": {"status": "running", "source_id": "A"},
    }


def test_reviewing_needs_the_publish_capability(knowledge_env):
    asset = _term("订单状态", "订单当前所处的阶段")

    status, payload = call_on(router.ROUTER, "POST", f"{ROOT}/assets/{asset['asset_id']}:transition",
                              {"action": "approve"}, {"Idempotency-Key": "transition-reader"}, principal=READER)
    assert status == 403 and payload["error"]["code"] == "ACCESS_DENIED"
    assert payload["error"]["details"] == {"operation": "transitionKnowledgeAsset"}
    status, payload = call_on(router.ROUTER, "GET", f"{ROOT}/assets", principal=READER)
    assert status == 200 and data_of(payload)["total"] == 1
    assert store.get_asset(asset["asset_id"])["status"] == "candidate"
