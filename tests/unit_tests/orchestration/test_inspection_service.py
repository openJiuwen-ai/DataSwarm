# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""inspection_service 服务端化单测（方案 §4：persist/findings/fix persist + annotate 归一化）。

新功能档 TDD：本测试表达"服务端化后"的正确契约，跑前应为红（模块未建），
inspection_service.py 建成后转绿。覆盖：
  - persist_run：写 dw_inspection_runs/findings，含 annotate 归一化（UID 缺失行被 skip 计数）
  - query_findings：按 run_id + selector/keyword 检索
  - get_finding_detail：单条 finding
  - persist_fixes：写 dw_inspection_fixes（fix.py 的 _persist_fix_rows 上收）
  - 版本化 schema：body 带 schema_version
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from dataswarm.knowledge.engine.governance import inspection_service as svc


# --------------------------------------------------------------------------
# Fake db_connector：记录调用、返回可控结果
# --------------------------------------------------------------------------
class _FakeConn:
    def __init__(self):
        self.executed: list[tuple] = []  # (sql, params)
        self.commit_calls = 0
        self.rowcount = 0

    def cursor(self):
        return self

    def execute(self, sql, params=None):
        self.executed.append((sql, params))

    def executemany(self, sql, seq):
        self.executed.append((sql, list(seq)))

    def commit(self):
        self.commit_calls += 1

    def rollback(self):
        pass

    def close(self):
        pass


class _FakeConnector:
    def __init__(self):
        self._conn = _FakeConn()
        self.query_dict_result: list[dict] = []
        self.query_dict_calls: list[tuple] = []
        self.acquire_calls: list[tuple] = []
        self.schema_calls: list[tuple] = []  # (db_ref, table)
        self.schema_columns: list[str] = []  # 返回的列名（缺 llm_* 时触发 ALTER）
        self.execute_calls: list[tuple] = []  # (db_ref, sql) —— ensure_review_columns 的 ALTER

    def _acquire(self, db_ref, read_only=True):
        self.acquire_calls.append((db_ref, read_only))
        return self._conn, {"type": "sqlite", "path": ":memory:"}

    def schema(self, db_ref, table):
        self.schema_calls.append((db_ref, table))
        return {"columns": [{"name": n} for n in self.schema_columns]}

    def execute(self, db_ref, sql, params=None, commit=False):
        self.execute_calls.append((db_ref, sql))
        return {"rowcount": 0}

    def parse_db_ref(self, db_ref):
        # 测试用：sqlite:///test.db → {type, path}
        if "://" not in (db_ref or ""):
            return {"type": "sqlite", "path": db_ref or ""}
        scheme, rest = db_ref.split("://", 1)
        if scheme == "sqlite":
            rest = rest[1:] if len(rest) >= 3 and rest[0] == "/" and rest[2] == ":" else rest
            return {"type": "sqlite", "path": rest}
        return {"type": scheme, "host": "h", "port": 3306, "database": "d"}

    def _cursor(self, conn):
        return conn

    def _release(self, conn):
        pass

    def query_dict(self, db_ref, sql, params=None, limit=None):
        self.query_dict_calls.append((db_ref, sql, params, limit))
        return self.query_dict_result


@pytest.fixture
def patch_connector(monkeypatch):
    fake = _FakeConnector()
    monkeypatch.setattr(svc, "dc", fake)
    return fake


def _sample_result(tmp_path: Path) -> dict:
    """构造一个最小 run_pipeline result（含一个 schema finding 产物文件）。

    finding 已带 finding_uid（由 run_pipeline._normalize_artifact 标注，
    persist_run 只读已标注的 uid，不做 annotate）。
    """
    findings_file = tmp_path / "schema_findings.json"
    findings_file.write_text(json.dumps({
        "findings": [
            {"id": "NUL-001", "category": "NULL", "severity": "error",
             "finding_uid": "schema:NUL:t1:id:NUL-001:abcd1234",
             "finding_fingerprint": "fingerprint1",
             "object": {"table": "t1", "column": "id"},
             "summary": "col id nullable", "fix_hint": {"strategy": "NOT NULL"},
             "evidence": {"nulls": 5}, "detail": {"rows": 10}},
        ]
    }), encoding="utf-8")
    return {
        "meta": {"run_id": "run-2026", "run_at": "2026-08-31T10:00:00+08:00",
                 "db": "sqlite:///test.db", "session_id": "sess-1"},
        "status": "completed",
        "schema_findings": str(findings_file),
    }


