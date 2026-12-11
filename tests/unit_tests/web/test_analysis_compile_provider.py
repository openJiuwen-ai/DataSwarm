# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""analysis/compile_provider.py + execute 编译产物通道 单测（G1 Provider 接线）。

- compile_request：无选定指标走 llm_path、pending 过滤 probe_first、
  异常分流（跨表/维度越界/授权/未发布）、covered 全量响应（权威标注）
- execute 编译通道：追溯记录验证通过 → G1/authoritative；模板不符/记录缺失 →
  guard 拒绝；撤销复验对编译产物照常生效
"""

from __future__ import annotations

from types import SimpleNamespace
import json

import pytest

from dataswarm.knowledge.engine.analysis import compile_provider, execute
from dataswarm.knowledge.engine.metrics.errors import MetricNotFound, PermissionDenied, QueryPlanError, ReleaseNotFound
from dataswarm.knowledge.engine.semantic.model import ColumnMeta, DatabaseMeta, DataSourceMeta, MetadataSnapshot, TableMeta


@pytest.fixture()
def env(monkeypatch):
    from dataswarm.knowledge.engine.common import workspace_context as wctx
    from dataswarm.knowledge.engine.sql import service as sql_service
    from dataswarm.knowledge.engine.datasource import store as ds_store
    from dataswarm.knowledge.engine.metrics import store as metric_store

    monkeypatch.setattr(wctx, "current_workspace", lambda: SimpleNamespace(
        workspace_id="ws-test", business_db_ref="mysql://db:3306/shop"))
    monkeypatch.setattr(wctx, "resolve", lambda *args, **kwargs: wctx.current_workspace())
    monkeypatch.setattr(ds_store, "list_sources_readonly", lambda **kwargs: [
        {"source_id": "src", "workspace_id": "ws-test", "source_type": "mysql",
         "db_ref": "mysql://db:3306/shop", "config": {"database": "shop"}, "enabled": True}])
    monkeypatch.setattr(wctx, "validate_ref_in_workspace", lambda ws, role, ref: ref)

    orders = TableMeta(
        "src",
        "mysql",
        "shop",
        "orders",
        columns=[
            ColumnMeta("src", "mysql", "shop", "orders", "region", data_type="varchar", ordinal=1, comment="销售区域"),
            ColumnMeta("src", "mysql", "shop", "orders", "created_at", data_type="datetime", ordinal=2),
        ],
    )
    snapshot = MetadataSnapshot(
        "snapshot:src:run-1",
        "run-1",
        DataSourceMeta("src", "mysql", "mysql://db:3306/shop"),
        [DatabaseMeta("src", "mysql", "shop")],
        [orders],
    )
    from dataswarm.knowledge.engine.metrics import semantic_link

    monkeypatch.setattr(
        semantic_link,
        "current_snapshots",
        lambda warnings: ([SimpleNamespace(source_id="src", snapshot_id="snap-1")], {"src": snapshot}),
    )

    monkeypatch.setattr(
        ds_store,
        "find_source",
        lambda source_id, workspace_id=None: {
            "source_id": source_id,
            "source_type": "mysql",
            "db_ref": "mysql://db:3306/shop",
            "enabled": True,
        },
    )

    # 撤销复验（guard 1）：published 链路全绿
    monkeypatch.setattr(
        metric_store,
        "get_def_by_key",
        lambda ws, key: SimpleNamespace(current_revision_id="rev-gmv-1", status="published"),
    )
    monkeypatch.setattr(
        metric_store,
        "get_active_release",
        lambda ws: SimpleNamespace(release_id="rel-1", status="published", revision_ids=("rev-gmv-1",)),
    )
    monkeypatch.setattr(
        metric_store,
        "get_revision",
        lambda rid: SimpleNamespace(revision_id=rid, status="published", metric_id="met-1"),
    )
    monkeypatch.setattr(metric_store, "get_def", lambda mid: metric_store.get_def_by_key("ws-test", "gmv"))
    monkeypatch.setattr(
        metric_store, "list_bindings", lambda rid: [SimpleNamespace(datasource_ref="mysql://db:3306/shop")]
    )
    compile_records: dict[str, dict] = {}
    monkeypatch.setattr(metric_store, "get_query", lambda qid: compile_records.get(qid))

    executed: list[dict] = []
    monkeypatch.setattr(
        sql_service,
        "run_sql",
        lambda db_ref, sql, limit=100, workspace_id=None, role="business", source_id=None: (
            executed.append({"sql": sql, "limit": limit})
            or {
                "ok": True,
                "rows": [{"region": "华东", "gmv": 100}],
                "columns": ["region", "gmv"],
                "truncated": False,
                "row_count": 1,
                "elapsed_ms": 5,
                "db_ref": "mysql://db:3306/shop",
            }
        ),
    )
    return SimpleNamespace(executed=executed, records=compile_records)


def _component(**overrides) -> dict:
    base = {
        "component_id": "c1",
        "source_id": "src",
        "text": "8月各区域GMV",
        "selected_metrics": ["gmv"],
        "dimensions": ["region"],
        "time": {"dimension": "created_at", "start": "2026-08-01", "end_exclusive": "2026-09-01", "grain": "month"},
        "filters": [],
        "depends_on": [],
        "output": "",
    }
    base.update(overrides)
    return base


def _fake_answer() -> SimpleNamespace:
    compiled = SimpleNamespace(
        sql=(
            "SELECT region, SUM(amount_cny) AS gmv FROM orders "
            "WHERE (created_at >= ?) AND (created_at < ?) GROUP BY region"
        ),
        params=("2026-08-01", "2026-09-01"),
        dialect="mysql",
        db_type="mysql",
        datasource_ref="mysql://db:3306/shop",
        revision_ids=("rev-gmv-1",),
        release_id="rel-1",
        metric_keys=("gmv",),
        group_by=("region",),
        grain="month",
        time_column="created_at",
        limit=200,
    )
    return SimpleNamespace(
        compiled=compiled,
        sql_executable=(
            "SELECT region, SUM(amount_cny) AS gmv FROM orders "
            "WHERE (created_at >= '2026-08-01') "
            "AND (created_at < '2026-09-01') GROUP BY region"
        ),
        authoritative=True,
        query_id="q-compile-1",
        warnings=(),
    )


# ==========================================================================
# compile_request
# ==========================================================================


def test_compile_no_selected_metric_routes_llm_path(env, monkeypatch):
    monkeypatch.setattr(compile_provider.metric_service, "compile_only", lambda *a, **k: pytest.fail("不应触达编译"))
    result = compile_provider.compile_request({"component": _component(selected_metrics=[])})
    assert result == {
        "covered": False,
        "action": "llm_path",
        "reason": "no_selected_metric",
        "detail": "无选定指标——走 LLM 生成路径（探索成分）",
    }


def test_compile_pending_filter_requires_probe_first(env):
    result = compile_provider.compile_request(
        {"component": _component(filters=[{"field": "region", "op": "=", "value": "?", "status": "pending"}])}
    )
    assert result["covered"] is False
    assert result["action"] == "probe_first"
    assert result["reason"] == "pending_filter_value"
    assert "region" in result["detail"]


def test_compile_cross_table_classified(env, monkeypatch):
    monkeypatch.setattr(
        compile_provider.metric_service,
        "compile_only",
        lambda *a, **k: (_ for _ in ()).throw(
            QueryPlanError(
                "多指标查询必须共用同一绑定表，实际引用了 2 张: orders, products（跨表口径请用衍生指标表达）"
            )
        ),
    )
    result = compile_provider.compile_request({"component": _component()})
    assert result["covered"] is False
    assert result["action"] == "fix_plan"
    assert result["reason"] == "cross_table"


def test_compile_dimension_violation_classified(env, monkeypatch):
    monkeypatch.setattr(
        compile_provider.metric_service,
        "compile_only",
        lambda *a, **k: (_ for _ in ()).throw(
            QueryPlanError("维度 category 不在指标 gmv 的允许维度内（允许: region）")
        ),
    )
    result = compile_provider.compile_request({"component": _component()})
    assert result["reason"] == "dimension_not_allowed"
    assert result["action"] == "fix_plan"


def test_compile_not_authorized_is_blocked(env, monkeypatch):
    monkeypatch.setattr(
        compile_provider.metric_service,
        "compile_only",
        lambda *a, **k: (_ for _ in ()).throw(PermissionDenied("数据源不在工作空间内")),
    )
    result = compile_provider.compile_request({"component": _component()})
    assert result["reason"] == "not_authorized"
    assert result["action"] == "blocked"


def test_compile_metric_not_in_release(env, monkeypatch):
    monkeypatch.setattr(
        compile_provider.metric_service,
        "compile_only",
        lambda *a, **k: (_ for _ in ()).throw(MetricNotFound("指标 gmv 不在 release rel-1 内")),
    )
    result = compile_provider.compile_request({"component": _component()})
    assert result["reason"] == "metric_not_in_release"
    assert result["action"] == "fix_plan"


def test_compile_no_active_release(env, monkeypatch):
    monkeypatch.setattr(
        compile_provider.metric_service,
        "compile_only",
        lambda *a, **k: (_ for _ in ()).throw(ReleaseNotFound("无发布批次")),
    )
    result = compile_provider.compile_request({"component": _component()})
    assert result["reason"] == "no_active_release"


def test_compile_invalid_time_is_plan_violation(env):
    result = compile_provider.compile_request(
        {"component": _component(time={"start": "2026-08-01", "end_exclusive": "2026-09-01"})}
    )
    assert result["covered"] is False
    assert result["reason"] == "plan_violation"
    assert result["action"] == "fix_plan"


def test_compile_covered_returns_authoritative_product(env, monkeypatch):
    captured: dict = {}

    def fake_compile_only(spec, ws, *, session_id="", question="", source_id=""):
        captured["spec"] = spec
        captured["ws"] = ws
        captured["question"] = question
        return _fake_answer()

    monkeypatch.setattr(compile_provider.metric_service, "compile_only", fake_compile_only)
    result = compile_provider.compile_request({"analysis_id": "a-1", "component": _component()})
    assert result["covered"] is True
    assert result["action"] == "use_sql"
    # 成分规格 → QuerySpec 映射
    assert captured["spec"].metrics == ("gmv",)
    assert captured["spec"].group_by == ("region",)
    assert captured["spec"].time.grain == "month"
    assert captured["ws"] == "ws-test"
    assert captured["question"] == "8月各区域GMV"
    # 权威产物全量字段
    assert result["sql"] == _fake_answer().sql_executable
    assert result["sql_template"].count("?") == 2
    assert result["params"] == ["2026-08-01", "2026-09-01"]
    assert result["query_id"] == "q-compile-1"
    assert result["selected"] == [{"metric_key": "gmv"}]
    assert result["grounding_level"] == "G1"
    assert result["authoritative"] is True
    assert result["query_semantics_verified"] is True
    assert result["non_authoritative_reasons"] == []


def test_compile_requires_component_object(env):
    with pytest.raises(ValueError, match="component"):
        compile_provider.compile_request({})


# ==========================================================================
# execute · 编译产物通道
# ==========================================================================


def _compile_body(**overrides) -> dict:
    base = {
        "component_id": "c1",
        "compile_query_id": "q-1",
        "sql_template": "SELECT region FROM orders WHERE (created_at >= ?)",
        "params": ["2026-08-01"],
        "selected": [{"metric_key": "gmv"}],
        "source_id": "src",
        "db_ref": "mysql://db:3306/shop",
    }
    base.update(overrides)
    return base


def _record(env, **overrides) -> dict:
    from dataswarm.knowledge.engine.knowledge.lifecycle import source_key

    base = {
        "workspace_id": "ws-test",
        "authoritative": 1,
        "generated_sql": "SELECT region FROM orders WHERE (created_at >= ?)",
        "release_id": "rel-1",
        "sql_params_json": '["2026-08-01"]',
        "validation_json": json.dumps(
            {"compile_identity": {"source_key": source_key("mysql://db:3306/shop"), "revision_ids": ["rev-gmv-1"]}}
        ),
    }
    base.update(overrides)
    env.records["q-1"] = base
    return base


@pytest.mark.parametrize("params", [[], ["2026-08-01"], [30]])
def test_legacy_compile_requires_recompile_without_guessing_identity(env, params):
    _record(env, sql_params_json=json.dumps([str(value) for value in params]), validation_json="{}")
    result = execute.execute_request(_compile_body(params=params))
    assert result["ok"] is False
    assert "旧编译记录缺少完整身份" in result["guard"][0]["detail"]
    assert "compile" in result["retry_hint"]
    assert env.executed == []


def test_execute_compiled_channel_marks_authoritative(env):
    _record(env)
    result = execute.execute_request(_compile_body())
    assert result["ok"] is True
    assert result["grounding_level"] == "G1"
    assert result["authoritative"] is True
    assert result["query_semantics_verified"] is True
    assert result["definition_grounded"] is True
    assert result["non_authoritative_reasons"] == []
    # 服务端按模板+params 重导出（字面量内联），不信任客户端可执行文本
    assert "'2026-08-01'" in env.executed[0]["sql"]


def test_execute_compiled_template_mismatch_blocked(env):
    _record(env, generated_sql="SELECT other FROM orders")
    result = execute.execute_request(_compile_body())
    assert result["ok"] is False
    assert result["error"] == "guard_blocked"
    assert env.executed == []
    guard = next(g for g in result["guard"] if g["name"] == "compile_record")
    assert guard["status"] == "fail"


def test_execute_compiled_unknown_record_blocked(env):
    result = execute.execute_request(_compile_body())  # 未登记 q-1
    assert result["ok"] is False
    guard = next(g for g in result["guard"] if g["name"] == "compile_record")
    assert guard["status"] == "fail"


def test_execute_compiled_workspace_mismatch_blocked(env):
    _record(env, workspace_id="ws-other")
    result = execute.execute_request(_compile_body())
    assert result["ok"] is False
    assert env.executed == []


def test_execute_compiled_record_blocks_missing_metric_before_execution(env, monkeypatch):
    from dataswarm.knowledge.engine.metrics import store as metric_store

    _record(env)
    monkeypatch.setattr(metric_store, "get_def_by_key", lambda ws, key: None)
    result = execute.execute_request(_compile_body())
    assert result["ok"] is False
    guard = next(g for g in result["guard"] if g["name"] == "compile_record")
    assert guard["status"] == "fail"


def test_compiled_channel_still_checks_selected_revocation_after_identity(env, monkeypatch):
    from dataswarm.knowledge.engine.metrics import store as metrics

    _record(env)
    monkeypatch.setattr(metrics, "published_revision_of", lambda *_: None)
    result = execute.execute_request(_compile_body())
    assert not result["ok"]
    assert result["guard"][0]["name"] == "revocation"
    assert env.executed == []


def test_execute_compiled_channel_requires_pair(env):
    with pytest.raises(ValueError, match="成对提供"):
        execute.execute_request(_compile_body(sql_template=""))


@pytest.mark.parametrize(
    "change", ["params", "omitted_selected_revoked", "source", "release", "revision", "binding", "legacy"]
)
def test_compile_identity_rejects_drift(env, monkeypatch, change):
    from dataswarm.knowledge.engine.metrics import store as metrics

    record = _record(env)
    body = _compile_body()
    if change == "params":
        body["params"] = ["2026-09-01"]
    elif change == "omitted_selected_revoked":
        body.pop("selected")
        monkeypatch.setattr(metrics, "get_def", lambda mid: None)
    elif change == "source":
        body["db_ref"] = "mysql://other:3306/shop"
    elif change == "release":
        record["release_id"] = "old-release"
    elif change == "revision":
        monkeypatch.setattr(metrics, "get_revision", lambda rid: None)
    elif change == "binding":
        monkeypatch.setattr(
            metrics, "list_bindings", lambda rid: [SimpleNamespace(datasource_ref="mysql://other:3306/shop")]
        )
    else:
        record.pop("validation_json")
    result = execute.execute_request(body)
    assert not result["ok"]
    assert env.executed == []


def test_valid_compile_uses_server_revision_when_selected_omitted(env):
    _record(env)
    assert execute.execute_request(_compile_body(selected=[]))["authoritative"] is True


def test_derived_compile_uses_dependency_physical_binding(env, monkeypatch):
    from dataswarm.knowledge.engine.metrics import store as metrics

    record = _record(env)
    validation = json.loads(record["validation_json"])
    validation["compile_identity"]["revision_ids"].append("dependency")
    record["validation_json"] = json.dumps(validation)
    monkeypatch.setattr(
        metrics,
        "get_active_release",
        lambda ws: SimpleNamespace(release_id="rel-1", status="published", revision_ids=("rev-gmv-1", "dependency")),
    )
    monkeypatch.setattr(
        metrics, "get_revision", lambda rid: SimpleNamespace(revision_id=rid, metric_id=rid, status="published")
    )
    monkeypatch.setattr(metrics, "get_def", lambda mid: SimpleNamespace(current_revision_id=mid, status="active"))
    monkeypatch.setattr(
        metrics,
        "list_bindings",
        lambda rid: [] if rid == "rev-gmv-1" else [SimpleNamespace(datasource_ref="mysql://db:3306/shop")],
    )
    assert execute.execute_request(_compile_body())["authoritative"] is True
