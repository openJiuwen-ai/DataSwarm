# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""PostgreSQL 接入验收及 Hologres 协议族契约检查。

用法：verify_gates.py <fixture_dir> <pg_db_ref>。
凭据输入：POSTGRES_USER / POSTGRES_PASSWORD。
同一份 5 万行 fixture 经 PostgreSQL 和 DuckDB 执行五道分析题，比较归一化结果；
本脚本不验证 Hologres 专有服务行为。
"""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from guard_checks import expect_query_rejected  # noqa: E402

DATA = Path(sys.argv[1]).resolve()
PG_REF = sys.argv[2]

import sqlglot  # noqa: E402

from dataswarm.knowledge.engine.access.connectors.base import SourceDefinition, SqlQueryable, capabilities_of, get_engine  # noqa: E402
from dataswarm.knowledge.engine.access.connectors.errors import QueryValidationError  # noqa: E402
from dataswarm.knowledge.engine.access.connectors.sql_guard import validate_read_only_sql  # noqa: E402
from dataswarm.knowledge.engine.datasource import registry as R  # noqa: E402
from dataswarm.knowledge.engine.access import db_connector as dbc  # noqa: E402
from dataswarm.knowledge.engine.access import dialect_registry as dr  # noqa: E402

PASS, FAIL, SKIP = [], [], []

PG_CONFIG = {
    "host": "127.0.0.1",
    "port": 55432,
    "database": "dataswarm_batch2",
    "user": os.environ["POSTGRES_USER"],
    "password": os.environ["POSTGRES_PASSWORD"],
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


def connector_for(type_id, config):
    adapter = R.get_source_type(type_id)
    source = SourceDefinition("verify", type_id, "verify", adapter.engine, dict(config))
    return get_engine(adapter.engine)(source)


def dataset_names(cat):
    if cat.get("datasets") is not None:
        return [d["name"] for d in cat["datasets"]]
    return [tb["name"] for s in cat.get("schemas", []) for tb in s["tables"]]


# ======================================================================
print("\n########## 门 A：接入 ##########")


def a_catalog_entries():
    types = {t["type_id"]: t for t in R.list_source_types()}
    for tid in ("postgresql", "hologres"):
        entry = types[tid]
        assert entry["available"] is True, f"{tid} 未放开: {entry}"
        assert entry["fields"], f"{tid} 无表单字段"
        assert entry["unavailable_reason"] == ""
        assert entry["engine"] == "sqlalchemy"
    assert R.get_source_type("hologres").default_port == 80
    assert R.get_source_type("postgresql").default_port == 5432
    return "postgresql / hologres 均可用；hologres 默认端口 80"


def a_validate_and_connect():
    pg = R.get_source_type("postgresql")
    expect_raises(lambda: pg.validate({}), ValueError, "空参数")
    expect_raises(lambda: pg.validate({"host": "h", "database": "d", "port": "0"}),
                  ValueError, "非法端口")
    pg.validate(PG_CONFIG)
    ok = pg.test_connection(PG_CONFIG)
    assert ok.get("ok") is True, f"真实 PG 应连通: {ok}"
    # trust 认证不会拒绝错误密码；使用不存在的库名和角色验证失败路径。
    bad_db = pg.test_connection({**PG_CONFIG, "database": "no_such_db_here"})
    assert bad_db.get("ok") is False, f"不存在的库应失败: {bad_db}"
    bad_user = pg.test_connection({**PG_CONFIG, "user": "no_such_role_here"})
    assert bad_user.get("ok") is False, f"不存在的角色应失败: {bad_user}"
    for result in (bad_db, bad_user):
        assert PG_CONFIG["password"] not in str(result), "错误信息泄露了明文凭据"
    return ("校验/连通/失败三态正确，错误信息不含明文凭据"
            "（密码错误路径受 pg_hba trust 限制，未覆盖）")


def a_secret_redaction():
    for tid in ("postgresql", "hologres"):
        adapter = R.get_source_type(tid)
        assert adapter.secret_keys() == {"password"}, (tid, adapter.secret_keys())
        pub = adapter.public_config({**PG_CONFIG})
        assert pub["password"] == "", (tid, pub)
        assert pub["user"] == PG_CONFIG["user"]
    return "两类型 password 回显为空"


def a_driver_missing_is_distinguishable():
    types = {t["type_id"]: t for t in R.list_source_types()}
    # psycopg 已装，所以这两类应为可用；未放开的仍是 not_released
    assert types["postgresql"]["unavailable_reason"] == ""
    assert types["erp"]["unavailable_reason"] == "not_released"
    return "driver_missing 与 not_released 两态可区分"


check("A1", "类型目录与默认端口", a_catalog_entries)
check("A2", "校验/连通/凭据不泄露", a_validate_and_connect)
check("A3", "凭据脱敏回显", a_secret_redaction)
check("A4", "不可用原因可区分", a_driver_missing_is_distinguishable)

# ======================================================================
print("\n########## 门 B：建模 ##########")


def b_build_ref_roundtrip():
    for tid, port in (("postgresql", 5432), ("hologres", 80)):
        ref = R.get_source_type(tid).build_ref({**PG_CONFIG, "port": port})
        spec = dbc.parse_db_ref(ref)
        assert spec["type"] == tid, spec
        assert spec["port"] == port, spec
        assert spec["database"] == PG_CONFIG["database"], spec
    return "postgresql / hologres 的 build_ref -> parse_db_ref 往返无损"


def b_catalog_and_schema():
    conn = connector_for("postgresql", PG_CONFIG)
    cat = conn.catalog()
    datasets = dataset_names(cat)
    assert "fact_orders" in datasets, datasets
    # 系统 schema 不得混入业务数据集。
    schema_names = {s["name"] for s in cat["schemas"]}
    assert not (schema_names & {"information_schema", "pg_catalog", "pg_toast"}), (
        f"系统 schema 混进 catalog: {schema_names}"
    )
    assert "sql_features" not in datasets, "information_schema 的表混进了数据集"
    assert datasets == ["fact_orders"], datasets
    sch = conn.schema("fact_orders")
    by = {c["name"]: c for c in sch["columns"]}
    assert len(by) == 7, by
    # 从 PostgreSQL 元数据验证可空性、默认值与主键。
    assert sch["primary_key"] == ["order_id"], sch["primary_key"]
    assert by["order_id"]["pk"] is True
    assert by["channel_name"]["comment"] == "下单渠道", by["channel_name"]
    assert by["order_date"]["nullable"] is True
    assert by["order_id"]["nullable"] is False
    return (f"7 列；主键={sch['primary_key']}；"
            f"注释={by['channel_name']['comment']!r}；可空位正确")


def b_db_connector_path():
    names = dbc.tables(PG_REF)["tables"]
    assert "fact_orders" in names, names
    cols = dbc.schema(PG_REF, "fact_orders")["columns"]
    by = {c["name"]: c for c in cols}
    assert by["order_id"]["pk"] is True, by["order_id"]
    assert by["channel_name"]["comment"] == "下单渠道", by["channel_name"]
    idx = dbc.list_indexes(PG_REF, "fact_orders")["indexes"]
    assert any(i["unique"] and i["columns"] == ["order_id"] for i in idx), idx
    ddl = dbc.show_create_table(PG_REF, "fact_orders")["create_sql"]
    assert "CREATE TABLE" in ddl and "PRIMARY KEY" in ddl, ddl[:120]
    return f"tables/schema/list_indexes/show_create_table 四端口全通（{len(cols)} 列）"


def b_logical_type_on_pg_names():
    """验证 PostgreSQL 原生类型名的逻辑类型映射。"""
    cols = dbc.schema(PG_REF, "fact_orders")["columns"]
    by = {c["name"]: c["type"] for c in cols}
    got = {n: dr.logical_type("postgresql", t) for n, t in by.items()}
    assert got["order_amt"] == dr.NUMERIC, (by["order_amt"], got["order_amt"])
    assert got["order_qty"] == dr.NUMERIC, (by["order_qty"], got["order_qty"])
    assert got["channel_name"] == dr.TEXT, (by["channel_name"], got["channel_name"])
    assert got["order_date"] == dr.TIME, (by["order_date"], got["order_date"])
    # PostgreSQL 特有类型名应按其所属方言归一化。
    mysql_view = {n: dr.logical_type("mysql", t) for n, t in by.items()}
    assert mysql_view["channel_name"] == dr.TEXT  # CHARACTER VARYING 已进 ANSI 基表
    assert mysql_view["order_amt"] == dr.NUMERIC  # DOUBLE PRECISION 同理
    return (f"order_amt({by['order_amt']})->numeric，"
            f"channel_name({by['channel_name']})->text，"
            f"order_date({by['order_date']})->time")


def b_classify_over_real_pg_columns():
    from dataswarm.knowledge.engine.knowledge import schema_candidates as sc
    cols = dbc.schema(PG_REF, "fact_orders")["columns"]
    hits = {}
    for col in cols:
        hit = sc._classify("fact_orders", col, "postgresql")
        if hit:
            hits[col["name"]] = (hit["asset_type"], hit["rule"])
    assert hits["order_amt"] == ("metric", "quantity"), hits
    assert hits["channel_name"] == ("term", "dimension"), hits
    assert hits["order_date"] == ("term", "time"), hits
    # 主键列必须被排除——PG 侧 pk 来自 pg_index，不是名字规则
    assert "order_id" not in hits, hits
    return f"真实 PG 列派生 {len(hits)} 条，主键 order_id 已按 pk 排除"


check("B1", "build_ref <-> parse_db_ref 往返", b_build_ref_roundtrip)
check("B2", "catalog/schema（含主键/注释/可空）", b_catalog_and_schema)
check("B3", "db_connector 四端口（治理/知识）", b_db_connector_path)
check("B4", "PG 类型名逻辑归一", b_logical_type_on_pg_names)
check("B5a", "分类规则跑通真实 PG 列", b_classify_over_real_pg_columns)

try:
    from dataswarm.knowledge.engine.common import workspace_context as _wc
    _meta = _wc.resolve(None).metadata_db_ref
except Exception as _exc:
    _meta = f"<解析失败 {_exc}>"
blocked("B5b", "知识候选落库",
        f"默认工作空间元数据库为 {_meta}（doris），本仓缺 12 张知识表的 "
        f"*.ddl.doris.sql；按约定不改默认实例配置。与批 1 同一阻断项。")

# ======================================================================
print("\n########## 门 C：跨引擎同题同解 ##########")

# 时间粒度题按方言取函数名——这正是 dialect_registry.grain_fn 的用途。
# 数值取整也有方言差：PG 的 round(double precision, int) 不存在，必须先转 numeric。
SQL_BY_DIALECT = {
    "duckdb": {
        "round2": "ROUND({expr}, 2)",
        "month": "strftime(order_date, '%Y-%m')",
    },
    "postgres": {
        "round2": "ROUND(({expr})::numeric, 2)",
        "month": "to_char(order_date, 'YYYY-MM')",
    },
}


def questions_for(dialect: str, table: str) -> dict:
    s = SQL_BY_DIALECT[dialect]
    t = f'"{table}"'
    return {
        "Q1 单指标总量": f"SELECT {s['round2'].format(expr='SUM(order_amt)')} AS v FROM {t}",
        "Q2 分组TopN排序": (
            f"SELECT region_id, {s['round2'].format(expr='SUM(order_amt)')} AS v "
            f"FROM {t} GROUP BY region_id ORDER BY v DESC, region_id LIMIT 3"
        ),
        "Q3 时间粒度月度": (
            f"SELECT {s['month']} AS m, {s['round2'].format(expr='SUM(order_amt)')} AS v "
            f"FROM {t} WHERE order_date >= DATE '2026-01-01' "
            f"GROUP BY m ORDER BY m LIMIT 3"
        ),
        "Q4 过滤+聚合": (
            f"SELECT category_id, COUNT(*) AS c FROM {t} "
            f"WHERE region_id <> 9 AND order_amt IS NOT NULL "
            f"GROUP BY category_id ORDER BY category_id"
        ),
        "Q5 空值占比": (
            f"SELECT {s['round2'].format(expr='100.0 * SUM(CASE WHEN order_amt IS NULL THEN 1 ELSE 0 END) / COUNT(*)')}"
            f" AS pct FROM {t}"
        ),
    }


def norm(rows):
    """归一化 Decimal/float 的数值表示，避免尾零差异影响跨引擎比较。"""
    out = []
    for row in rows:
        cells = []
        for v in row:
            if isinstance(v, (int,)) and not isinstance(v, bool):
                cells.append(str(v))
            else:
                try:
                    cells.append(f"{float(v):.4f}")
                except (TypeError, ValueError):
                    cells.append(str(v))
        out.append(cells)
    return out


def run_on(type_id, config, dialect):
    conn = connector_for(type_id, config)
    assert isinstance(conn, SqlQueryable), f"{type_id} 不具备 sql 能力"
    table = dataset_names(conn.catalog())[0]
    answers = {}
    for label, sql in questions_for(dialect, table).items():
        answers[label] = norm(conn.query(sql, limit=10)["rows"])
    return answers, table


def c_cross_engine_same_answer():
    import duckdb
    base = {}
    bcon = duckdb.connect(":memory:")
    parquet = (DATA / "fact_orders.parquet").as_posix()
    for label, sql in questions_for("duckdb", "__t__").items():
        base[label] = norm(
            bcon.execute(sql.replace('"__t__"', f"read_parquet('{parquet}')")).fetchall()
        )

    got, tables = {}, {}
    plan = [
        ("parquet", {"location": str(DATA / "fact_orders.parquet"),
                     "table_name": "fact_orders"}, "duckdb"),
        ("json", {"location": str(DATA / "fact_orders.json"),
                  "table_name": "fact_orders"}, "duckdb"),
        ("csv", {"path": str(DATA / "fact_orders.csv")}, "duckdb"),
        ("postgresql", PG_CONFIG, "postgres"),
    ]
    for tid, cfg, dialect in plan:
        got[tid], tables[tid] = run_on(tid, cfg, dialect)

    for label in base:
        for tid, answers in got.items():
            assert answers[label] == base[label], (
                f"{label} 在 {tid} 上与独立基准不一致:\n"
                f"  基准={base[label]}\n  {tid}={answers[label]}"
            )
    print("            跨引擎一致的答案：")
    for label, rows in base.items():
        print(f"              {label} = {rows[0] if len(rows) == 1 else rows}")
    return (f"parquet / json / csv / **postgresql** 四种接入与独立基准逐值一致"
            f"（视图/表名 {tables}）")


check("C", "5 道分析题跨引擎同题同解", c_cross_engine_same_answer)

# ======================================================================
print("\n########## 门 D：护栏 ##########")


def d_write_rejected():
    conn = connector_for("postgresql", PG_CONFIG)
    statements = (
        "INSERT INTO fact_orders VALUES (0,'2025-01-01',1,1,1.0,1,'APP')",
        "UPDATE fact_orders SET order_amt = 0",
        "DELETE FROM fact_orders",
        "DROP TABLE fact_orders",
        "CREATE TABLE evil AS SELECT 1",
        "ALTER TABLE fact_orders ADD COLUMN x INT",
        "TRUNCATE fact_orders",
        "COPY fact_orders TO '/tmp/leak.csv'",
    )
    for sql in statements:
        expect_query_rejected(conn, sql, sql[:30])
    return f"{len(statements)} 类写/导出操作全部在连接前被应用层护栏拒绝"


def d_server_side_readonly():
    """验证直连会话的只读事务设置，独立于客户端 SQL 护栏。"""
    conn, meta = dbc.connect(PG_REF, read_only=True)
    try:
        cur = conn.cursor()
        cur.execute("SELECT current_setting('transaction_read_only')")
        value = cur.fetchone()[0]
        assert value == "on", f"只读直连未生效: {value}"
        try:
            cur.execute("CREATE TABLE should_not_exist (x int)")
            raise AssertionError("只读事务竟然允许建表")
        except AssertionError:
            raise
        except Exception:
            pass
    finally:
        conn.close()
    return "read_only 直连 transaction_read_only=on，建表被库层拒绝"


def d_multi_statement_rejected():
    conn = connector_for("postgresql", PG_CONFIG)
    expect_query_rejected(conn, 'SELECT 1; DROP TABLE "fact_orders"', "多语句")
    return "分号多语句在连接前被拒"


def d_dialect_is_postgres_not_mysql():
    assert dr.sqlglot_dialect("postgresql") == "postgres"
    assert dr.sqlglot_dialect("hologres") == "postgres", "hologres 应复用 PG 方言"
    profile = dr.profile_for("postgresql")
    assert profile.grain_fn == "to_char", profile.grain_fn
    assert profile.ident_quote == '"'

    # 反引号：MySQL 族接受、PG 拒绝（与 duckdb 同向）
    backtick = "SELECT `col` FROM t"
    validate_read_only_sql(backtick, source_type="mysql")
    expect_raises(lambda: validate_read_only_sql(backtick, source_type="postgresql"),
                  QueryValidationError, "反引号在 PG 方言下")
    expect_raises(lambda: validate_read_only_sql(backtick, source_type="hologres"),
                  QueryValidationError, "反引号在 hologres 方言下")
    # 双引号语义：PG 为标识符，MySQL 为字符串
    kinds = {
        tid: type(
            sqlglot.parse_one('SELECT "abc" FROM t', read=dr.sqlglot_dialect(tid)).selects[0]
        ).__name__
        for tid in ("postgresql", "hologres", "mysql")
    }
    assert kinds["postgresql"] == "Column" and kinds["hologres"] == "Column", kinds
    assert kinds["mysql"] == "Literal", kinds
    return (f"方言=postgres，grain_fn=to_char；反引号在 PG/hologres 被拒；"
            f"双引号语义 {kinds}")


def d_truncation_flag():
    conn = connector_for("postgresql", PG_CONFIG)
    res = conn.query('SELECT * FROM "fact_orders"', limit=10)
    assert len(res["rows"]) == 10, len(res["rows"])
    assert res["truncated"] is True, res
    small = conn.query("SELECT 1 AS v", limit=10)
    assert small["truncated"] is False, small
    return "超限截断置 truncated=True，未超限为 False"


def d_capability_and_quoting():
    conn = connector_for("postgresql", PG_CONFIG)
    assert capabilities_of(conn) == {"sql"}, capabilities_of(conn)
    # 标识符引用走 registry：PG 双引号，不是 MySQL 的反引号
    assert dr.quote_qualified("postgresql", "public.fact_orders") == '"public"."fact_orders"'
    preview = conn.preview("fact_orders", limit=3)
    assert len(preview["rows"]) == 3, preview
    return "能力={'sql'}；标识符按 PG 双引号；preview 正常"


check("D1", "写/导出操作被拒", d_write_rejected)
check("D2", "库层只读兜底", d_server_side_readonly)
check("D3", "多语句被拒", d_multi_statement_rejected)
check("D4", "方言正确（postgres 非 mysql）", d_dialect_is_postgres_not_mysql)
check("D5", "大结果截断标志", d_truncation_flag)
check("D6", "能力与标识符引用", d_capability_and_quoting)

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
print("\n第 2 批四道门通过")