# --------------------------------------------------------------------------
# persist_run
# --------------------------------------------------------------------------
def test_persist_run_writes_runs_and_findings(patch_connector, tmp_path):
    """persist_run 写 dw_inspection_runs（1 行）+ dw_inspection_findings（N 行）。"""
    result = _sample_result(tmp_path)
    out = svc.persist_run(result, meta_db_ref="sqlite:///meta.db")
    assert out["status"] == "ok"
    assert out["runs"] == 1
    assert out["findings"] == 1
    # 校验 SQL：runs 表 INSERT + findings 表 executemany
    sqls = [c[0] for c in patch_connector._conn.executed]
    assert any("dw_inspection_runs" in s for s in sqls)
    assert any("dw_inspection_findings" in s for s in sqls)


def test_persist_run_empty_run_id_fails_gracefully(patch_connector, tmp_path):
    """run_id 为空时返回 failed，不抛异常（巡检主流程无关性保证）。"""
    result = {"meta": {"run_id": ""}, "status": "completed"}
    out = svc.persist_run(result, meta_db_ref="sqlite:///meta.db")
    assert out["status"] == "failed"
    assert "run_id" in out["reason"]


def test_persist_run_uid_missing_skipped(patch_connector, tmp_path):
    """finding 缺 finding_uid 的行被跳过并计数（旧批次重放兼容）。"""
    findings_file = tmp_path / "schema_findings.json"
    findings_file.write_text(json.dumps({
        "findings": [
            {"id": "NUL-001", "category": "NULL", "object": {"table": "t1"},
             "finding_uid": "schema:NUL:t1:NUL-001:abc"},  # 有 uid
            {"id": "NUL-002", "category": "NULL", "object": {"table": "t2"}},  # 无 uid，跳过
        ]
    }), encoding="utf-8")
    result = {
        "meta": {"run_id": "run-x", "run_at": "2026-08-31", "db": "sqlite:///t.db"},
        "status": "completed", "schema_findings": str(findings_file),
    }
    out = svc.persist_run(result, meta_db_ref="sqlite:///meta.db")
    assert out["status"] == "ok"
    assert out["findings"] == 1  # 只有 1 条入库
    assert out["uid_missing_skipped"] == 1


# --------------------------------------------------------------------------
# query_findings
# --------------------------------------------------------------------------
def test_query_findings_by_run_id(patch_connector):
    patch_connector.query_dict_result = [
        {"finding_uid": "u1", "source_finding_id": "NUL-001", "dimension": "schema",
         "severity": "error", "summary": "x", "table": "t1", "column": "c",
         "fix_hint_strategy": "NOT NULL", "fix_hint_risk": "low"},
    ]
    out = svc.query_findings("sqlite:///meta.db", "run-2026")
    assert len(out) == 1
    assert out[0]["finding_uid"] == "u1"
    assert out[0]["object"]["table"] == "t1"
    # query_dict 被调用，传了 run_id 参数
    db_ref, sql, params, limit = patch_connector.query_dict_calls[0]
    assert params == ["run-2026"]


def test_query_findings_with_selector(patch_connector):
    """selector 可为完整 uid 或原始编号（兼容 NUL-001·abcd 短写）。"""
    svc.query_findings("sqlite:///meta.db", "run-2026", selector="NUL-001·abcd")
    db_ref, sql, params, limit = patch_connector.query_dict_calls[0]
    # selector 拆成 uid + 短写前缀两个参数
    assert "NUL-001·abcd" in params
    assert "NUL-001" in params


def test_query_findings_with_keyword(patch_connector):
    svc.query_findings("sqlite:///meta.db", "run-2026", keyword="nullable", limit=5)
    db_ref, sql, params, limit = patch_connector.query_dict_calls[0]
    # keyword 包成 LIKE 值，对 summary/table/column/category 各一次
    assert params.count("%nullable%") == 4
    assert limit == 5


# --------------------------------------------------------------------------
# get_finding_detail
# --------------------------------------------------------------------------
def test_get_finding_detail(patch_connector):
    patch_connector.query_dict_result = [
        {"finding_uid": "u1", "dimension": "schema", "summary": "x"},
    ]
    out = svc.get_finding_detail("sqlite:///meta.db", "run-2026", "u1")
    assert out is not None
    assert out["finding_uid"] == "u1"


