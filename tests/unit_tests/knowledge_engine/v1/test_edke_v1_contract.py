# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""/v1 的契约测试：登记的接口、导出的契约文件、旧地址清单和 dwcli 的路由表互相对得上。

这些用例不经过业务代码，只核对「对外承诺的东西」彼此一致：每个接口都能被自己的地址找到，
没有兜底路由；旧地址要么被接手要么明确退役；仓库里的 OpenAPI 和映射表就是从登记导出的那一份；
命令行的每条命令都指向一个真实存在、参数名相同的接口。
"""

from __future__ import annotations

import importlib.util
import re
from pathlib import Path

import dwcli.main as dwcli
import pytest

from dataswarm.knowledge.service.v1 import errors, openapi, registry, retired
from dataswarm.knowledge.service.v1.errors import ApiError
from dataswarm.knowledge.service.v1.router import ROUTER, compile_path
from dataswarm.knowledge.service.v1.schema import Field, OneOf

REPO = Path(__file__).resolve().parents[4]
INVENTORY = Path(__file__).with_name("legacy_routes.txt")
CONTRACTS = REPO / "docs" / "specs"
LEGACY_ROUTE = re.compile(r"^(GET|POST|PUT|PATCH|DELETE) /(?:api|internal)/\S+$")
CODE = re.compile(r"^[A-Z][A-Z0-9_]*$")
OPERATION_ID = re.compile(r"^[a-z][A-Za-z0-9]*$")
PLACEHOLDER = re.compile(r"\{[^}]*\}")


@pytest.fixture(scope="module")
def operations():
    return registry.load().operations()


@pytest.fixture(scope="module")
def document(operations):
    return openapi.build_document(ROUTER)


def _norm(route: str) -> str:
    """抹平地址里的参数名：清单里写 ``{id}``、声明里写 ``{run_id}``，指的是同一个位置。"""
    method, _, path = route.partition(" ")
    return f"{method} {PLACEHOLDER.sub('{}', path)}"


def _inventory() -> set[str]:
    lines = INVENTORY.read_text(encoding="utf-8").splitlines()
    return {_norm(line.strip()) for line in lines if line.strip() and not line.startswith("#")}


def _body_names(operation) -> set[str]:
    spec = operation.body
    if spec is None:
        return set()
    variants = list(spec.variants.values()) if isinstance(spec, OneOf) else [spec]
    return {name for variant in variants if isinstance(variant, Field) and variant.properties for name in variant.properties}


# ---------------------------------------------------------------------------
# 登记表本身
# ---------------------------------------------------------------------------
def test_no_catch_all_route(operations):
    """每个接口都是一条确切的地址：参数占满一整段，没有通配符，没有跨段的东西。"""
    for operation in operations:
        assert operation.path.startswith("/v1/") and "*" not in operation.path, operation.path
        for segment in operation.path.split("/")[1:]:
            rest = re.sub(r"\{[A-Za-z_][A-Za-z0-9_]*\}(?::[A-Za-z][A-Za-z0-9-]*)?", "", segment)
            assert "{" not in rest and "}" not in rest, (operation.path, segment)
        compile_path(operation.path)


def test_each_operation_is_reached_by_its_own_address(operations):
    """把参数填上样例值后，按方法和地址找到的正是这个接口；带动作的地址不会被同形的资源地址抢走。"""
    for operation in operations:
        sample = re.sub(r"\{[^}]+\}", "x1", operation.path)
        found, params = ROUTER.match(operation.method, sample)
        assert found is operation, (operation.method, operation.path, found.method, found.path)
        assert list(params) == operation.path_params


def test_every_operation_states_what_the_contract_needs(operations):
    """设计要求每条路由写明用途、分组、能力和响应形状。"""
    for operation in operations:
        assert operation.summary and operation.tags, operation.operation_id
        assert operation.capability is not None, f"{operation.operation_id} 没有声明能力"
        assert operation.response is not None, operation.operation_id
        assert OPERATION_ID.match(operation.operation_id), operation.operation_id


def test_error_codes_follow_one_spelling_and_are_registered(operations):
    for code in errors.all_codes():
        assert CODE.match(code), code
    for operation in operations:
        for name in operation.errors:
            assert errors.lookup(name) is not None, f"{operation.operation_id} 声明了未登记的错误码 {name}"


def test_side_effects_are_declared_honestly(operations):
    """读接口没有副作用；写接口声明副作用，带请求体的写接口必须声明请求体（路由已经强制 POST）。

    二进制上传路由以 ``binary_media_type`` 声明请求体，同样算数；其 bytes 内容
    由幂等摘要按 sha256+长度归一，不进入 JSON 序列化。
    """
    for operation in operations:
        if operation.method == "GET":
            assert not operation.side_effects, operation.operation_id
        elif operation.side_effects and operation.method != "DELETE":
            assert operation.body is not None or operation.binary_media_type, operation.operation_id


def test_workspace_scoped_responses_declare_the_workspace_they_answer_for(operations):
    """工作空间内的接口在 data 里回显实际生效的 workspace_id：响应声明为封闭对象时必须写上它。"""
    for operation in operations:
        response = operation.response
        if operation.scope == "workspace" and response.type == "object" and not response.additional:
            assert "workspace_id" in response.properties, operation.operation_id


def test_legacy_declarations_are_written_as_method_and_path(operations):
    for operation in operations:
        for route in operation.legacy:
            assert isinstance(route, str) and LEGACY_ROUTE.match(route), (operation.operation_id, route)


# ---------------------------------------------------------------------------
# 旧地址清单
# ---------------------------------------------------------------------------
def test_every_legacy_route_is_taken_over_or_retired(operations):
    """基线上的每一条旧接口都有归宿：被某个 /v1 接口接手，或者登记为退役并写明原因；两者不能同时成立。"""
    taken = {_norm(route) for operation in operations for route in operation.legacy}
    gone = {_norm(route) for route in retired.RETIRED_LEGACY_ROUTES}
    inventory = _inventory()
    assert gone <= inventory, sorted(gone - inventory)
    assert not taken & gone, sorted(taken & gone)
    assert taken == inventory - gone, (
        "还没有归宿的旧地址", sorted(inventory - gone - taken), "清单里没有的旧地址", sorted(taken - inventory)
    )


def test_retired_routes_state_a_reason():
    for route, reason in retired.RETIRED_LEGACY_ROUTES.items():
        assert LEGACY_ROUTE.match(route) and reason.strip(), route


# ---------------------------------------------------------------------------
# 导出的契约文件
# ---------------------------------------------------------------------------
def test_contract_files_are_current():
    """仓库里的 OpenAPI 和映射表必须正好是从登记导出的那一份（改了接口要重新运行导出脚本）。"""
    spec = importlib.util.spec_from_file_location("edke_contract", REPO / "scripts" / "dataswarm" / "edke_contract.py")
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)
    openapi_text, mapping_text = script.build_documents()
    assert (CONTRACTS / "S_17_edke-v1.openapi.json").read_text(encoding="utf-8") == openapi_text
    assert (CONTRACTS / "S_17_edke-v1-legacy-mapping.md").read_text(encoding="utf-8") == mapping_text


def test_document_lists_every_registered_operation_and_nothing_else(operations, document):
    listed = {(method.upper(), path) for path, item in document["paths"].items() for method in item}
    assert listed == {(operation.method, operation.path) for operation in operations}


def test_document_states_security_capability_scope_and_idempotency(operations, document):
    for operation in operations:
        item = document["paths"][operation.path][operation.method.lower()]
        assert item["x-capability"] == operation.capability
        assert item["x-scope"] == operation.scope
        expected = "required" if operation.method == "POST" and operation.side_effects else "none"
        assert item["x-idempotency"] == expected, operation.operation_id
        if operation.security == "instance":
            assert item["security"] == [{"instanceToken": []}], operation.operation_id
        else:
            # 个人版本机调用不带凭据：第二个空对象表示「也可以不携带授权」
            assert item["security"] == [{"executionGrant": []}, {}], operation.operation_id


def test_document_lists_the_errors_each_operation_can_return(operations, document):
    codes = {entry["code"] for group in document["components"]["schemas"]["ErrorEnvelope"]["x-error-codes"].values()
             for entry in group}
    assert codes == set(errors.all_codes())
    for operation in operations:
        responses = document["paths"][operation.path][operation.method.lower()]["responses"]
        for name in operation.errors:
            assert str(errors.lookup(name).status) in responses, (operation.operation_id, name)
        assert str(operation.success_status) in responses
        for status in operation.also_returns:
            assert str(status) in responses, (operation.operation_id, status)


def test_errors_of_one_shape_are_not_forgotten(operations, document):
    """凡是某一类接口都可能返回的错误，由声明推导出来写进文档，不靠手工登记。"""
    for operation in operations:
        statuses = set(document["paths"][operation.path][operation.method.lower()]["responses"])
        expected = {str(errors.ACCESS_DENIED.status)}
        if operation.scope == "workspace":
            expected.add(str(errors.WORKSPACE_NOT_FOUND.status))
        if operation.method in {"POST", "PUT", "PATCH"}:
            expected |= {str(code.status) for code in (errors.PAYLOAD_TOO_LARGE, errors.INVALID_JSON)}
        if operation.method == "POST" and operation.side_effects:
            expected |= {str(code.status) for code in (errors.IDEMPOTENCY_KEY_REQUIRED, errors.IDEMPOTENCY_CONFLICT)}
        if operation.security == "instance":
            expected.add(str(errors.AUTHENTICATION_FAILED.status))
        assert expected <= statuses, operation.operation_id


# ---------------------------------------------------------------------------
# dwcli 的路由表
# ---------------------------------------------------------------------------
def _dwcli_paths() -> list[tuple[str, str, str]]:
    rows = []
    for group, actions in dwcli.ROUTES.items():
        for action, route in actions.items():
            for path in {route["path"], route.get("metadata_path"), route.get("workspace_path")} - {None}:
                rows.append((f"{group} {action}", route["method"], path))
    rows.append(("analysis runtime start", "POST", "/v1/workspaces/{workspace_id}/analyses"))
    rows.append(("analysis runtime status", "GET", "/v1/workspaces/{workspace_id}/analyses/{analysis_id}"))
    analysis = "/v1/workspaces/{workspace_id}/analyses/{analysis_id}"
    for action, tail in dwcli._ANALYSIS_ACTIONS.items():
        rows.append((f"analysis runtime {action}", "POST", f"{analysis}:{tail}"))
    return rows


def test_every_dwcli_command_targets_a_registered_operation(operations):
    """命令行写死的地址必须和登记逐字一致（含参数名）：地址或参数名改了而命令行没跟上时，技能脚本会静默失败。"""
    registered = {(operation.method, operation.path): operation for operation in operations}
    missing = [row for row in _dwcli_paths() if (row[1], row[2]) not in registered]
    assert not missing, missing


def test_dwcli_parameters_are_the_ones_the_operation_accepts(operations):
    """命令行发出的查询参数和请求体字段都在接口的声明之内：多出来的会被接口按 422 拒绝。"""
    registered = {(operation.method, operation.path): operation for operation in operations}
    for group, actions in dwcli.ROUTES.items():
        for action, route in actions.items():
            paths = {route["path"], route.get("metadata_path")} - {None}
            for path in paths:
                operation = registered[(route["method"], path)]
                query = set(route.get("query", ())) | set(route.get("fixed", ()))
                if route.get("listed"):
                    query |= {"page_size", "page_token"}
                assert query <= set(operation.query), (group, action, sorted(query - set(operation.query)))
                assert set(route.get("ints", ())) <= query | set(route.get("body", ())), (group, action)
            # 请求体字段只对默认地址核对：`--role metadata` 改走的地址不接受的字段由接口自己拒绝（422）
            body = set(route.get("body", ()))
            declared = _body_names(registered[(route["method"], route["path"])])
            assert not body or body <= declared, (group, action, sorted(body - declared))


def test_dwcli_lists_are_cursor_paged_operations(operations):
    """命令行自动翻页并读 items：只有真正的列表接口才能这样标记。"""
    registered = {(operation.method, operation.path): operation for operation in operations}
    for group, actions in dwcli.ROUTES.items():
        for action, route in actions.items():
            if route.get("listed"):
                assert registered[(route["method"], route["path"])].listed, (group, action)


# ---------------------------------------------------------------------------
# G2 的退出证明：旧地址不再提供，产品代码里也不再调用
# ---------------------------------------------------------------------------
#: 旧地址的三个前缀：数据域接口、巡检接口、宿主内部的分析会话接口
OLD_ADDRESS = re.compile(r"/api/dataagent|/api/inspection|/internal/analysis/session")
#: 旧地址只允许出现在这些地方，每一处都只是「说明」而不是调用
OLD_ADDRESS_ALLOWED = {
    # 接口登记里的 legacy：写明这个 /v1 接口取代了哪个旧地址
    "dataswarm/knowledge/service/v1/domains/",
    # 明确退役的旧地址清单
    "dataswarm/knowledge/service/v1/retired.py",
    # 进程入口的说明文字：旧地址已下线
    "dataswarm/knowledge/service/__main__.py",
    # 运行态对齐脚本：主动探测旧地址已下线（应为 404），不是调用
    "scripts/dev/verify-running-app.sh",
}
PRODUCT_CODE = {".py", ".ts", ".tsx", ".js", ".mjs", ".json", ".sh"}


def test_no_old_address_is_registered(operations):
    """基线清单里的每一条旧地址、宿主内部的分析会话地址，都不再登记：按方法和地址找不到接口。"""
    assert all(operation.path.startswith("/v1/") for operation in operations)
    old_routes = [line.strip() for line in INVENTORY.read_text(encoding="utf-8").splitlines()
                  if line.strip() and not line.startswith("#")]
    old_routes.append("POST /internal/analysis/session")
    assert len(old_routes) > 100  # 基线清单读全了，不是空文件
    for route in old_routes:
        method, _, path = route.partition(" ")
        with pytest.raises(ApiError) as refused:
            ROUTER.match(method, PLACEHOLDER.sub("x1", path))
        assert refused.value.code == errors.NOT_FOUND.code, route


def test_old_addresses_are_gone_from_product_code():
    """产品代码、命令行和技能（脚本与 SKILL.md）里不再出现旧地址，接口登记和退役清单里的说明除外。"""
    offenders = []
    for root in (REPO / "dataswarm", REPO / "packages", REPO / "scripts"):
        for path in root.rglob("*"):
            if path.suffix not in PRODUCT_CODE | {".md"} or not path.is_file():
                continue
            if "node_modules" in path.parts or path.suffix == ".md" and "skills" not in path.parts:
                continue
            name = path.relative_to(REPO).as_posix()
            if any(name.startswith(allowed) for allowed in OLD_ADDRESS_ALLOWED):
                continue
            for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
                if OLD_ADDRESS.search(line):
                    offenders.append(f"{name}:{number}")
    assert not offenders, offenders


def test_host_frontend_no_longer_calls_old_addresses():
    """宿主前端（基座补丁维护的工作空间 store 与知识抽取设置）也只调用 `/v1`。"""
    host = REPO / "jiuwenswarm" / "channels" / "web" / "frontend" / "src"
    if not host.is_dir():
        pytest.skip("基座目录未恢复；在恢复后的工作区里运行这条检查")
    # dataEngineUrl.ts 是地址路由表不是调用方：旧前缀留在转发名单里，
    # 只为让未迁移页面拿到引擎的明确 404 而不是打到 web 入口
    router = host / "utils" / "dataEngineUrl.ts"
    offenders = []
    for path in host.rglob("*"):
        if path.suffix not in {".ts", ".tsx", ".js", ".jsx"} or not path.is_file() or path == router:
            continue
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
            if OLD_ADDRESS.search(line):
                offenders.append(f"{path.relative_to(REPO).as_posix()}:{number}")
    assert not offenders, offenders


def test_creating_a_resource_answers_201(operations):
    """新建资源的接口（``create*``）成功时回答 201；转后台执行的回答 202；其余成功回答 200 或 201（导入）。"""
    for operation in operations:
        expected = {201} if operation.operation_id.startswith("create") else {200, 201, 202}
        assert operation.success_status in expected, f"{operation.operation_id} answers {operation.success_status}"
        if operation.success_status == 202:
            # 受理之后转后台执行：有的接口当场执行完会改用 200
            assert 200 in operation.also_returns or operation.also_returns == (), operation.operation_id
