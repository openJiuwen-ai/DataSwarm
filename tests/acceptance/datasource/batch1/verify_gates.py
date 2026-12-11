# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Parquet/JSON 接入、建模、分析与护栏验收，以及 S3/OSS 离线契约检查。

用法：verify_gates.py <fixture_dir>。五道分析题使用同一 fixture 和固定答案；
S3/OSS 的声明、ref 和端点检查不构成真实对象存储服务验收。
"""
import sys
from pathlib import Path

DATA = Path(sys.argv[1]).resolve()

import sqlglot  # noqa: E402

from dataswarm.knowledge.engine.access.connectors.base import SourceDefinition, SqlQueryable, capabilities_of, get_engine  # noqa: E402
from dataswarm.knowledge.engine.access.connectors.errors import QueryValidationError  # noqa: E402
from dataswarm.knowledge.engine.access.connectors.sql_guard import validate_read_only_sql  # noqa: E402
from dataswarm.knowledge.engine.datasource import registry as R  # noqa: E402
from dataswarm.knowledge.engine.access import db_connector as dbc  # noqa: E402
from dataswarm.knowledge.engine.access import dialect_registry as dr  # noqa: E402

PASS, FAIL, SKIP = [], [], []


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


def connector_for(type_id, config):
    adapter = R.get_source_type(type_id)
    source = SourceDefinition("verify", type_id, "verify", adapter.engine, dict(config))
    return get_engine(adapter.engine)(source)


def dataset_names(cat):
    """读取 datasets 列表，兼容 schemas/tables 目录表示。"""
    if cat.get("datasets") is not None:
        return [d["name"] for d in cat["datasets"]]
    return [tb["name"] for s in cat.get("schemas", []) for tb in s["tables"]]


FACT = {"location": str(DATA / "fact_orders.parquet"), "table_name": "fact_orders"}
FACT_JSON = {"location": str(DATA / "fact_orders.json"), "table_name": "fact_orders"}
FACT_CSV = {"path": str(DATA / "fact_orders.csv")}

# ======================================================================
print("\n########## 门 A：接入 ##########")


def a_catalog_entries():
    types = {t["type_id"]: t for t in R.list_source_types()}
    for tid in ("parquet", "json", "s3", "oss"):
        entry = types[tid]
        assert entry["available"] is True, f"{tid} 未放开"
        assert entry["fields"], f"{tid} 无表单字段"
        assert entry["unavailable_reason"] == ""
    return "parquet/json/s3/oss 均可用且有表单字段"


def a_validate_rejects_bad_input():
    expect_raises(lambda: R.get_source_type("parquet").validate({}),
                  ValueError, "parquet 空 location")
    expect_raises(lambda: R.get_source_type("s3").validate(
        {"location": "ftp://x/y", "format": "parquet"}), ValueError, "s3 非法 scheme")
    expect_raises(lambda: R.get_source_type("s3").validate(
        {"location": "s3://b/k", "format": "avro"}), ValueError, "s3 不支持的 format")
    expect_raises(lambda: R.get_source_type("oss").validate(
        {"location": "oss://b/k.parquet", "format": "parquet"}),
        ValueError, "oss 缺 endpoint")
    return "空值/非法 scheme/非法 format/缺 endpoint 均被拒"


def a_ssrf_guard():
    s3 = R.get_source_type("s3")
    config = {"location": "s3://b/k.parquet", "format": "parquet"}
    bad_hosts = ("169.254.169.254", "http://169.254.169.254/latest/meta-data",
                 "10.1.2.3", "192.168.1.1", "172.20.0.5", "metadata.google.internal",
                 "http://[fe80::1]:9000", "http://[fd00::1]:9000", "0.0.0.0", "0xa9fea9fe",
                 "http://127.0.0.1:9000/private", "http://localhost@169.254.169.254")
    for bad in bad_hosts:
        expect_raises(lambda b=bad: s3.validate({**config, "endpoint": b}),
            ValueError, f"endpoint={bad}")
    for endpoint in ("localhost:9000", "http://127.0.0.1:9000", "http://[::1]:9000",
                     "oss-cn-hangzhou.aliyuncs.com", "s3.us-east-1.amazonaws.com"):
        s3.validate({**config, "endpoint": endpoint})
    return "S3 允许回环及公网端点，拒绝私网、元数据及非端点 URL"


def a_test_connection():
    ok = connector_for("parquet", FACT).test_connection()
    assert ok.get("ok") is True, f"真实文件应连通: {ok}"
    bad = connector_for("parquet", {"location": str(DATA / "nope.parquet")}).test_connection()
    assert bad.get("ok") is False, f"不存在的文件应失败: {bad}"
    return "真实文件连通、缺失文件报错"


def a_secret_redaction():
    oss = R.get_source_type("oss")
    assert oss.secret_keys() == {"secret_key"}, oss.secret_keys()
    pub = oss.public_config({"secret_key": "AKS-live-xxxx", "access_key": "id",
                             "endpoint": "e"})
    assert pub["secret_key"] == "", pub
    assert pub["access_key"] == "id" and pub["endpoint"] == "e"
    return "secret_key 回显为空，非密文字段保留"


def a_oss_uri_normalization():
    from dataswarm.knowledge.engine.access.connectors.duckdb_connector import DuckDBConnector
    n = DuckDBConnector._normalize_object_store_uri
    assert n("oss://bucket/a/b.parquet") == "s3://bucket/a/b.parquet"
    assert n("s3a://bucket/k") == "s3://bucket/k"
    assert n("s3://bucket/k") == "s3://bucket/k"
    assert n("D:/data/x.parquet") == "D:/data/x.parquet"
    return "oss:// 与 s3a:// 归一到 s3://，本地路径不变"


def a_unavailable_reason_is_actionable():
    types = {t["type_id"]: t for t in R.list_source_types()}
    # 使用不支持的产品类别验证拒绝路径，避免新增协议支持改变反例含义。
    for tid in ("erp", "crm", "oa"):
        assert types[tid]["unavailable_reason"] == "not_released", types[tid]
    # 已支持的类型不应返回禁用原因。
    for tid in ("postgresql", "parquet"):
        assert types[tid]["unavailable_reason"] == "", types[tid]
    return "未放开类型给出 not_released，已放开类型原因为空（与 driver_missing 可区分）"


check("A1", "类型目录与表单字段", a_catalog_entries)
check("A2", "参数校验拒绝非法输入", a_validate_rejects_bad_input)
check("A3", "endpoint SSRF 边界", a_ssrf_guard)
check("A4", "连通性测试双向正确", a_test_connection)
check("A5", "凭据脱敏回显", a_secret_redaction)
check("A6", "OSS URI 归一", a_oss_uri_normalization)
check("A7", "不可用原因可操作", a_unavailable_reason_is_actionable)

# ======================================================================
print("\n########## 门 B：建模 ##########")


def b_build_ref_roundtrip():
    for tid, cfg in (("parquet", FACT), ("json", FACT_JSON)):
        ref = R.get_source_type(tid).build_ref(cfg)
        assert ref.startswith("duckdb://"), f"{tid} build_ref 不是 duckdb ref: {ref}"
        spec = dbc.parse_db_ref(ref)
        assert spec["type"] == "duckdb", spec
        assert spec["source_type"] == tid, spec
    for tid, loc in (("s3", "s3://bkt/p/*.parquet"), ("oss", "oss://bkt/p/*.parquet")):
        ref = R.get_source_type(tid).build_ref({"location": loc, "table_name": "t"})
        spec = dbc.parse_db_ref(ref)
        assert spec["source_type"] == tid, spec
        assert spec["location"] == loc, f"{tid} location 往返失真: {spec['location']}"
    return "4 种类型 build_ref -> parse_db_ref 往返无损"


def b_catalog_and_schema():
    conn = connector_for("parquet", FACT)
    datasets = dataset_names(conn.catalog())
    assert "fact_orders" in datasets, datasets
    sch = conn.schema("fact_orders")
    cols = {c["name"]: c["type"] for c in sch["columns"]}
    for want in ("order_id", "order_date", "region_id", "category_id", "order_amt", "order_qty", "channel_name"):
        assert want in cols, f"缺列 {want}: {cols}"
    return f"{len(datasets)} 个数据集，{len(cols)} 列（order_date={cols['order_date']}）"


def b_db_connector_path():
    """通路 B/C 的入口：治理 / 血缘 / 知识派生走 db_connector，不是 connectors。"""
    ref = R.get_source_type("parquet").build_ref(FACT)
    tbls = dbc.tables(ref)
    names = [t if isinstance(t, str) else (t.get("table_name") or t.get("name"))
             for t in (tbls.get("tables", []) if isinstance(tbls, dict) else tbls)]
    assert "fact_orders" in names, names
    cols = dbc.schema(ref, "fact_orders").get("columns", [])
    assert cols, "db_connector.schema 返回空列"
    return f"db_connector.tables={names}，schema 返回 {len(cols)} 列"


def b_logical_type_classification():
    ref = R.get_source_type("parquet").build_ref(FACT)
    cols = dbc.schema(ref, "fact_orders").get("columns", [])
    by = {c["name"]: c.get("type") for c in cols}
    got = {n: dr.logical_type("parquet", t) for n, t in by.items()}
    assert got["order_amt"] == dr.NUMERIC, got
    assert got["order_qty"] == dr.NUMERIC, got
    assert got["channel_name"] == dr.TEXT, got
    assert got["order_date"] == dr.TIME, got
    return (f"order_amt/order_qty->numeric({by['order_amt']}/{by['order_qty']})，"
            f"channel_name->text({by['channel_name']})，"
            f"order_date->time({by['order_date']})")


def b_classify_over_real_columns():
    """在实际 Parquet 元数据上验证数值、文本和时间类型的候选分类。"""
    from dataswarm.knowledge.engine.knowledge import schema_candidates as sc
    ref = R.get_source_type("parquet").build_ref(FACT)
    columns = dbc.schema(ref, "fact_orders").get("columns", [])
    assert columns, "db_connector.schema 返回空列"
    hits = {}
    for col in columns:
        hit = sc._classify("fact_orders", col, "parquet")
        if hit:
            hits[col["name"]] = (hit["asset_type"], hit["rule"], hit["column_type"])
    assert hits, f"真实 parquet 列一条候选都没派生出来: {[c['name'] for c in columns]}"
    # 三条规则路径都要跑到：数值指标 / 文本维度 / 时间维度
    assert hits["order_amt"][:2] == ("metric", "quantity"), hits
    assert hits["channel_name"][:2] == ("term", "dimension"), hits
    assert hits["order_date"][:2] == ("term", "time"), hits
    # 技术列与主键不产生候选
    assert "order_id" not in hits, hits
    assert "region_id" not in hits, hits
    return f"真实列派生 {len(hits)} 条（覆盖 quantity/dimension/time 三条规则）：{hits}"


check("B1", "build_ref <-> parse_db_ref 往返", b_build_ref_roundtrip)
check("B2", "catalog / schema 返回结构", b_catalog_and_schema)
check("B3", "db_connector 通路（治理/知识）", b_db_connector_path)
check("B4", "逻辑类型归一正确", b_logical_type_classification)
check("B5a", "分类规则跑通真实列", b_classify_over_real_columns)

try:
    from dataswarm.knowledge.engine.common import workspace_context as _wc
    _meta = _wc.resolve(None).metadata_db_ref
except Exception as _exc:
    _meta = f"<解析失败 {_exc}>"
blocked("B5b", "知识候选落库",
        f"默认工作空间元数据库为 {_meta}（doris），且本仓缺 12 张知识表的 "
        f"*.ddl.doris.sql；按约定不改默认实例配置。落库环节需在具备 doris "
        f"元数据库的环境复验。")

# ======================================================================
print("\n########## 门 C：分析（同题同解）##########")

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


def run_on(type_id, config):
    """按 catalog 返回的表名执行分析，避免不同格式的默认视图名影响答案比较。"""
    conn = connector_for(type_id, config)
    assert isinstance(conn, SqlQueryable), f"{type_id} 不具备 sql 能力"
    names = dataset_names(conn.catalog())
    assert len(names) == 1, f"{type_id} 期望单数据集，实得 {names}"
    table = names[0]
    out = {}
    for label, tpl in QUESTIONS.items():
        res = conn.query(tpl.format(t=f'"{table}"'), limit=10)
        out[label] = [[str(v) for v in row] for row in res["rows"]]
    return out, table


def c_same_question_same_answer():
    import duckdb
    base = {}
    bcon = duckdb.connect(":memory:")
    for label, tpl in QUESTIONS.items():
        sql = tpl.format(t=f"read_parquet('{(DATA / 'fact_orders.parquet').as_posix()}')")
        base[label] = [[str(v) for v in row] for row in bcon.execute(sql).fetchall()]

    got, tables = {}, {}
    for tid, cfg in (("parquet", FACT), ("json", FACT_JSON), ("csv", FACT_CSV)):
        got[tid], tables[tid] = run_on(tid, cfg)

    for label in QUESTIONS:
        ref = base[label]
        for tid, answers in got.items():
            assert answers[label] == ref, (
                f"{label} 在 {tid} 上与独立基准不一致:\n"
                f"  基准={ref}\n  {tid}={answers[label]}"
            )
    print("            独立基准答案：")
    for label in QUESTIONS:
        ref = base[label]
        print(f"              {label} = {ref[0] if len(ref) == 1 else ref}")
    return f"parquet / json / csv 与独立 duckdb 基准逐值一致（视图名 {tables}）"


check("C", "5 道分析题同题同解", c_same_question_same_answer)

# ======================================================================
print("\n########## 门 D：护栏 ##########")


def d_write_rejected():
    conn = connector_for("parquet", FACT)
    statements = (
        "INSERT INTO fact_orders VALUES (1,'2025-01-01',1,1,1.0,1)",
        "UPDATE fact_orders SET amount = 0",
        "DELETE FROM fact_orders",
        "DROP TABLE fact_orders",
        "CREATE TABLE evil AS SELECT 1",
        "ALTER TABLE fact_orders ADD COLUMN x INT",
        "TRUNCATE fact_orders",
        "COPY fact_orders TO 'leak.csv'",
    )
    for sql in statements:
        expect_raises(lambda s=sql: conn.query(s), QueryValidationError, sql[:28])
    return f"{len(statements)} 类写/导出操作全部被拒"


def d_multi_statement_rejected():
    conn = connector_for("parquet", FACT)
    expect_raises(lambda: conn.query('SELECT 1; DROP TABLE "fact_orders"'),
                  QueryValidationError, "多语句")
    return "分号多语句被拒"


def d_dialect_is_duckdb_not_mysql():
    """用反引号拒绝和双引号 AST 语义区分 DuckDB/MySQL 方言。

    sqlglot 可接受多个方言的相似语法，单靠正向解析不能证明方言选择正确。
    """
    for tid in ("parquet", "json", "s3", "oss", "csv", "excel"):
        assert dr.sqlglot_dialect(tid) == "duckdb", (tid, dr.sqlglot_dialect(tid))

    backtick = "SELECT `col` FROM t"
    validate_read_only_sql(backtick, source_type="mysql")
    validate_read_only_sql(backtick, source_type="doris")
    expect_raises(lambda: validate_read_only_sql(backtick, source_type="parquet"),
                  QueryValidationError, "反引号在 duckdb 方言下")
    expect_raises(lambda: validate_read_only_sql(backtick, source_type="oss"),
                  QueryValidationError, "反引号在 oss(duckdb) 方言下")

    kinds = {}
    for tid in ("parquet", "mysql", "postgresql"):
        node = sqlglot.parse_one('SELECT "abc" FROM t',
                                 read=dr.sqlglot_dialect(tid)).selects[0]
        kinds[tid] = type(node).__name__
    assert kinds["parquet"] == "Column", kinds
    assert kinds["mysql"] == "Literal", kinds
    assert kinds["postgresql"] == "Column", kinds
    return (f"6 种文件源方言均为 duckdb；反引号 SQL 在 mysql/doris 通过而在 "
            f"duckdb 被拒；双引号语义 {kinds}")


def d_truncation_flag():
    conn = connector_for("parquet", FACT)
    res = conn.query('SELECT * FROM "fact_orders"', limit=10)
    assert len(res["rows"]) == 10, len(res["rows"])
    assert res["truncated"] is True, res.get("truncated")
    small = conn.query("SELECT 1 AS v", limit=10)
    assert small["truncated"] is False, small
    return "超限截断置 truncated=True，未超限为 False"


def d_capability_declared():
    conn = connector_for("parquet", FACT)
    caps = capabilities_of(conn)
    assert caps == {"sql"}, caps
    return "能力探测为 {'sql'}"


def d_unregistered_type_dialect_raises():
    """未注册方言须显式报错，不能回退为 MySQL。"""
    expect_raises(lambda: dr.profile_for("cassandra"), dr.UnknownDialectError,
                  "cassandra 方言")
    assert dr.profile_for_or_default("cassandra").sqlglot_dialect == "mysql"
    return "未注册方言抛 UnknownDialectError，兜底口需显式调用"


check("D1", "写/导出操作被拒", d_write_rejected)
check("D2", "多语句被拒", d_multi_statement_rejected)
check("D3", "方言正确（非 mysql 回退）", d_dialect_is_duckdb_not_mysql)
check("D4", "大结果截断标志", d_truncation_flag)
check("D5", "能力声明派生", d_capability_declared)
check("D6", "未注册方言显式报错", d_unregistered_type_dialect_raises)

# ======================================================================
print("\n" + "=" * 70)
print(f"通过 {len(PASS)} 项，失败 {len(FAIL)} 项，阻断 {len(SKIP)} 项")
if SKIP:
    print("\n阻断明细（环境所限，非代码缺陷）：")
    for skip_gate, skip_name, skip_reason in SKIP:
        print(f"  {skip_gate} {skip_name}\n    {skip_reason}")
if FAIL:
    print("\n失败明细：")
    for fail_gate, fail_name, fail_err in FAIL:
        print(f"  {fail_gate} {fail_name}\n    {fail_err}")
    sys.exit(1)
print("\n第 1 批四道门通过（B5b 落库环节待具备 doris 元数据库的环境复验）")