def test_get_finding_detail_not_found(patch_connector):
    patch_connector.query_dict_result = []
    out = svc.get_finding_detail("sqlite:///meta.db", "run-2026", "missing")
    assert out is None


# --------------------------------------------------------------------------
# persist_fixes（fix.py 的 _persist_fix_rows 上收）
# --------------------------------------------------------------------------
def test_persist_fixes_writes_rows(patch_connector):
    """fix.py 的 _persist_fix_rows 上收到服务端，写 dw_inspection_fixes。"""
    rows = [
        ("run-2026", "plan-1", "exec-1", "item-1", "uid-1", "/p/plan.json",
         "/p/exec.json", "NOT NULL", "low", "ALTER TABLE t", None, "digest1",
         "applied", "2026-08-31", 0, "t", "c", None, None, None),
    ]
    out = svc.persist_fixes("sqlite:///meta.db", rows)
    assert out["status"] == "ok"
    assert out["submitted"] == 1
    sqls = [c[0] for c in patch_connector._conn.executed]
    assert any("dw_inspection_fixes" in s for s in sqls)


def test_persist_fixes_empty_rows(patch_connector):
    out = svc.persist_fixes("sqlite:///meta.db", [])
    assert out["status"] == "ok"
    assert out["submitted"] == 0


# --------------------------------------------------------------------------
# LLM 复核留痕两列（llm_verdict/llm_reason）
# --------------------------------------------------------------------------
def test_findings_sql_includes_llm_columns(patch_connector, tmp_path):
    """FINDINGS_SQL 含 llm_verdict/llm_reason/ai_summary（18 列 → 21 列）。"""
    result = _sample_result(tmp_path)
    # finding 带 llm 复核结果
    fpath = Path(result["schema_findings"])
    payload = json.loads(fpath.read_text(encoding="utf-8"))
    payload["findings"][0].update({"llm_verdict": "rejected", "llm_reason": "误报"})
    fpath.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    svc.persist_run(result, meta_db_ref="sqlite:///meta.db")
    findings_sql = next(c[0] for c in patch_connector._conn.executed
                        if "dw_inspection_findings" in c[0])
    assert "llm_verdict" in findings_sql and "llm_reason" in findings_sql
    # 行元组长度 21 且含 llm 两值（末位 ai_summary 未设置 → None）
    rows = next(c[1] for c in patch_connector._conn.executed
                if "dw_inspection_findings" in c[0])
    row = rows[0]
    assert len(row) == 21
    assert row[-3] == "rejected" and row[-2] == "误报"
    assert row[-1] is None


def test_parse_finding_row_includes_llm_keys():
    """_parse_finding_row 透出 llm_verdict/llm_reason（fix 链拿到为无害增量）。"""
    r = {"source_finding_id": "NAM-001", "finding_uid": "u1",
         "finding_fingerprint": "f1", "dimension": "schema",
         "severity": "info", "category": "naming", "table": "t1",
         "column": "c1", "task_id": "", "layer": "DWD", "summary": "s",
         "reported_at": "2026-08-31", "fix_hint_strategy": "rename_column",
         "fix_hint_risk": "high", "llm_verdict": "rejected", "llm_reason": "误报"}
    out = svc._parse_finding_row(r)
    assert out["llm_verdict"] == "rejected"
    assert out["llm_reason"] == "误报"


def test_ensure_review_columns_alter_when_missing(patch_connector):
    """列缺失 → 发 ALTER ADD COLUMN（sqlite 用 TEXT）。"""
    patch_connector.schema_columns = []  # 缺 llm_*
    svc.ensure_review_columns("sqlite:///meta.db")
    alters = [s for _, s in patch_connector.execute_calls
              if "ADD COLUMN" in s]
    assert len(alters) == 3
    assert "llm_verdict" in alters[0] and "TEXT" in alters[0]
    assert "llm_reason" in alters[1] and "TEXT" in alters[1]
    assert "ai_summary" in alters[2] and "TEXT" in alters[2]


def test_ensure_review_columns_noop_when_present(patch_connector):
    """列已存在 → no-op（不发 ALTER）。"""
    patch_connector.schema_columns = ["run_id", "finding_uid",
                                      "llm_verdict", "llm_reason", "ai_summary"]
    svc.ensure_review_columns("sqlite:///meta.db")
    alters = [s for _, s in patch_connector.execute_calls
              if "ADD COLUMN" in s]
    assert alters == []


