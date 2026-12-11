# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""S3/OSS 兼容协议与 Hologres PostgreSQL 协议族验收。

用法：verify_gates.py <s3_port> <pg_db_ref>。
凭据输入：POSTGRES_USER / POSTGRES_PASSWORD。
S3/OSS 读取已有 SeaweedFS 测试对象；Hologres 类型连接已有 PostgreSQL fixture。
这些结果不覆盖 AWS IAM/区域路由、阿里云 OSS 签名与策略或 Hologres 专有行为。
"""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from guard_checks import expect_query_rejected  # noqa: E402

from dataswarm.knowledge.engine.access.connectors.base import SourceDefinition, SqlQueryable, capabilities_of, get_engine
from dataswarm.knowledge.engine.datasource import registry as R, service
from dataswarm.knowledge.engine.access import db_connector as dbc
from dataswarm.knowledge.engine.access import dialect_registry as dr

S3_PORT = int(sys.argv[1])
PG_REF = sys.argv[2]
BUCKET, AK, SK = "dsbucket", "dsaccesskey", "dssecretkey0123"

S3_CONFIG = {
    "location": f"s3://{BUCKET}/warehouse/fact_orders.parquet",
    "format": "parquet",
    "table_name": "fact_orders",
    "endpoint": f"http://127.0.0.1:{S3_PORT}",
    "region": "us-east-1",
    "access_key": AK,
    "secret_key": SK,
}
# oss 用 oss:// scheme 指向同一对象——验归一链路
OSS_CONFIG = {**S3_CONFIG,
              "location": f"oss://{BUCKET}/warehouse/fact_orders.parquet"}
HOLO_CONFIG = {
    "host": "127.0.0.1", "port": 55432, "database": "dataswarm_batch2",
    "user": os.environ["POSTGRES_USER"], "password": os.environ["POSTGRES_PASSWORD"],
}

PASS, FAIL, SKIP = [], [], []

BASELINE = {
    "Q1 单指标总量": [["2318839.92"]],
    "Q2 分组TopN排序": [["4", "620606.75"], ["2", "620448.25"], ["3", "532051.48"]],
    "Q3 时间粒度月度": [["2026-01", "99018.5"], ["2026-02", "91174.23"],
                        ["2026-03", "97070.7"]],
    "Q4 过滤+聚合": [["1", "10651"], ["2", "12425"], ["3", "10650"], ["4", "12425"]],
    "Q5 空值占比": [["7.142"]],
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


def connector_for(type_id, config, source_id="verify"):
    adapter = R.get_source_type(type_id)
    source = SourceDefinition(source_id, type_id, "verify", adapter.engine, dict(config))
    return get_engine(adapter.engine)(source)


def dataset_names(cat):
    if cat.get("datasets") is not None:
        return [d["name"] for d in cat["datasets"]]
    return [tb["name"] for s in cat.get("schemas", []) for tb in s["tables"]]


def norm(rows):
    """按数值比较（PG 的 numeric 保留尾零，DuckDB 不保留）。"""
    out = []
    for row in rows:
        cells = []
        for v in row:
            try:
                cells.append(f"{float(v):.4f}")
            except (TypeError, ValueError):
                cells.append(str(v))
        out.append(cells)
    return out


QUESTIONS_DUCK = {
    "Q1 单指标总量": 'SELECT ROUND(SUM(order_amt), 2) AS v FROM "{t}"',
    "Q2 分组TopN排序": (
        'SELECT region_id, ROUND(SUM(order_amt),2) AS v FROM "{t}" '
        "GROUP BY region_id ORDER BY v DESC, region_id LIMIT 3"
    ),
    "Q3 时间粒度月度": (
        "SELECT strftime(order_date, '%Y-%m') AS m, ROUND(SUM(order_amt),2) AS v "
        'FROM "{t}" WHERE order_date >= DATE \'2026-01-01\' '
        "GROUP BY m ORDER BY m LIMIT 3"
    ),
    "Q4 过滤+聚合": (
        'SELECT category_id, COUNT(*) AS c FROM "{t}" '
        "WHERE region_id <> 9 AND order_amt IS NOT NULL "
        "GROUP BY category_id ORDER BY category_id"
    ),
    "Q5 空值占比": (
        "SELECT ROUND(100.0 * SUM(CASE WHEN order_amt IS NULL THEN 1 ELSE 0 END) "
        '/ COUNT(*), 4) AS pct FROM "{t}"'
    ),
}

QUESTIONS_PG = {
    "Q1 单指标总量": 'SELECT ROUND((SUM(order_amt))::numeric, 2) AS v FROM "{t}"',
    "Q2 分组TopN排序": (
        'SELECT region_id, ROUND((SUM(order_amt))::numeric,2) AS v FROM "{t}" '
        "GROUP BY region_id ORDER BY v DESC, region_id LIMIT 3"
    ),
    "Q3 时间粒度月度": (
        "SELECT to_char(order_date, 'YYYY-MM') AS m, "
        'ROUND((SUM(order_amt))::numeric,2) AS v FROM "{t}" '
        "WHERE order_date >= DATE '2026-01-01' GROUP BY m ORDER BY m LIMIT 3"
    ),
    "Q4 过滤+聚合": (
        'SELECT category_id, COUNT(*) AS c FROM "{t}" '
        "WHERE region_id <> 9 AND order_amt IS NOT NULL "
        "GROUP BY category_id ORDER BY category_id"
    ),
    "Q5 空值占比": (
        "SELECT ROUND((100.0 * SUM(CASE WHEN order_amt IS NULL THEN 1 ELSE 0 END) "
        '/ COUNT(*))::numeric, 4) AS pct FROM "{t}"'
    ),
}


def run_five(conn, table, questions):
    out = {}
    for label, tpl in questions.items():
        out[label] = norm(conn.query(tpl.format(t=table), limit=10)["rows"])
    return out


def assert_baseline(answers, who):
    for label, raw in BASELINE.items():
        expected = norm(raw)
        assert answers[label] == expected, (
            f"{who} 的 {label} 与基准不一致:\n  基准={expected}\n  实得={answers[label]}"
        )


# ======================================================================
print("\n########## s3 —— 对真实 S3 兼容服务端 ##########")


def s3_endpoint_settings_fix():
    """自定义端点须同时解析 endpoint、use_ssl 和 url_style。"""
    from dataswarm.knowledge.engine.access.connectors.duckdb_connector import DuckDBConnector

    got = DuckDBConnector._object_store_settings(S3_CONFIG)
    assert got["s3_endpoint"] == f"127.0.0.1:{S3_PORT}", got
    assert got["s3_use_ssl"] == "false", got      # endpoint 带 http:// → 关 SSL
    assert got["s3_url_style"] == "path", got     # 配了 endpoint → path-style
    # 未配置 endpoint 时保留 DuckDB 默认值。
    assert DuckDBConnector._object_store_settings({"region": "us-east-1"}) == {}
    return "endpoint 剥 scheme、use_ssl=false、url_style=path；AWS 路径不受影响"


def s3_real_connection():
    # Use the same validation and connection path as the data source form.
    ok = service.test_connection({"type": "s3", **S3_CONFIG})
    assert ok.get("ok") is True, f"真实 S3 应连通: {ok}"
    bad = connector_for("s3", {**S3_CONFIG, "secret_key": "wrong-secret"}).test_connection()
    assert bad.get("ok") is False, f"错密钥应失败: {bad}"
    assert SK not in str(bad), "错误信息泄露了密钥"
    return "真实 S3 连通；错密钥失败且不泄露凭据"


def s3_catalog_schema():
    conn = connector_for("s3", S3_CONFIG)
    datasets = dataset_names(conn.catalog())
    assert datasets, "catalog 为空"
    sch = conn.schema(datasets[0])
    names = [c["name"] for c in sch["columns"]]
    assert len(names) == 7, names
    for want in ("order_id", "order_amt", "channel_name"):
        assert want in names, names
    return f"数据集 {datasets}，{len(names)} 列（经 HTTP 真读 parquet 元数据）"


def s3_gate_c():
    conn = connector_for("s3", S3_CONFIG)
    assert isinstance(conn, SqlQueryable)
    table = dataset_names(conn.catalog())[0]
    answers = run_five(conn, table, QUESTIONS_DUCK)
    assert_baseline(answers, "s3")
    print("            经真实 S3 对象读取后的答案：")
    for label, rows in BASELINE.items():
        print(f"              {label} = {rows[0] if len(rows) == 1 else rows}")
    return f"5 道题经真实 S3 对象读取，与基准逐值一致（表名 {table}）"


def s3_governance_path():
    ref = R.get_source_type("s3").build_ref(S3_CONFIG)
    spec = dbc.parse_db_ref(ref)
    assert spec["source_type"] == "s3", spec
    assert spec["location"] == S3_CONFIG["location"], spec["location"]
    return f"build_ref → parse_db_ref 往返无损（{spec['location']}）"


def s3_guards():
    conn = connector_for("s3", S3_CONFIG)
    # Catalog/schema have their own real-service gate. Negative SQL never needs
    # to open the source, even if catalog starts doing remote I/O in the future.
    table = S3_CONFIG["table_name"]
    for sql in (f'INSERT INTO "{table}" VALUES (1)', f'DROP TABLE "{table}"',
                f"COPY \"{table}\" TO 'leak.csv'"):
        expect_query_rejected(conn, sql, sql[:24])
    expect_query_rejected(conn, "SELECT 1; DROP TABLE t", "多语句")
    assert capabilities_of(conn) == {"sql"}, capabilities_of(conn)
    assert dr.sqlglot_dialect("s3") == "duckdb"
    return "写/导出与多语句在连接前被拒；能力={'sql'}；方言=duckdb"


check("S-A", "端点配置缺陷已修", s3_endpoint_settings_fix)
check("S-B", "真实连通性", s3_real_connection)
check("S-C", "catalog / schema", s3_catalog_schema)
check("S-D", "门 C：5 道分析题", s3_gate_c)
check("S-E", "ref 往返（治理通路）", s3_governance_path)
check("S-F", "护栏", s3_guards)

blocked("S-G", "AWS S3 自身行为",
        "已验的是 S3 协议与自建端点路径。AWS 特有部分未验："
        "IAM 角色/实例凭据、区域自动路由、vhost 寻址（AWS 已弃用 path-style）。")

# ======================================================================
print("\n########## oss —— 同一服务端，验归一链路 ##########")


def oss_uri_normalization_end_to_end():
    """验证 oss:// 归一为 httpfs 支持的 s3:// 后可读取兼容服务对象。"""
    conn = connector_for("oss", OSS_CONFIG, source_id="oss-e2e")
    ok = conn.test_connection()
    assert ok.get("ok") is True, f"oss:// 应能连通（归一后走 s3）: {ok}"
    return "oss:// URI 经归一后真实读取成功（此前仅验纯函数）"


