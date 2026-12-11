# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""WebHDFS 暂存、治理查询和分析验收。

用法：verify_gates.py <namenode_http_port> <fixture_dir> <hdfs_user>。
环境所有者须预置专用 /warehouse/orders/fact_orders.*，装载方式独立于产品读取器。
检查 OPEN 的 307 跳转、modificationTime 毫秒转换及 LISTSTATUS 目录过滤。
参考环境为 Hadoop 3.3.6 伪分布式集群；准备条件见上级 README.md。
"""
import os
import sys
import time
import urllib.parse
from pathlib import Path

PORT = int(sys.argv[1])
DATA = Path(sys.argv[2]).resolve()
USER = sys.argv[3] if len(sys.argv) > 3 else os.environ.get("USERNAME", "hdfs")
HDFS_DIR = "/warehouse/orders"

# 治理通路（db_connector）按 <PROTOCOL>_USER 补凭据，与 ftp 同纪律
os.environ.setdefault("WEBHDFS_USER", USER)

from dataswarm.knowledge.engine.access.connectors.base import SourceDefinition, SqlQueryable, capabilities_of, get_engine, registered_engines  # noqa: E402
from dataswarm.knowledge.engine.access.connectors.errors import QueryValidationError  # noqa: E402
from dataswarm.knowledge.engine.access.connectors import paths as cpaths  # noqa: E402
from dataswarm.knowledge.engine.datasource import registry as R  # noqa: E402
from dataswarm.knowledge.engine.access import db_connector as dbc  # noqa: E402
from dataswarm.knowledge.engine.access import dialect_registry as dr  # noqa: E402

PASS, FAIL, SKIP = [], [], []

HDFS_CONFIG = {
    "protocol": "webhdfs",
    "host": "127.0.0.1",
    "port": PORT,
    "user": USER,
    "password": "",
    "path": f"{HDFS_DIR}/*.csv",
    "format": "csv",
    "table_name": "fact_orders",
}

BASELINE = {
    "Q1 单指标总量": [["2318839.92"]],
    "Q2 分组TopN排序": [["4", "620606.75"], ["2", "620448.25"], ["3", "532051.48"]],
    "Q3 时间粒度月度": [["2026-01", "99018.5"], ["2026-02", "91174.23"],
                        ["2026-03", "97070.7"]],
    "Q4 过滤+聚合": [["1", "10651"], ["2", "12425"], ["3", "10650"], ["4", "12425"]],
    "Q5 空值占比": [["7.142"]],
}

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

    shutil.rmtree(sc._cache_dir_for(source_id, remote_path, HDFS_CONFIG), ignore_errors=True)


def connector_for(config=None, source_id="verify"):
    adapter = R.get_source_type("hdfs")
    source = SourceDefinition(
        source_id, "hdfs", "verify", adapter.engine, dict(config or HDFS_CONFIG)
    )
    return get_engine(adapter.engine)(source)


def fetcher_for(config=None):
    from dataswarm.knowledge.engine.access.connectors.staged_connector import _WebHdfsFetcher

    return _WebHdfsFetcher(dict(config or HDFS_CONFIG))


def dataset_names(cat):
    if cat.get("datasets") is not None:
        return [d["name"] for d in cat["datasets"]]
    return [tb["name"] for s in cat.get("schemas", []) for tb in s["tables"]]


# ======================================================================
print("\n########## 门 A：接入 ##########")


def a_catalog_entry():
    entry = {t["type_id"]: t for t in R.list_source_types()}["hdfs"]
    assert entry["available"] is True, entry
    assert entry["engine"] == "staged", entry
    assert entry["unavailable_reason"] == "", entry
    assert "staged" in registered_engines(), registered_engines()
    return f"hdfs 可用，引擎=staged（与 ftp 同引擎，未另造一套）"


def a_validate_rules():
    adapter = R.get_source_type("hdfs")
    expect_raises(lambda: adapter.validate({}), ValueError, "空参数")
    expect_raises(lambda: adapter.validate({**HDFS_CONFIG, "protocol": "hdfs"}),
                  ValueError, "protocol=hdfs（应为 webhdfs）")
    expect_raises(lambda: adapter.validate({**HDFS_CONFIG, "format": "avro"}),
                  ValueError, "不支持的格式")
    expect_raises(lambda: adapter.validate({**HDFS_CONFIG,
                                            "path": "/warehouse/../../etc/*.csv"}),
                  ValueError, "path 含 ..")
    expect_raises(lambda: adapter.validate({**HDFS_CONFIG, "user": ""}),
                  ValueError, "缺 user")
    adapter.validate(HDFS_CONFIG)
    return "协议/格式/路径穿越/必填项四类非法输入均被拒"


def a_real_test_connection():
    ok = connector_for().test_connection()
    assert ok.get("ok") is True, f"真实 WebHDFS 应连通: {ok}"
    bad_port = connector_for({**HDFS_CONFIG, "port": 9899}).test_connection()
    assert bad_port.get("ok") is False, f"错端口应失败: {bad_port}"
    bad_path = connector_for({**HDFS_CONFIG, "path": "/nope/*.csv"}).test_connection()
    assert bad_path.get("ok") is False, f"不存在的远端路径应失败: {bad_path}"
    return f"真实 WebHDFS 连通；错端口与错路径均失败（{ok['message']}）"


def a_secret_redaction():
    adapter = R.get_source_type("hdfs")
    assert adapter.secret_keys() == {"password"}, adapter.secret_keys()
    pub = adapter.public_config({**HDFS_CONFIG, "password": "kerberos-secret"})
    assert pub["password"] == "", pub
    assert pub["user"] == USER and pub["host"] == "127.0.0.1"
    return "password 回显为空，非密文字段保留"


check("A1", "类型目录与引擎", a_catalog_entry)
check("A2", "参数校验（含路径穿越）", a_validate_rules)
check("A3", "真实 WebHDFS 连通性三态", a_real_test_connection)
check("A4", "凭据脱敏回显", a_secret_redaction)

# ======================================================================
print("\n########## 门 B：建模与暂存 ##########")


def b_staging_fetches_real_files():
    clear_cache_for("stage-test", HDFS_CONFIG["path"])
    conn = connector_for(source_id="stage-test")
    report = conn.stage()
    assert report["fetched"] >= 1, report
    local = Path(report["files"][0])
    assert local.is_file(), local
    remote_size = (DATA / "fact_orders.csv").stat().st_size
    assert local.stat().st_size == remote_size, (
        f"暂存文件大小与源不一致: {local.stat().st_size} != {remote_size}"
    )
    return f"经 WebHDFS 取回 {len(report['files'])} 个文件，字节数与源一致（{remote_size:,}）"


def b_incremental_skips_unchanged():
    clear_cache_for("incr-test", HDFS_CONFIG["path"])
    conn = connector_for(source_id="incr-test")
    first = conn.stage()
    second = conn.stage()
    assert first["fetched"] >= 1, first
    assert second["fetched"] == 0, f"第二次仍在下载: {second}"
    assert second["skipped"] >= 1, second
    return (f"首次 fetched={first['fetched']}，"
            f"再次 fetched={second['fetched']}/skipped={second['skipped']}")


def b_307_redirect_is_real_and_followed():
    """先禁止自动跳转，确认 OPEN 返回指向 DataNode 端口的 307。

    随后验证产品 fetcher 跟随跳转并取回完整文件。
    """
    import requests

    url = f"http://127.0.0.1:{PORT}/webhdfs/v1{HDFS_DIR}/fact_orders.csv"
    params = {"op": "OPEN", "user.name": USER}
    raw = requests.get(url, params=params, allow_redirects=False, timeout=30)
    assert raw.status_code == 307, f"NameNode 未回 307，而是 {raw.status_code}"
    location = raw.headers.get("Location", "")
    assert location, f"307 没带 Location: {dict(raw.headers)}"
    dn_port = urllib.parse.urlparse(location).port
    assert dn_port and dn_port != PORT, f"Location 没指向 DataNode: {location}"

    # fetcher 跟随重定向后必须拿到完整字节（allow_redirects=True 的那条路）
    clear_cache_for("redirect-test", HDFS_CONFIG["path"])
    report = connector_for(source_id="redirect-test").stage()
    got = Path(report["files"][0]).stat().st_size
    want = (DATA / "fact_orders.csv").stat().st_size
    assert got == want, f"跟随重定向后字节不全: {got} != {want}"
    return (f"NameNode 回 307 → DataNode:{dn_port}；"
            f"fetcher 跟随后字节完整（{want:,}）")


def b_modification_time_unit_is_milliseconds():
    """modificationTime 从毫秒转换为秒，并检查绝对时间范围。

    增量指纹比较可能在单位始终错误时仍通过，因此单独验证时间单位。
    """
    files = fetcher_for().list_files(HDFS_CONFIG["path"])
    assert files, "LISTSTATUS 没返回文件"
    path, size, mtime = files[0]
    now = time.time()
    assert 0 < mtime < now + 86400, (
        f"mtime={mtime}（≈{time.strftime('%Y-%m-%d', time.gmtime(min(mtime, 2 ** 31)))}）"
        f" 不是秒——毫秒没除 1000？"
    )
    assert now - mtime < 30 * 86400, f"mtime={mtime} 太旧，不像刚上传的文件"
    assert size == (DATA / "fact_orders.csv").stat().st_size, size
    return (f"mtime={time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(mtime))}"
            f"（毫秒已正确换算）；size 与源一致")


def b_listing_skips_directories():
    """LISTSTATUS 会把子目录一并返回，必须按 type == FILE 过滤。"""
    parent = fetcher_for().list_files("/warehouse/*")
    assert parent == [], f"目录项被当成文件: {parent}"
    here = fetcher_for().list_files(f"{HDFS_DIR}/*")
    names = sorted(Path(p).name for p, _, _ in here)
    assert len(here) >= 3, here
    return f"上一级只含目录→返回空；{HDFS_DIR} 下 {len(here)} 个文件 {names}"


def b_cache_stays_in_controlled_root():
    report = connector_for(source_id="root-test").stage()
    root = cpaths.staged_cache_root()
    for item in report["files"]:
        resolved = Path(item).resolve()
        assert root in resolved.parents, f"缓存逃出受控根目录: {resolved}"
    cache_dir = Path(report["cache_dir"]).name
    assert len(cache_dir) == 16 and all(c in "0123456789abcdef" for c in cache_dir)
    return f"缓存落在 {root} 下，子目录为 16 位哈希"


def b_catalog_and_schema():
    conn = connector_for()
    datasets = dataset_names(conn.catalog())
    assert datasets, "catalog 为空"
    sch = conn.schema(datasets[0])
    names = [c["name"] for c in sch["columns"]]
    for want in ("order_id", "order_date", "order_amt", "channel_name"):
        assert want in names, names
    assert "partition_key" in sch and "primary_key" in sch, list(sch)
    assert dr.sqlglot_dialect("hdfs") == "duckdb", dr.sqlglot_dialect("hdfs")
    got = {n: dr.logical_type("hdfs", t)
           for n, t in ((c["name"], c["type"]) for c in sch["columns"])}
    assert got["order_amt"] == dr.NUMERIC, got["order_amt"]
    assert got["channel_name"] == dr.TEXT, got["channel_name"]
    assert got["order_date"] == dr.TIME, got["order_date"]
    return f"数据集 {datasets}，{len(names)} 列；方言归一 duckdb，逻辑类型正确"


def b_governance_path():
    """通路 B/C：治理 / 血缘 / 知识派生走 db_connector，不是 connectors。"""
    ref = R.get_source_type("hdfs").build_ref(HDFS_CONFIG)
    spec = dbc.parse_db_ref(ref)
    assert spec["source_type"] == "hdfs", spec
    assert spec["location"] == f"webhdfs://127.0.0.1:{PORT}{HDFS_CONFIG['path']}", spec

    names = dbc.tables(ref)["tables"]
    assert "fact_orders" in names, names
    cols = dbc.schema(ref, "fact_orders")["columns"]
    assert len(cols) == 7, cols
    by = {c["name"]: c for c in cols}
    assert set(by) >= {"order_id", "order_amt", "channel_name"}, list(by)

    # WebHDFS 默认端口为 9870，不继承 FTP 的默认端口。
    no_port = {**spec, "location": f"webhdfs://127.0.0.1{HDFS_CONFIG['path']}"}
    assert dbc._staged_config_from_location(no_port)["port"] == 9870
    return (f"db_connector.tables={names}，schema {len(cols)} 列；"
            f"不带端口的 location 补成 9870（原先错成 21）")


def b_knowledge_candidates():
    from dataswarm.knowledge.engine.knowledge import schema_candidates as sc

    ref = R.get_source_type("hdfs").build_ref(HDFS_CONFIG)
    cols = dbc.schema(ref, "fact_orders")["columns"]
    hits = {}
    for col in cols:
        hit = sc._classify("fact_orders", col, "hdfs")
        if hit:
            hits[col["name"]] = (hit["asset_type"], hit["rule"])
    assert hits["order_amt"] == ("metric", "quantity"), hits
    assert hits["channel_name"] == ("term", "dimension"), hits
    assert hits["order_date"] == ("term", "time"), hits
    return f"经 WebHDFS 的真实列派生 {len(hits)} 条候选，覆盖三条规则"


check("B1", "真实 WebHDFS 取文件", b_staging_fetches_real_files)
check("B2", "增量拉取跳过未变文件", b_incremental_skips_unchanged)
check("B3", "307 重定向真实且被跟随", b_307_redirect_is_real_and_followed)
check("B4", "modificationTime 毫秒单位", b_modification_time_unit_is_milliseconds)
check("B5", "LISTSTATUS 跳过目录项", b_listing_skips_directories)
check("B6", "缓存受控且防穿越", b_cache_stays_in_controlled_root)
check("B7", "catalog / schema / 逻辑类型", b_catalog_and_schema)
check("B8", "治理通路 db_connector 打通", b_governance_path)
check("B9", "知识候选分类（经 WebHDFS）", b_knowledge_candidates)

blocked("B10", "知识候选落库",
        "分类规则已验（B9），但写入 dw_business_knowledge 需元数据库；"
        "同前几批：默认元数据库为 doris 且本仓缺知识表 DDL。")

# ======================================================================
print("\n########## 门 C：数据分析跑通 ##########")


def c_analysis_through_webhdfs():
    conn = connector_for()
    assert isinstance(conn, SqlQueryable), "staged 连接器不具备 sql 能力"
    table = dataset_names(conn.catalog())[0]
    answers = {}
    for label, tpl in QUESTIONS.items():
        rows = conn.query(tpl.format(t=f'"{table}"'), limit=10)["rows"]
        answers[label] = [[str(v) for v in row] for row in rows]
    for label, expected in BASELINE.items():
        assert answers[label] == expected, (
            f"{label} 与既有基准不一致:\n  基准={expected}\n  hdfs={answers[label]}"
        )
    print("            经真实 HDFS 取数后的答案：")
    for label, rows in BASELINE.items():
        print(f"              {label} = {rows[0] if len(rows) == 1 else rows}")
    return f"5 道题经真实 WebHDFS → 暂存 → DuckDB 与基准逐值一致（表 {table}）"


def c_parquet_over_webhdfs():
    """验证 Parquet 经 OPEN 重定向和流式传输后仍保持完整二进制内容。"""
    conn = connector_for({**HDFS_CONFIG, "path": f"{HDFS_DIR}/*.parquet",
                          "format": "parquet"}, source_id="pq-hdfs")
    table = dataset_names(conn.catalog())[0]
    rows = conn.query(QUESTIONS["Q1 单指标总量"].format(t=f'"{table}"'), limit=5)["rows"]
    got = [[str(v) for v in r] for r in rows]
    assert got == BASELINE["Q1 单指标总量"], got
    return "parquet 经 307 重定向与流式传输后结果一致（字节未被改写）"


check("C1", "5 道分析题经 WebHDFS 跑通", c_analysis_through_webhdfs)
check("C2", "parquet 经 WebHDFS 二进制完整", c_parquet_over_webhdfs)

# ======================================================================
print("\n########## 门 D：护栏 ##########")


def d_write_rejected():
    conn = connector_for()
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
    conn = connector_for()
    expect_raises(lambda: conn.query("SELECT 1; DROP TABLE t"),
                  QueryValidationError, "多语句")
    assert dr.sqlglot_dialect("hdfs") == "duckdb"
    return "多语句被拒；方言为 duckdb"


def d_capability_and_truncation():
    conn = connector_for()
    assert capabilities_of(conn) == {"sql"}, capabilities_of(conn)
    table = dataset_names(conn.catalog())[0]
    res = conn.query(f'SELECT * FROM "{table}"', limit=10)
    assert len(res["rows"]) == 10 and res["truncated"] is True, res.get("truncated")
    return "能力={'sql'}（委托而非假装）；大结果截断置位"


def d_file_count_limit():
    from dataswarm.knowledge.engine.access.connectors import staged_connector as sc

    conn = connector_for({**HDFS_CONFIG, "path": f"{HDFS_DIR}/*"},
                         source_id="limit-test")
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
    probe = root / "hdfs_ttl_probe.csv"
    probe.write_text("x", encoding="utf-8")
    os.utime(probe, (time.time() - 10 * 24 * 3600, time.time() - 10 * 24 * 3600))
    report = sc._prune_cache()
    assert not probe.exists(), "超 TTL 的暂存文件未被清理"
    assert report["expired"] >= 1, report
    return (f"超 TTL 文件被清理（expired={report['expired']}）；"
            f"配额={cpaths.staged_cache_quota_bytes() // 1024 // 1024} MiB")


def d_path_traversal_refused_at_runtime():
    """用户提供的远端路径须在运行期再次通过路径穿越校验。"""
    conn = connector_for({**HDFS_CONFIG, "path": "/warehouse/../../*.csv"},
                         source_id="trav-test")
    expect_raises(conn.stage, Exception, "运行期路径穿越")
    return "运行期对 .. 路径同样拒绝"


check("D1", "写/导出操作被拒", d_write_rejected)
check("D2", "多语句与方言", d_multi_statement_and_dialect)
check("D3", "能力与截断", d_capability_and_truncation)
check("D4", "远端文件数上限", d_file_count_limit)
check("D5", "缓存配额与 TTL", d_cache_quota_and_ttl)
check("D6", "运行期拒绝路径穿越", d_path_traversal_refused_at_runtime)

blocked("D7", "Kerberos 与 HA",
        "真连的是单 NameNode + 简单认证（user.name 代理用户）。"
        "Kerberos/SPNEGO 已在方案中列为本期不做；HA NameNode（nameservice "
        "逻辑名 + failover）、Hadoop 2 的 50070 端口形态、HTTPS(swebhdfs) 均未覆盖。")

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
print("\nhdfs 四道门通过（真连 Hadoop 3.3.6 伪分布式；边界见阻断项）")