# --------------------------------------------------------------------------
# ai_summary（AI 解读旁路增强字段，方案 inspection-llm-integration-plan §2.5）
# --------------------------------------------------------------------------
def test_persist_run_row_includes_ai_summary(patch_connector, tmp_path):
    """finding 带 ai_summary（ai_interpret 回写产物文件后）→ 随主 INSERT 落库。"""
    findings_file = tmp_path / "schema_findings.json"
    findings_file.write_text(json.dumps({
        "findings": [
            {"id": "NUL-001", "category": "NULL", "severity": "error",
             "finding_uid": "schema:NUL:t1:id:NUL-001:abcd1234",
             "object": {"table": "t1", "column": "id"},
             "summary": "col id nullable",
             "ai_summary": "业务键全空，影响主数据可信度"},
        ]
    }), encoding="utf-8")
    result = {
        "meta": {"run_id": "run-ai", "run_at": "2026-09-04T10:00:00+08:00",
                 "db": "sqlite:///test.db"},
        "status": "completed",
        "schema_findings": str(findings_file),
    }
    out = svc.persist_run(result, meta_db_ref="sqlite:///meta.db")
    assert out["status"] == "ok"
    findings_rows = [c for c in patch_connector._conn.executed
                     if "dw_inspection_findings" in c[0] and c[1]]
    row = list(findings_rows[0][1])[0]
    # FINDINGS_SQL 列序末尾即 ai_summary
    assert row[-1] == "业务键全空，影响主数据可信度"


def test_persist_run_ai_summary_defaults_none(patch_connector, tmp_path):
    """finding 不带 ai_summary（老批次/未开 --ai-report）→ 落库 NULL，向后兼容。"""
    result = _sample_result(tmp_path)
    out = svc.persist_run(result, meta_db_ref="sqlite:///meta.db")
    assert out["status"] == "ok"
    findings_rows = [c for c in patch_connector._conn.executed
                     if "dw_inspection_findings" in c[0] and c[1]]
    row = list(findings_rows[0][1])[0]
    assert row[-1] is None


def test_persist_run_run_level_ai_summary_in_summary_json(patch_connector, tmp_path):
    """run 级 ai_summary 随 *_summary 键收集进 summary_json（零额外落库逻辑）。"""
    result = _sample_result(tmp_path)
    result["ai_summary"] = "整体健康一般，优先修复空值。"
    out = svc.persist_run(result, meta_db_ref="sqlite:///meta.db")
    assert out["status"] == "ok"
    runs_rows = [c for c in patch_connector._conn.executed if "dw_inspection_runs" in c[0]]
    run_row = runs_rows[0][1]
    # 按列名取下标（列清单增删时不至于静默错位）
    summary_idx = svc.RUNS_COLUMNS.split(",").index("`summary_json`")
    summary_json = json.loads(run_row[summary_idx])
    assert summary_json["ai_summary"] == "整体健康一般，优先修复空值。"


def test_parse_finding_row_exposes_ai_summary():
    r = {"finding_uid": "u1", "ai_summary": "解读文本"}
    out = svc._parse_finding_row(r)
    assert out["ai_summary"] == "解读文本"


# --------------------------------------------------------------------------
# 起跑登记 / 批次列表 / 超时收敛（dw_inspection_runs 为状态真相源）
# --------------------------------------------------------------------------
@pytest.fixture(autouse=True)
def _clear_runs_columns_cache():
    """ensure_runs_columns 有进程内缓存，逐测试清空以免互相污染。"""
    svc._runs_columns_ensured.clear()
    yield
    svc._runs_columns_ensured.clear()


def _run_row(**overrides) -> dict:
    row = {"run_id": "run-1", "status": "success", "db_ref_alias": "doris://olist",
           "db_name": "olist", "started_at": "2026-09-17T10:00:00",
           "finished_at": "2026-09-17T10:05:00", "session_id": "s1",
           "workspace_id": "default", "artifact_dir": "/a",
           "summary_json": '{"status": "success", "errors": []}'}
    row.update(overrides)
    return row


def _runs_insert(patch_connector) -> tuple:
    rows = [c for c in patch_connector._conn.executed if "dw_inspection_runs" in c[0]]
    return rows[0]


