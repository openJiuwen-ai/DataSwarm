# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""FTP/SFTP 暂存、治理查询和分析验收。

用法：verify_gates.py <ftp_port> <fixture_dir>。默认使用已有 FTP 测试服务；
batch12 通过同一脚本验证独立 SFTP 服务。五道分析题与共用 fixture 基准比较。
HDFS 服务行为由 batch11 单独验证。
"""
import os
import sys
import time
from pathlib import Path

FTP_PORT = int(sys.argv[1])
DATA = Path(sys.argv[2]).resolve()
PROTOCOL = os.environ.get("DATASOURCE_ACCEPTANCE_PROTOCOL", "ftp")
assert PROTOCOL in ("ftp", "sftp"), PROTOCOL
print(f"Transport under test: {PROTOCOL}")

from dataswarm.knowledge.engine.access.connectors.base import SourceDefinition, SqlQueryable, capabilities_of, get_engine, registered_engines  # noqa: E402
from dataswarm.knowledge.engine.access.connectors.errors import QueryValidationError  # noqa: E402
from dataswarm.knowledge.engine.access.connectors import paths as cpaths  # noqa: E402
from dataswarm.knowledge.engine.datasource import registry as R  # noqa: E402
from dataswarm.knowledge.engine.access import dialect_registry as dr  # noqa: E402

PASS, FAIL, SKIP = [], [], []

FTP_CONFIG = {
    "protocol": PROTOCOL,
    "host": "127.0.0.1",
    "port": FTP_PORT,
    "user": "dsuser",
    "password": "dspass",
    "path": "/*.csv",
    "format": "csv",
    "table_name": "fact_orders",
}
if PROTOCOL == "sftp":
    FTP_CONFIG.update(
        known_hosts=os.environ.get("SFTP_KNOWN_HOSTS", ""),
        host_key_sha256=os.environ.get("SFTP_HOST_KEY_SHA256", ""),
    )


def check(gate, name, fn):
    try:
        detail = fn()
        PASS.append((gate, name))
        print(f"  [OK]      {gate} {name}" + (f"  -- {detail}" if detail else ""))
    except Exception as exc:
        FAIL.append((gate, name, f"{type(exc).__name__}: {exc}"))
        print(f"  [FAIL]    {gate} {name}\n            {type(exc).__name__}: {exc}")


def blocked(gate, name, reason):
    SKIP.append((gate, name, reason))
    print(f"  [BLOCKED] {gate} {name}\n            {reason}")


def expect_raises(fn, exc_types, label):
    try:
        fn()
    except exc_types:
        return
    raise AssertionError(f"{label} 应当被拒绝，但通过了")


def clear_cache_for(source_id, remote_path):
    """仅清理指定源的暂存目录，确保首次拉取检查不受持久缓存影响。"""
    import shutil

    from dataswarm.knowledge.engine.access.connectors import staged_connector as sc

    target = sc._cache_dir_for(source_id, remote_path, FTP_CONFIG)
    shutil.rmtree(target, ignore_errors=True)


def connector_for(type_id, config, source_id="verify"):
    adapter = R.get_source_type(type_id)
    source = SourceDefinition(source_id, type_id, "verify", adapter.engine, dict(config))
    return get_engine(adapter.engine)(source)


def dataset_names(cat):
    if cat.get("datasets") is not None:
        return [d["name"] for d in cat["datasets"]]
    return [tb["name"] for s in cat.get("schemas", []) for tb in s["tables"]]


# ======================================================================
print("\n########## 门 A：接入 ##########")


def a_catalog_entry():
    entry = {t["type_id"]: t for t in R.list_source_types()}["ftp"]
    assert entry["available"] is True, entry
    assert entry["engine"] == "staged", entry
    assert entry["unavailable_reason"] == ""
    assert "staged" in registered_engines(), registered_engines()
    return f"ftp 可用，引擎=staged（已注册引擎 {registered_engines()}）"


def a_validate_rules():
    ftp = R.get_source_type("ftp")
    expect_raises(lambda: ftp.validate({}), ValueError, "空参数")
    expect_raises(lambda: ftp.validate({**FTP_CONFIG, "protocol": "scp"}),
                  ValueError, "不支持的协议")
    expect_raises(lambda: ftp.validate({**FTP_CONFIG, "format": "avro"}),
                  ValueError, "不支持的格式")
    expect_raises(lambda: ftp.validate({**FTP_CONFIG, "path": "/data/../../etc/*.csv"}),
                  ValueError, "path 含 ..")
    expect_raises(lambda: ftp.validate({**FTP_CONFIG, "user": ""}),
                  ValueError, "缺 user")
    ftp.validate(FTP_CONFIG)
    ftp.validate({**FTP_CONFIG, "protocol": "sftp", "port": 22})
    return "协议/格式/路径穿越/必填项四类非法输入均被拒"


def a_real_test_connection():
    ok = connector_for("ftp", FTP_CONFIG).test_connection()
    assert ok.get("ok") is True, f"真实 FTP 应连通: {ok}"
    bad_pw = connector_for("ftp", {**FTP_CONFIG, "password": "wrong"}).test_connection()
    assert bad_pw.get("ok") is False, f"错密码应失败: {bad_pw}"
    bad_path = connector_for("ftp", {**FTP_CONFIG, "path": "/nope/*.csv"}).test_connection()
    assert bad_path.get("ok") is False, f"不存在的远端路径应失败: {bad_path}"
    assert "dspass" not in str(bad_pw), "错误信息泄露了明文凭据"
    return f"真实 FTP 连通；错密码与错路径均失败（{ok['message']}）"


def a_secret_redaction():
    ftp = R.get_source_type("ftp")
    assert ftp.secret_keys() == {"password"}, ftp.secret_keys()
    pub = ftp.public_config(dict(FTP_CONFIG))
    assert pub["password"] == "", pub
    assert pub["user"] == "dsuser" and pub["host"] == "127.0.0.1"
    return "password 回显为空，非密文字段保留"


check("A1", "类型目录与引擎", a_catalog_entry)
check("A2", "参数校验（含路径穿越）", a_validate_rules)
check("A3", "真实 FTP 连通性三态", a_real_test_connection)
check("A4", "凭据脱敏回显", a_secret_redaction)

# ======================================================================
print("\n########## 门 B：建模与暂存 ##########")


def b_staging_fetches_real_files():
    clear_cache_for("stage-test", FTP_CONFIG["path"])
    conn = connector_for("ftp", FTP_CONFIG, source_id="stage-test")
    report = conn.stage()
    assert report["fetched"] >= 1, report
    assert report["files"], report
    local = Path(report["files"][0])
    assert local.is_file(), local
    remote_size = (DATA / "fact_orders.csv").stat().st_size
    assert local.stat().st_size == remote_size, (
        f"暂存文件大小与源不一致: {local.stat().st_size} != {remote_size}"
    )
    return f"经 FTP 取回 {len(report['files'])} 个文件，字节数与源一致（{remote_size:,}）"


def b_incremental_skips_unchanged():
    """文件指纹未变时，第二次暂存应跳过下载。"""
    clear_cache_for("incr-test", FTP_CONFIG["path"])
    conn = connector_for("ftp", FTP_CONFIG, source_id="incr-test")
    first = conn.stage()
    second = conn.stage()
    assert first["fetched"] >= 1, first
    assert second["fetched"] == 0, f"第二次仍在下载: {second}"
    assert second["skipped"] >= 1, second
    return (f"首次 fetched={first['fetched']}，"
            f"再次 fetched={second['fetched']}/skipped={second['skipped']}")


def b_cache_stays_in_controlled_root():
    conn = connector_for("ftp", FTP_CONFIG, source_id="root-test")
    report = conn.stage()
    root = cpaths.staged_cache_root()
    for item in report["files"]:
        resolved = Path(item).resolve()
        assert root in resolved.parents, f"缓存逃出受控根目录: {resolved} 不在 {root} 下"
    # 远端路径永远不会变成本地写入路径：缓存子目录是哈希
    cache_dir = Path(report["cache_dir"]).name
    assert len(cache_dir) == 16 and all(c in "0123456789abcdef" for c in cache_dir), cache_dir
    expect_raises(lambda: cpaths.resolve_staged_path(str(root.parent / "escape.csv")),
                  Exception, "缓存根目录外的路径")
    return f"缓存落在 {root} 下，子目录为 16 位哈希；根目录外路径被拒"


def b_catalog_and_schema():
    conn = connector_for("ftp", FTP_CONFIG)
    datasets = dataset_names(conn.catalog())
    assert datasets, "catalog 为空"
    sch = conn.schema(datasets[0])
    names = [c["name"] for c in sch["columns"]]
    for want in ("order_id", "order_date", "order_amt", "channel_name"):
        assert want in names, names
    # staged 元数据同样保留可空性、默认值与主键字段。
    assert "partition_key" in sch and "primary_key" in sch, sch.keys()
    return f"数据集 {datasets}，{len(names)} 列；schema 含 primary_key/partition_key"


def b_logical_type_归一():
    conn = connector_for("ftp", FTP_CONFIG)
    datasets = dataset_names(conn.catalog())
    cols = {c["name"]: c["type"] for c in conn.schema(datasets[0])["columns"]}
    # staged 源的方言归一到 duckdb
    assert dr.sqlglot_dialect("ftp") == "duckdb", dr.sqlglot_dialect("ftp")
    got = {n: dr.logical_type("ftp", t) for n, t in cols.items()}
    assert got["order_amt"] == dr.NUMERIC, (cols["order_amt"], got["order_amt"])
    assert got["channel_name"] == dr.TEXT, (cols["channel_name"], got["channel_name"])
    assert got["order_date"] == dr.TIME, (cols["order_date"], got["order_date"])
    return f"ftp 方言归一为 duckdb；order_amt({cols['order_amt']})->numeric 等正确"


check("B1", "真实 FTP 取文件", b_staging_fetches_real_files)
check("B2", "增量拉取跳过未变文件", b_incremental_skips_unchanged)
check("B3", "缓存受控且防穿越", b_cache_stays_in_controlled_root)
check("B4", "catalog / schema", b_catalog_and_schema)
check("B5", "逻辑类型归一", b_logical_type_归一)


def b_governance_path():
    """验证 db_connector 按源声明分发至 staged 引擎。

    ref 不携带凭据；本检查通过 FTP_USER/FTP_PASSWORD 或配置段补齐。
    """
    from dataswarm.knowledge.engine.access import db_connector as dbc

    ref = R.get_source_type("ftp").build_ref(FTP_CONFIG)
    spec = dbc.parse_db_ref(ref)
    assert spec["source_type"] == "ftp", spec
    assert spec["location"] == f"{PROTOCOL}://127.0.0.1:{FTP_PORT}/*.csv", spec

    names = dbc.tables(ref)["tables"]
    assert "fact_orders" in names, names
    cols = dbc.schema(ref, "fact_orders")["columns"]
    assert len(cols) == 7, cols
    by = {c["name"]: c for c in cols}
    assert set(by) >= {"order_id", "order_amt", "channel_name"}, list(by)
    return f"db_connector.tables={names}，schema 返回 {len(cols)} 列（凭据经 env 补齐）"


def b_knowledge_candidates_over_ftp():
    from dataswarm.knowledge.engine.knowledge import schema_candidates as sc
    from dataswarm.knowledge.engine.access import db_connector as dbc

    ref = R.get_source_type("ftp").build_ref(FTP_CONFIG)
    cols = dbc.schema(ref, "fact_orders")["columns"]
    hits = {}
    for col in cols:
        hit = sc._classify("fact_orders", col, "ftp")
        if hit:
            hits[col["name"]] = (hit["asset_type"], hit["rule"])
    assert hits["order_amt"] == ("metric", "quantity"), hits
    assert hits["channel_name"] == ("term", "dimension"), hits
    assert hits["order_date"] == ("term", "time"), hits
    return f"经 FTP 的真实列派生 {len(hits)} 条候选，覆盖三条规则"


check("B6", "治理通路 db_connector 打通", b_governance_path)
check("B7", "知识候选分类（经 FTP）", b_knowledge_candidates_over_ftp)
blocked("B8", "知识候选落库",
        "分类规则已验（B7），但写入 dw_business_knowledge 需元数据库；"
        "同前三批：默认元数据库为 doris 且本仓缺知识表 DDL。")

# ======================================================================
print("\n########## 门 C：数据分析跑通 ##########")

QUESTIONS = {
    "Q1 单指标总量": "SELECT ROUND(SUM(order_amt), 2) AS v FROM {t}",
    "Q2 分组TopN排序": (
        "SELECT region_id, ROUND(SUM(order_amt),2) AS v FROM {t} "
        "GROUP BY region_id ORDER BY v DESC, region_id LIMIT 3"
    ),
    "Q3 时间粒度月度": (
        "SELECT strftime(order_date, '%Y-%m') AS m, ROUND(SUM(order_amt),2) AS v "
        "FROM {t} WHERE order_date >= DATE '2026-01-01' "
        "GROUP BY m ORDER BY m LIMIT 3"
    ),
    "Q4 过滤+聚合": (
        "SELECT category_id, COUNT(*) AS c FROM {t} "
        "WHERE region_id <> 9 AND order_amt IS NOT NULL "
        "GROUP BY category_id ORDER BY category_id"
    ),
    "Q5 空值占比": (
        "SELECT ROUND(100.0 * SUM(CASE WHEN order_amt IS NULL THEN 1 ELSE 0 END) "
        "/ COUNT(*), 4) AS pct FROM {t}"
    ),
}

# 共用 fixture 的固定分析答案。
BASELINE = {
    "Q1 单指标总量": [["2318839.92"]],
    "Q2 分组TopN排序": [["4", "620606.75"], ["2", "620448.25"], ["3", "532051.48"]],
    "Q3 时间粒度月度": [["2026-01", "99018.5"], ["2026-02", "91174.23"],
                  ["2026-03", "97070.7"]],
    "Q4 过滤+聚合": [["1", "10651"], ["2", "12425"], ["3", "10650"], ["4", "12425"]],
    "Q5 空值占比": [["7.142"]],
}


def c_analysis_through_ftp():
    conn = connector_for("ftp", FTP_CONFIG)
    assert isinstance(conn, SqlQueryable), "staged 连接器不具备 sql 能力"
    table = dataset_names(conn.catalog())[0]
    answers = {}
    for label, tpl in QUESTIONS.items():
        rows = conn.query(tpl.format(t=f'"{table}"'), limit=10)["rows"]
        answers[label] = [[str(v) for v in row] for row in rows]
    for label, expected in BASELINE.items():
        assert answers[label] == expected, (
            f"{label} 与既有基准不一致:\n  基准={expected}\n  ftp={answers[label]}"
        )
    print("            经 FTP 取数后的答案（与前三批基准一致）：")
    for label, rows in BASELINE.items():
        print(f"              {label} = {rows[0] if len(rows) == 1 else rows}")
    return f"5 道题经真实 FTP → 暂存 → DuckDB 全部与基准逐值一致（表名 {table}）"


def c_parquet_over_ftp():
    """验证暂存传输保留 Parquet 字节，读取过程不依赖文本格式。"""
    conn = connector_for("ftp", {**FTP_CONFIG, "path": "/*.parquet",
                                 "format": "parquet"}, source_id="pq-ftp")
    table = dataset_names(conn.catalog())[0]
    rows = conn.query(
        QUESTIONS["Q1 单指标总量"].format(t=f'"{table}"'), limit=5)["rows"]
    got = [[str(v) for v in r] for r in rows]
    assert got == BASELINE["Q1 单指标总量"], got
    return "parquet 经 FTP 二进制传输后结果一致（传输层未改写字节）"


check("C1", "5 道分析题经 FTP 跑通", c_analysis_through_ftp)
check("C2", "parquet 经 FTP 二进制完整", c_parquet_over_ftp)

# ======================================================================
print("\n########## 门 D：护栏 ##########")


def d_write_rejected():
    conn = connector_for("ftp", FTP_CONFIG)
    table = dataset_names(conn.catalog())[0]
    for sql in (f'INSERT INTO "{table}" VALUES (1)',
                f'UPDATE "{table}" SET order_amt = 0',
                f'DELETE FROM "{table}"',
                f'DROP TABLE "{table}"',
                "CREATE TABLE evil AS SELECT 1",
                f"COPY \"{table}\" TO 'leak.csv'"):
        expect_raises(lambda s=sql: conn.query(s), QueryValidationError, sql[:26])
    return "6 类写/导出操作被拒（护栏复用 DuckDB 路径，未因暂存而绕过）"


def d_multi_statement_and_dialect():
    conn = connector_for("ftp", FTP_CONFIG)
    expect_raises(lambda: conn.query("SELECT 1; DROP TABLE t"),
                  QueryValidationError, "多语句")
    assert dr.sqlglot_dialect("ftp") == "duckdb"
    return "多语句被拒；方言为 duckdb"


def d_capability_and_truncation():
    conn = connector_for("ftp", FTP_CONFIG)
    assert capabilities_of(conn) == {"sql"}, capabilities_of(conn)
    table = dataset_names(conn.catalog())[0]
    res = conn.query(f'SELECT * FROM "{table}"', limit=10)
    assert len(res["rows"]) == 10 and res["truncated"] is True, res.get("truncated")
    return "能力={'sql'}（委托而非假装）；大结果截断置位"


def d_file_count_limit():
    """限制远端文件数，避免暂存写入量失控。"""
    from dataswarm.knowledge.engine.access.connectors import staged_connector as sc
    assert sc._MAX_FILES > 0
    conn = connector_for("ftp", {**FTP_CONFIG, "path": "/*"}, source_id="limit-test")
    original = sc._MAX_FILES
    sc._MAX_FILES = 1
    try:
        expect_raises(conn.stage, Exception, "超文件数上限")
    finally:
        sc._MAX_FILES = original
    return f"超过 _MAX_FILES（默认 {original}）时拒绝暂存"


def d_cache_quota_and_ttl():
    from dataswarm.knowledge.engine.access.connectors import staged_connector as sc
    root = cpaths.staged_cache_root()
    probe = root / "ttl_probe.csv"
    probe.write_text("x", encoding="utf-8")
    os.utime(probe, (time.time() - 10 * 24 * 3600, time.time() - 10 * 24 * 3600))
    report = sc._prune_cache()
    assert not probe.exists(), "超 TTL 的暂存文件未被清理"
    assert report["expired"] >= 1, report
    assert cpaths.staged_cache_quota_bytes() > 0
    assert cpaths.staged_cache_ttl_seconds() > 0
    return (f"超 TTL 文件被清理（expired={report['expired']}）；"
            f"配额={cpaths.staged_cache_quota_bytes() // 1024 // 1024} MiB")


check("D1", "写/导出操作被拒", d_write_rejected)
check("D2", "多语句与方言", d_multi_statement_and_dialect)
check("D3", "能力与截断", d_capability_and_truncation)
check("D4", "远端文件数上限", d_file_count_limit)
check("D5", "缓存配额与 TTL", d_cache_quota_and_ttl)

# ======================================================================
print("\n########## 门 E：保存配置后的治理通路 ##########")


def e_saved_config_without_environment_credentials():
    """Use a real isolated SQLite registry and fresh cache, not env credentials.

    This covers both FTP and batch12's SFTP. For SFTP the saved host identity
    trust setting must survive together with user/password; otherwise governance
    would reject the real server even though the source's own connector worked.
    """
    import tempfile
    from contextlib import ExitStack
    from unittest.mock import patch
    from dataswarm.knowledge.engine.datasource import store
    from dataswarm.knowledge.engine.access import db_connector as dbc

    repository = Path(__file__).resolve().parents[4]
    with tempfile.TemporaryDirectory(prefix=f"dataswarm-{PROTOCOL}-saved-source-") as directory:
        scratch = Path(directory)
        overrides = {
            "JIUWENSWARM_DATASOURCE_DB": str(scratch / "metadata.db"),
            "JIUWENSWARM_DEPLOY_SCHEMA_DIR": str(repository / "deploy" / "schema"),
            "JIUWENSWARM_STAGED_CACHE": str(scratch / "fresh-cache"),
        }
        with patch.dict(os.environ, overrides), ExitStack() as cleanup:
            # Returning a connection to SQLAlchemy's pool does not release its
            # Windows file handle. Dispose only this temporary metadata DB.
            meta_ref = store._resolve_db_ref()
            cleanup.callback(dbc._invalidate, meta_ref, False)
            cleanup.callback(dbc._invalidate, meta_ref, True)
            cleanup.callback(store._initialized_refs.discard, meta_ref)
            for key in list(os.environ):
                if key.startswith(("SFTP_", "FTP_")):
                    os.environ.pop(key)
            assert not any(key.startswith(("SFTP_", "FTP_")) for key in os.environ)
            ref = R.get_source_type("ftp").build_ref(FTP_CONFIG)
            source_id = f"acceptance-saved-{PROTOCOL}"
            store.insert_source(source_id, "ftp", "Saved transport acceptance", dict(FTP_CONFIG), ref)
            saved = store.get_source(source_id)
            assert saved is not None and saved["config"] == FTP_CONFIG
            names = dbc.tables(ref)["tables"]
            assert "fact_orders" in names, names
            columns = dbc.schema(ref, "fact_orders")["columns"]
            assert len(columns) == 7 and {c["name"] for c in columns} >= {"order_id", "order_amt"}
            result = dbc.query(ref, "SELECT COUNT(*), ROUND(SUM(order_amt),2) FROM fact_orders")
            count, total = result["rows"][0]
            assert count == 50000 and abs(float(total) - 2318839.92) < 0.0001, result["rows"]
            cache_files = list((scratch / "fresh-cache").rglob("fact_orders.csv"))
            assert cache_files, "治理查询没有通过新缓存真实拉取文件"
            return (f"临时 SQLite 保存 {PROTOCOL} 配置后清空全部 FTP_/SFTP_ 环境变量；"
                    f"治理 tables/schema/query 真实成功，50000 行，总额={total}")


check("E1", "保存配置后不依赖环境凭据", e_saved_config_without_environment_credentials)

# ======================================================================
print("\n########## hdfs ##########")
blocked("hdfs", "本批不覆盖（已移至第 11 批）",
        "本批写的时候认为 WebHDFS 需要多机 Hadoop 集群，故标为无法真验。"
        "**那个判断是错的**：伪分布式只是 NameNode + DataNode 两个 JVM 进程。"
        "hdfs 已在第 11 批真连 Hadoop 3.3.6 伪分布式并过完四道门，"
        "见 tests/acceptance/datasource/batch11/。本批只验 ftp，不重复验。")

# ======================================================================
print("\n" + "=" * 70)
print(f"通过 {len(PASS)} 项，失败 {len(FAIL)} 项，阻断 {len(SKIP)} 项")
if SKIP:
    print("\n阻断明细：")
    for skip_gate, skip_name, skip_reason in SKIP:
        print(f"  {skip_gate} {skip_name}\n    {skip_reason}")
if FAIL:
    print("\n失败明细：")
    for fail_gate, fail_name, fail_err in FAIL:
        print(f"  {fail_gate} {fail_name}\n    {fail_err}")
    sys.exit(1)
print(f"\n{PROTOCOL} 接入/建模/分析/护栏检查通过；知识候选落库仍未覆盖；hdfs 真连见第 11 批")