def oss_gate_c():
    conn = connector_for("oss", OSS_CONFIG, source_id="oss-c")
    table = dataset_names(conn.catalog())[0]
    answers = run_five(conn, table, QUESTIONS_DUCK)
    assert_baseline(answers, "oss")
    return "5 道题经 oss:// 路径读取，与基准逐值一致"


def oss_endpoint_required_and_ssrf():
    oss = R.get_source_type("oss")
    expect_raises(lambda: oss.validate({**OSS_CONFIG, "endpoint": ""}),
                  ValueError, "oss 缺 endpoint")
    for bad in ("169.254.169.254", "127.0.0.1:9000", "http://[::1]:9000", "10.1.2.3",
                "metadata.google.internal"):
        expect_raises(lambda b=bad: oss.validate({**OSS_CONFIG, "endpoint": b}),
                      ValueError, f"SSRF endpoint={bad}")
    return "endpoint 必填；内网/元数据地址被拒（含本次用的 127.0.0.1）"


check("O-A", "oss:// 归一后真读", oss_uri_normalization_end_to_end)
check("O-B", "门 C：5 道分析题", oss_gate_c)
check("O-C", "endpoint 必填与 SSRF", oss_endpoint_required_and_ssrf)

blocked("O-D", "阿里云 OSS 自身行为",
        "已验的是 oss 适配器在 S3 兼容服务上的完整路径。**未验阿里云 OSS 本身**："
        "其 S3 兼容端点的签名细节、分片上传、Bucket 策略。需真 OSS 账号复验。")