def test_persist_run_start_row_running_upsert(patch_connector):
    """起跑登记：最小 payload（meta+status）落 running 行；sqlite 走 INSERT OR REPLACE。"""
    result = {"meta": {"run_id": "run-1", "db": "sqlite:///t.db",
                       "run_at": "2026-09-17T10:00:00", "session_id": "s1",
                       "workspace_id": "ws-a", "artifact_dir": "/a/runs/run-1"},
              "status": "running"}
    out = svc.persist_run(result, meta_db_ref="sqlite:///meta.db")
    assert out["status"] == "ok"
    sql, row = _runs_insert(patch_connector)
    assert sql.startswith("INSERT OR REPLACE INTO `dw_inspection_runs`")
    idx = svc.RUNS_COLUMNS.split(",").index
    assert row[idx("`status`")] == "running"
    assert row[idx("`workspace_id`")] == "ws-a"
    assert row[idx("`finished_at`")] == ""


def test_persist_run_doris_keeps_plain_insert(patch_connector):
    """doris UNIQUE KEY 裸 INSERT 即整行替换，不加方言动词。"""
    result = {"meta": {"run_id": "run-1", "db": "doris://olist", "run_at": "2026-09-17T10:00:00"},
              "status": "running"}
    svc.persist_run(result, meta_db_ref="doris://meta")
    assert _runs_insert(patch_connector)[0].startswith("INSERT INTO `dw_inspection_runs`")


def test_list_runs_maps_rows_to_manifest_shape(patch_connector):
    patch_connector.query_dict_result = [_run_row()]
    runs = svc.list_runs("sqlite:///meta.db", workspace_id="default")
    assert runs[0]["run_id"] == "run-1"
    assert runs[0]["status"] == "success"
    assert runs[0]["db"] == "doris://olist"
    assert runs[0]["session_id"] == "s1"
    assert runs[0]["errors"] == []
    # default 空间过滤需带上加列前的历史行（workspace_id 为 NULL）
    sql = patch_connector.query_dict_calls[-1][1]
    assert "`workspace_id`" in sql and "IS NULL" in sql


def test_list_runs_workspace_filter_is_exact_for_named_workspace(patch_connector):
    patch_connector.query_dict_result = [_run_row(workspace_id="ws-a")]
    svc.list_runs("sqlite:///meta.db", workspace_id="ws-a")
    sql, params = patch_connector.query_dict_calls[-1][1], patch_connector.query_dict_calls[-1][2]
    assert "IS NULL" not in sql
    assert params == ["ws-a"]


def test_list_runs_fresh_running_kept_running(patch_connector):
    """回归：正在跑的批次保持 running，且不就地改写 DB（此前被误判 failed 的 bug）。"""
    fresh = datetime.now().astimezone().isoformat(timespec="seconds")
    patch_connector.query_dict_result = [_run_row(status="running", finished_at=None,
                                                  started_at=fresh)]
    runs = svc.list_runs("sqlite:///meta.db", workspace_id="default")
    assert runs[0]["status"] == "running"
    assert not [c for c in patch_connector.execute_calls if "UPDATE" in c[1]]


def test_list_runs_stale_running_converged_to_failed(patch_connector):
    """running 超时 → 列表判 failed，并就地收敛 DB 行（无后台任务，读时兜底）。"""
    old = datetime.now().astimezone() - timedelta(seconds=7200)
    patch_connector.query_dict_result = [_run_row(status="running", finished_at=None,
                                                  started_at=old.isoformat(timespec="seconds"))]
    runs = svc.list_runs("sqlite:///meta.db", workspace_id="default", timeout_s=1800)
    assert runs[0]["status"] == "failed"
    assert runs[0]["finished_at"]
    assert any("超时" in e for e in runs[0]["errors"])
    updates = [c for c in patch_connector.execute_calls if "UPDATE" in c[1]]
    assert updates and "`status`='failed'" in updates[0][1]


def test_list_runs_stale_naive_timestamp_also_converged(patch_connector):
    """run_pipeline 写的 started_at 不带时区（naive 本地时间），超时判定同样成立。"""
    old_naive = (datetime.now() - timedelta(hours=3)).isoformat(timespec="seconds")
    patch_connector.query_dict_result = [_run_row(status="queued", finished_at=None,
                                                  started_at=old_naive)]
    runs = svc.list_runs("sqlite:///meta.db", workspace_id="default", timeout_s=1800)
    assert runs[0]["status"] == "failed"


