# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""指标主通路端到端：Ossie 导入 → 确认映射 → 发布投影 → 编译 → 校验 → 执行 → 追溯。

全链路在 tmp_path 内完成（``e2e`` fixture 见 conftest）：元库/业务库都是临时
sqlite，图存储是临时目录。不打网络、不读真实 config、不碰本机 ``~/.jiuwenswarm``。

期望值来自上游方案 ``verify_examples.py`` 已核实的夹具：

    east  → gmv 400, paid_order_count 2, aov 200
    north → gmv 0,   paid_order_count 0, aov None   (分母为 0 → NULL)
    west  → gmv 200, paid_order_count 1, aov 200
"""

from __future__ import annotations

import pytest

from dataswarm.knowledge.engine.metrics import service, versioning
from dataswarm.knowledge.engine.metrics.model import QuerySpec, TimeRange

WORKSPACE = "demo"


def _import_and_publish(e2e, *, confirm: bool = True) -> dict:
    """导入 Ossie 样例 →（可选）确认 ratio 角色 → 发布 → 模拟语义采集。"""
    from tests.unit_tests.web.conftest import OSSIE_EXAMPLE, write_published_snapshot

    imported = versioning.import_ossie(
        OSSIE_EXAMPLE.read_text(encoding="utf-8"),
        WORKSPACE,
        target_db_type="sqlite",
        datasource_resolver=lambda alias: e2e["business_ref"] if alias == "biz_sales" else None,
    )
    assert imported["created"] is True
    assert len(imported["revisions"]) == 3

    if confirm:
        # 找到 aov 的 numerator/denominator 候选并确认
        from dataswarm.knowledge.engine.metrics import store

        for revision_id in _all_revisions():
            for mapping in store.list_concept_maps(revision_id, status="candidate"):
                if mapping.relation_type in ("numerator", "denominator"):
                    versioning.confirm_mapping(mapping.mapping_id, confirmed_by="tester")

    revision_ids = _all_revisions()
    write_published_snapshot(e2e)
    release = versioning.publish_release(
        WORKSPACE, revision_ids, graph_adapter=e2e["graph_adapter"], label="首次发布", published_by="tester"
    )
    return {"imported": imported, "release": release, "revision_ids": revision_ids}


def _all_revisions() -> list[str]:
    from dataswarm.knowledge.engine.metrics import store

    out: list[str] = []
    for metric in store.list_defs(WORKSPACE):
        out.extend(r.revision_id for r in store.list_revisions(metric.metric_id))
    return out


_AOV_SPEC = QuerySpec(
    metrics=("commerce.aov",),
    group_by=("orders.region",),
    time=TimeRange(
        dimension="orders.paid_at",
        start="2026-08-01",
        end_exclusive="2026-09-01",
    ),
)


# ==========================================================================
# 用例
# ==========================================================================
def test_e2e_publish_then_query_aov(e2e):
    """全链路主通路：发布后查 8 月各地区支付客单价，得三行期望值。"""
    published = _import_and_publish(e2e, confirm=True)
    assert published["release"].status == "published"

    result = service.query(_AOV_SPEC, WORKSPACE, question="8 月各地区支付客单价", source_id="biz_sales")
    assert result.path == "compiler"
    assert result.authoritative is True

    by_region = {row["region"]: row for row in result.rows}
    assert set(by_region) == {"east", "north", "west"}
    assert float(by_region["east"]["commerce_aov"]) == 200.0
    assert by_region["north"]["commerce_aov"] is None, "分母为 0 时必须返回 NULL 而不是除零报错"
    assert float(by_region["west"]["commerce_aov"]) == 200.0
    assert result.row_count == 3


def test_metric_query_requires_explicit_source(e2e, monkeypatch):
    from dataswarm.knowledge.engine.metrics.errors import PermissionDenied
    from dataswarm.knowledge.engine.datasource import access

    _import_and_publish(e2e, confirm=True)
    monkeypatch.setattr(access, "_read", lambda *args: pytest.fail("business source connected without source_id"))
    with pytest.raises(PermissionDenied):
        service.query(_AOV_SPEC, WORKSPACE)
    with pytest.raises(PermissionDenied):
        service.compile_only(_AOV_SPEC, WORKSPACE)


def test_published_metric_topn_sorts_before_limit_and_rejects_foreign_fields(e2e):
    _import_and_publish(e2e, confirm=True)
    from dataswarm.knowledge.engine.metrics.errors import QueryPlanError

    spec = QuerySpec(metrics=("commerce.gmv",), group_by=("orders.region",),
                     order_by=(("commerce.gmv", "desc"),), top_n=1, time=_AOV_SPEC.time)
    result = service.query(spec, WORKSPACE, source_id="biz_sales")
    assert result.authoritative and len(result.rows) == 1
    assert result.rows[0]["region"] == "east"
    assert float(result.rows[0]["commerce_gmv"]) == 400
    with pytest.raises(QueryPlanError):
        service.query(QuerySpec(metrics=("commerce.gmv",), order_by=(("unselected; DROP", "desc"),), top_n=1), WORKSPACE, source_id="biz_sales")


def test_e2e_atomic_metrics_match_upstream_fixture(e2e):
    """原子指标 gmv / paid_order_count 与上游 verify_examples.py 的期望值一致。"""
    _import_and_publish(e2e, confirm=True)
    from dataswarm.knowledge.engine.metrics.model import QuerySpec as QS, TimeRange as TR

    spec = QS(
        metrics=("commerce.gmv", "commerce.paid_order_count"),
        group_by=("orders.region",),
        time=TR(dimension="orders.paid_at", start="2026-08-01", end_exclusive="2026-09-01"),
    )
    result = service.query(spec, WORKSPACE, source_id="biz_sales")
    by_region = {row["region"]: row for row in result.rows}
    assert float(by_region["east"]["commerce_gmv"]) == 400.0
    assert int(by_region["east"]["commerce_paid_order_count"]) == 2
    assert float(by_region["west"]["commerce_gmv"]) == 200.0
    assert int(by_region["west"]["commerce_paid_order_count"]) == 1
    assert float(by_region["north"]["commerce_gmv"]) == 0.0
    assert int(by_region["north"]["commerce_paid_order_count"]) == 0


def test_e2e_grain_uses_strftime_not_date_trunc(e2e):
    """SQLite 侧时间粒度必须走 strftime——sqlglot 转译的 DATE_TRUNC 在 SQLite 上不存在。"""
    _import_and_publish(e2e, confirm=True)
    from dataswarm.knowledge.engine.metrics.model import QuerySpec as QS, TimeRange as TR

    spec = QS(
        metrics=("commerce.gmv",),
        group_by=("orders.region",),
        time=TR(dimension="orders.paid_at", start="2026-08-01", end_exclusive="2026-09-01", grain="month"),
    )
    result = service.query(spec, WORKSPACE, source_id="biz_sales")
    assert "DATE_TRUNC" not in result.compiled.sql.upper()
    # sqlglot 输出会把函数名规范成大写
    assert "STRFTIME" in result.compiled.sql.upper()
    assert all(row["time_bucket"] == "2026-08" for row in result.rows)


def test_e2e_sql_is_readonly_and_parameterized(e2e):
    """产物必须单条只读且时间参数走占位符，不拼字面量。"""
    _import_and_publish(e2e, confirm=True)
    result = service.query(_AOV_SPEC, WORKSPACE, source_id="biz_sales")
    sql = result.compiled.sql
    assert sql.lstrip().upper().startswith("SELECT")
    assert ";" not in sql.rstrip(";")
    assert "'2026-08-01'" not in sql, "时间边界必须参数化，不得拼进 SQL 文本"
    assert tuple(result.compiled.params) == ("2026-08-01", "2026-09-01")


def test_e2e_semantic_context_retrievable_after_publish(e2e):
    """发布后语义上下文可检索：分子/分母/时间字段/维度与方案示例一致。

    时间字段/维度经 binding.column_map 物理化（深集成后不再跨图解析），
    与 api_v2 /context 端点同口径（build_semantic_context）。
    """
    published = _import_and_publish(e2e, confirm=True)
    from dataswarm.knowledge.engine.metrics import semantic_link

    ctx = semantic_link.build_semantic_context(WORKSPACE, "commerce.aov", published["release"])
    assert ctx.numerator == "commerce.gmv"
    assert ctx.denominator == "commerce.paid_order_count"
    assert ctx.time_field == "orders.paid_at"
    assert ctx.group_by_fields == ["orders.region"]
    assert ctx.unit == "CNY/order"


def test_e2e_query_log_written(e2e):
    """成功查询必须落追溯：SQL、参数、release、path、行数、校验记录。"""
    import json

    from dataswarm.knowledge.engine.metrics import store

    _import_and_publish(e2e, confirm=True)
    service.query(_AOV_SPEC, WORKSPACE, session_id="sess-1", question="8 月客单价", source_id="biz_sales")

    logs = store.list_queries(WORKSPACE)
    assert len(logs) >= 1
    latest = logs[0]
    assert latest["path"] == "compiler"
    assert latest["executed"] == 1
    assert latest["row_count"] == 3
    assert latest["release_id"]
    assert latest["generated_sql"] and latest["generated_sql"].upper().startswith("SELECT")
    assert latest["session_id"] == "sess-1"
    validation = json.loads(latest["validation_json"])
    from dataswarm.knowledge.engine.knowledge.lifecycle import source_key

    assert validation["compile_identity"]["source_key"] == source_key(e2e["business_ref"])
    assert validation["compile_identity"]["revision_ids"]
    assert json.loads(latest["sql_params_json"]) == ["2026-08-01", "2026-09-01"]
    assert [c["name"] for c in validation["checks"]] == ["read_only", "object_scope", "caliber"]
    # E3 统一方言：steps 条目 {name, status, detail}（扩展键 tables/columns/warnings 允许）
    assert all(c["status"] == "pass" for c in validation["checks"])


def test_numeric_filters_compile_log_http_roundtrip_and_execute(e2e, monkeypatch):
    import json
    from dataclasses import replace
    from dataswarm.knowledge.engine.metrics import store
    from dataswarm.knowledge.engine.metrics.model import QueryFilter
    from dataswarm.knowledge.engine.analysis.execute import execute_request
    from dataswarm.knowledge.engine.common import workspace_context

    monkeypatch.setattr(workspace_context, "resolve", lambda *_: workspace_context.current_workspace())
    _import_and_publish(e2e, confirm=True)
    # Numeric filters must survive the actual compiler, storage and JSON transport.
    # The fixture's allowed region dimension is used solely to exercise parameter
    # typing; both compile and execute still enforce the real published binding.
    spec = replace(_AOV_SPEC, filters=(QueryFilter("orders.region", ">", 0.15), QueryFilter("orders.region", "<", 30)))
    answer = service.compile_only(spec, WORKSPACE, source_id="biz_sales")
    logged = store.get_query(answer.query_id)
    params = json.loads(logged["sql_params_json"])
    assert params[:2] == [0.15, 30]
    assert isinstance(params[0], float) and isinstance(params[1], int)
    body = json.loads(
        json.dumps(
            {
                "compile_query_id": answer.query_id,
                "sql_template": answer.compiled.sql,
                "params": list(answer.compiled.params),
                "source_id": "biz_sales",
                "db_ref": e2e["business_ref"],
            }
        )
    )
    result = execute_request(body)
    assert result["ok"], result
    assert result["authoritative"]
    tampered = {**body, "params": ["0.15", *body["params"][1:]]}
    rejected = execute_request(tampered)
    assert not rejected["ok"]
    assert "参数" in rejected["guard"][0]["detail"]


def test_e2e_failure_also_logged(e2e):
    """校验失败的查询也必须落追溯（error_code/error_message）。"""
    from dataswarm.knowledge.engine.metrics import store
    from dataswarm.knowledge.engine.metrics.errors import QueryPlanError

    _import_and_publish(e2e, confirm=True)
    bad = QuerySpec(
        metrics=("commerce.aov",),
        group_by=("orders.nonexistent_dim",),
        time=TimeRange(dimension="orders.paid_at", start="2026-08-01", end_exclusive="2026-09-01"),
    )
    with pytest.raises(QueryPlanError):
        service.query(bad, WORKSPACE, source_id="biz_sales")

    logs = store.list_queries(WORKSPACE)
    assert logs, "失败查询也必须写追溯"
    assert logs[0]["error_code"] == "QUERY_PLAN_INVALID"
    assert logs[0]["executed"] == 0
    assert "nonexistent_dim" in logs[0]["error_message"]


def test_e2e_dimension_out_of_scope_rejected(e2e):
    """维度越界（不在 allowed_dimensions）必须被拒，不静默执行。"""
    _import_and_publish(e2e, confirm=True)
    from dataswarm.knowledge.engine.metrics.errors import QueryPlanError

    spec = QuerySpec(
        metrics=("commerce.gmv",),
        group_by=("orders.order_id",),
        time=TimeRange(dimension="orders.paid_at", start="2026-08-01", end_exclusive="2026-09-01"),
    )
    with pytest.raises(QueryPlanError) as excinfo:
        service.query(spec, WORKSPACE, source_id="biz_sales")
    assert "orders.order_id" in excinfo.value.detail


def test_e2e_bare_dimension_resolved_to_qualified(e2e):
    """裸列名与限定名指同一维度，不应因写法差异被拒（T-10 回归）。

    schema 召回面对外给裸列名（``region``），指标口径以限定名声明允许维度
    （``orders.region``）——字面比对会把合法维度判越界，逼调用方多跑一轮自愈。
    """
    _import_and_publish(e2e, confirm=True)

    spec = QuerySpec(
        metrics=("commerce.gmv",),
        group_by=("region",),
        time=TimeRange(dimension="orders.paid_at", start="2026-08-01", end_exclusive="2026-09-01"),
    )
    result = service.query(spec, WORKSPACE, source_id="biz_sales")

    assert result.compiled.group_by == ("orders.region",)
    assert result.rows, "裸名维度应能编译并执行出结果"
    regions = {next(v for k, v in row.items() if k.lower().endswith("region")) for row in result.rows}
    assert regions == {"east", "north", "west"}


def test_resolve_dimension_is_table_insensitive_but_never_guesses():
    """归一化只做唯一后缀匹配；歧义/无关一律返回 None（绝不猜）。"""
    from dataswarm.knowledge.engine.metrics.model import resolve_dimension

    assert resolve_dimension("customer_state", ("orders.customer_state",)) == "orders.customer_state"
    assert resolve_dimension("orders.customer_state", ("orders.customer_state",)) == "orders.customer_state"
    # 歧义：两表同列名 → 不猜
    assert resolve_dimension("state", ("orders.state", "customers.state")) is None
    # 无关 / 空
    assert resolve_dimension("nonexistent_dim", ("orders.region",)) is None
    assert resolve_dimension("", ("orders.region",)) is None


def test_e2e_no_release_means_unqueryable(e2e):
    """没有已发布批次时查询必须显式报错——不能静默查未发布口径。"""
    from dataswarm.knowledge.engine.metrics.errors import ReleaseNotFound

    with pytest.raises(ReleaseNotFound):
        service.query(_AOV_SPEC, WORKSPACE, source_id="biz_sales")


def test_e2e_reimport_is_idempotent(e2e):
    """同一 Ossie 文件二次导入不产生新修订（definition_hash 幂等）。"""
    from tests.unit_tests.web.conftest import OSSIE_EXAMPLE
    from dataswarm.knowledge.engine.metrics import store

    _import_and_publish(e2e, confirm=True)
    before = sorted(
        r.revision_id for r in [rev for m in store.list_defs(WORKSPACE) for rev in store.list_revisions(m.metric_id)]
    )
    again = versioning.import_ossie(
        OSSIE_EXAMPLE.read_text(encoding="utf-8"),
        WORKSPACE,
        target_db_type="sqlite",
        datasource_resolver=lambda alias: e2e["business_ref"],
    )
    assert again["created"] is False
    after = sorted(
        r.revision_id for r in [rev for m in store.list_defs(WORKSPACE) for rev in store.list_revisions(m.metric_id)]
    )
    assert after == before


def test_e2e_second_release_keeps_first_queryable(e2e):
    """发第二个 release 后：新 release 生效，旧 release 的历史查询记录仍可回查。"""
    from dataswarm.knowledge.engine.metrics import store

    first = _import_and_publish(e2e, confirm=True)
    first_release_id = first["release"].release_id
    service.query(_AOV_SPEC, WORKSPACE, source_id="biz_sales")  # 在 release-1 下产生历史查询

    second = versioning.publish_release(
        WORKSPACE, first["revision_ids"], graph_adapter=e2e["graph_adapter"], label="重发布", published_by="tester"
    )
    assert second.release_id != first_release_id

    # active 指向新 release；旧 release 仍在追溯里
    result = service.query(_AOV_SPEC, WORKSPACE, source_id="biz_sales")
    assert result.compiled.release_id == second.release_id
    logs = store.list_queries(WORKSPACE)
    assert any(log["release_id"] == first_release_id for log in logs)
    # 投影状态走元数据库 release 行（整 namespace 替换：图上只有当前生效指标，
    # 历史 release 不再按图并存——真相源是 dw_metric_* 表）
    assert store.get_release(first_release_id).projection_status == "published"
    assert store.get_release(second.release_id).projection_status == "published"