# ======================================================================
print("\n########## hologres —— 指向真实 PostgreSQL（PG 线协议族复用）##########")


def holo_real_connection_over_pg_wire():
    adapter = R.get_source_type("hologres")
    adapter.validate(HOLO_CONFIG)
    ok = adapter.test_connection(HOLO_CONFIG)
    assert ok.get("ok") is True, f"hologres 类型应能连通 PG 线协议: {ok}"
    bad = adapter.test_connection({**HOLO_CONFIG, "database": "no_such_db"})
    assert bad.get("ok") is False, bad
    return f"hologres 类型经 PG 线协议真实连通（{ok.get('message','')[:40]}）"


def holo_catalog_schema():
    conn = connector_for("hologres", HOLO_CONFIG, source_id="holo")
    datasets = dataset_names(conn.catalog())
    assert "fact_orders" in datasets, datasets
    sch = conn.schema("fact_orders")
    by = {c["name"]: c for c in sch["columns"]}
    assert len(by) == 7, list(by)
    assert sch["primary_key"] == ["order_id"], sch["primary_key"]
    assert by["channel_name"]["comment"] == "下单渠道", by["channel_name"]
    # 复用 PostgreSQL 协议时仍须过滤系统 schema。
    schema_names = {s["name"] for s in conn.catalog()["schemas"]}
    assert not (schema_names & {"information_schema", "pg_catalog"}), schema_names
    return "7 列、主键与注释均正确；系统 schema 未混入"