def test_list_runs_unparsable_started_at_stays_running(patch_connector):
    """时间戳坏串不判超时（宁可不收敛也不误杀）。"""
    patch_connector.query_dict_result = [_run_row(status="running", finished_at=None,
                                                  started_at="not-a-timestamp")]
    runs = svc.list_runs("sqlite:///meta.db", workspace_id="default")
    assert runs[0]["status"] == "running"


def test_ensure_runs_columns_cached_per_meta_db(patch_connector):
    """列表轮询频繁，列探测结果进程内缓存（同元库只探一次）。"""
    assert svc.ensure_runs_columns("sqlite:///meta.db") is True
    probed = len(patch_connector.schema_calls)
    assert svc.ensure_runs_columns("sqlite:///meta.db") is True
    assert len(patch_connector.schema_calls) == probed
    svc.ensure_runs_columns("sqlite:///other.db")
    assert len(patch_connector.schema_calls) == probed + 1


def test_bind_session_updates_db_row(patch_connector):
    out = svc.bind_session("sqlite:///meta.db", "run-1", "sess-9")
    assert out["status"] == "ok"
    assert any("UPDATE `dw_inspection_runs` SET `session_id`" in c[1]
               for c in patch_connector.execute_calls)


def test_bind_session_rejects_empty_args(patch_connector):
    assert svc.bind_session("sqlite:///meta.db", "", "s")["status"] == "failed"
    assert svc.bind_session("sqlite:///meta.db", "r", "")["status"] == "failed"


def test_real_sqlite_running_then_final_replaces_row(monkeypatch, tmp_path):
    """真库集成：同 run_id 先 running 后终态 → 单行整行替换（主键不冲突、列序对齐）。

    用真 db_connector + 真 DDL 跑，fake connector 抓不到列数/列序与方言占位符/动词的错。
    """
    from dataswarm.knowledge.engine.access import db_connector as real_dc

    meta_ref = f"sqlite://{(tmp_path / 'meta.db').as_posix()}"
    ddl_dir = Path(__file__).resolve().parents[3] / "deploy" / "schema" / "ddl"
    for table in ("dw_inspection_runs", "dw_inspection_findings"):
        real_dc.execute(meta_ref,
                        (ddl_dir / f"{table}.ddl.sqlite.sql").read_text(encoding="utf-8"),
                        commit=True)
    monkeypatch.setattr(svc, "dc", real_dc)
    svc._runs_columns_ensured.clear()

    started_at = datetime.now().isoformat(timespec="seconds")  # run_pipeline 口径（naive 本地）
    findings_file = tmp_path / "schema_findings.json"
    findings_file.write_text(json.dumps({"findings": [
        {"id": "NUL-001", "category": "NULL", "severity": "error",
         "finding_uid": "schema:NUL:t1:abc", "object": {"table": "t1", "column": "id"},
         "summary": "col id nullable"}]}), encoding="utf-8")

    start = {"meta": {"run_id": "run-x", "db": "sqlite:///biz.db", "run_at": started_at,
                      "workspace_id": "default"},
             "status": "running"}
    assert svc.persist_run(start, meta_db_ref=meta_ref)["status"] == "ok"
    # 跑着的批次在列表里就是 running（本次 bug 的核心诉求）
    assert svc.list_runs(meta_ref, workspace_id="default")[0]["status"] == "running"

    final = {**start, "status": "success", "finished_at": started_at,
             "errors": ["none"], "schema_findings": str(findings_file)}
    assert svc.persist_run(final, meta_db_ref=meta_ref)["status"] == "ok"
    assert svc.persist_run(final, meta_db_ref=meta_ref)["status"] == "ok"  # 重放幂等

    runs = svc.list_runs(meta_ref, workspace_id="default")
    assert len(runs) == 1  # 整行替换，不是追加第二行
    assert runs[0]["status"] == "success"
    assert runs[0]["errors"] == ["none"]
    assert runs[0]["workspace_id"] == "default"
    # findings 也落了真库（含 ? 占位符路径）
    assert svc.query_findings(meta_ref, "run-x")[0]["finding_uid"] == "schema:NUL:t1:abc"