def holo_gate_c():
    conn = connector_for("hologres", HOLO_CONFIG, source_id="holo-c")
    answers = run_five(conn, "fact_orders", QUESTIONS_PG)
    assert_baseline(answers, "hologres")
    return "5 道题经 hologres 类型在真实 PG 上执行，与基准逐值一致"


def holo_family_and_guards():
    assert dr.sqlglot_dialect("hologres") == "postgres"
    assert R.get_source_type("hologres").default_port == 80
    ref = R.get_source_type("hologres").build_ref({**HOLO_CONFIG, "port": 80})
    spec = dbc.parse_db_ref(ref)
    assert spec["type"] == "hologres" and spec["port"] == 80, spec
    conn = connector_for("hologres", HOLO_CONFIG, source_id="holo-g")
    for sql in ('INSERT INTO "fact_orders" VALUES (1)', 'DROP TABLE "fact_orders"'):
        expect_query_rejected(conn, sql, sql[:22])
    expect_query_rejected(conn, 'SELECT `c` FROM "fact_orders"', "反引号在 PG 方言下")
    return "方言=postgres、默认端口 80、ref 往返无损；写操作与反引号被拒"


check("H-A", "经 PG 线协议真实连通", holo_real_connection_over_pg_wire)
check("H-B", "catalog / schema", holo_catalog_schema)
check("H-C", "门 C：5 道分析题", holo_gate_c)
check("H-D", "族内复用与护栏", holo_family_and_guards)

blocked("H-E", "Hologres 专有行为",
        "已验的是 hologres 类型走 PG 线协议的完整链路——这恰好是该类型的全部实现"
        "（它只声明端口与文案）。**未验 Hologres 专有部分**：AccessKey 认证、"
        "其列存目录差异、实例规格相关行为。需真 Hologres 实例复验。")

# ======================================================================
print("\n" + "=" * 70)
print(f"通过 {len(PASS)} 项，失败 {len(FAIL)} 项，阻断 {len(SKIP)} 项")
if SKIP:
    print("\n阻断明细（各自的真连边界，不是代码缺陷）：")
    for skip_gate, skip_name, skip_reason in SKIP:
        print(f"  {skip_gate} {skip_name}\n    {skip_reason}")
if FAIL:
    print("\n失败明细：")
    for fail_gate, fail_name, fail_err in FAIL:
        print(f"  {fail_gate} {fail_name}\n    {fail_err}")
    sys.exit(1)
print("\ns3 / oss / hologres 均已真连并过门 C（边界见上方阻断项）")