# --------------------------------------------------------------------------
# 写路径占位符方言（custom 工作空间元库是 sqlite，%s 会 near "%" syntax error）
# --------------------------------------------------------------------------
def test_persist_run_sqlite_placeholder_is_qmark(patch_connector, tmp_path):
    """sqlite 元库：runs/findings 的 INSERT 占位符必须是 ?（回归 2026-09-17 落库 500）。"""
    result = _sample_result(tmp_path)
    out = svc.persist_run(result, meta_db_ref="sqlite:///meta.db")
    assert out["status"] == "ok"
    for sql, _ in patch_connector._conn.executed:
        assert "%s" not in sql, sql
        assert sql.count("?") in (19, 21), sql


def test_persist_run_doris_placeholder_kept(patch_connector, tmp_path):
    """doris 元库：占位符保持 %s（pymysql 方言），动词不加 OR REPLACE（UNIQUE KEY 整行替换）。"""
    result = _sample_result(tmp_path)

    def _acquire(db_ref, read_only=True):
        return patch_connector._conn, {"type": "doris", "host": "h"}

    patch_connector._acquire = _acquire
    out = svc.persist_run(result, meta_db_ref="doris://meta")
    assert out["status"] == "ok"
    for sql, _ in patch_connector._conn.executed:
        assert "%s" in sql and "?" not in sql, sql


def test_persist_fixes_sqlite_placeholder_is_qmark(patch_connector):
    """sqlite 元库：fixes 的 INSERT 占位符必须是 ?。"""
    rows = [("run-x", "plan-1", "exec-1", "item-1", "uid-1", "/p", "/e",
             "NOT NULL", "low", "ALTER TABLE t", None, "d", "applied",
             "2026-09-17", 0, "t", "c", None, None, None)]
    out = svc.persist_fixes("sqlite:///meta.db", rows)
    assert out["status"] == "ok"
    sql, _ = patch_connector._conn.executed[0]
    assert "%s" not in sql and sql.count("?") == 20, sql


# --------------------------------------------------------------------------
# 时区策略统一 Phase 3：落库边界归一化（3.4）+ 混合格式排序（3.3）
# --------------------------------------------------------------------------
def test_persist_run_normalizes_naive_skill_timestamps(patch_connector, tmp_path):
    """skill 侧 naive run_at/finished_at 落库前补本地 offset（Phase 3.4，墙钟不变）。"""
    result = _sample_result(tmp_path)
    result["meta"]["run_at"] = "2026-08-31T10:00:00"    # naive（run_pipeline 口径）
    result["finished_at"] = "2026-08-31T10:05:30"      # naive
    out = svc.persist_run(result, meta_db_ref="sqlite:///meta.db")
    assert out["status"] == "ok"
    runs_inserts = [c for c in patch_connector._conn.executed
                    if "dw_inspection_runs" in c[0] and "ALTER" not in c[0]
                    and ("INSERT" in c[0] or "REPLACE" in c[0])]
    assert runs_inserts, "runs INSERT 未执行"
    row = runs_inserts[0][1]
    assert row[6] == "2026-08-31T10:00:00+08:00", row[6]
    assert row[7] == "2026-08-31T10:05:30+08:00", row[7]


def test_list_runs_sorts_by_parsed_moment_across_formats(patch_connector):
    """混合格式行（naive/+0800/+08:00/Z）按真实时刻倒序；坏串排末尾（Phase 3.3）。

    旧字符串排序下 `2026-10-26T20:00:00Z`（本地 27 日 04:00）会被当 26 日 20 点
    排最末——时刻排序修复该错位。
    """
    patch_connector.query_dict_result = [
        {"run_id": "r-new", "status": "completed", "started_at": "2026-10-27T12:00:00+08:00"},
        {"run_id": "r-old", "status": "completed", "started_at": "2026-10-26T23:59:59+0800"},
        {"run_id": "r-mid", "status": "completed", "started_at": "2026-10-27T04:00:00"},
        {"run_id": "r-utc", "status": "completed", "started_at": "2026-10-26T20:00:00Z"},
        {"run_id": "r-bad", "status": "completed", "started_at": "garbage"},
    ]
    out = svc.list_runs("sqlite:///meta.db")
    ids = [item["run_id"] for item in out]
    assert ids[0] == "r-new"
    # r-mid（naive=本地 04:00）与 r-utc（20:00Z=本地 04:00）同刻并列
    assert set(ids[1:3]) == {"r-mid", "r-utc"}
    # r-old 真实时刻早于 r-mid/r-utc；坏串排最末
    assert ids[3] == "r-old" and ids[4] == "r-bad"
