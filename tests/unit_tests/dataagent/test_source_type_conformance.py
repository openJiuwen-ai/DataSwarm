# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""数据源注册表、连接引擎和引用编解码的契约回归。

按类型检查表单字段、方言、引擎、凭据标注及依赖声明，避免接入配置保存后
才发现治理或查询链路缺失。available 由发布状态与驱动状态共同决定；
未开放类型仅保留目录占位。本文件不替代真实实例验收。
"""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from dataswarm.knowledge.engine.access.connectors import base as connector_base
from dataswarm.knowledge.engine.datasource import registry as R
from dataswarm.knowledge.engine.access import dialect_registry as dr

#: 前端按 category 分组渲染（SourceTypeCascader / SourceTypeDialog 的 CATEGORY_ORDER）。
#: 未知分类会落入 other；显式检查可避免新增类型出现在错误分组。
KNOWN_CATEGORIES = {"relational", "nosql", "file", "api", "message", "other"}

ALL_TYPES = R.list_source_types()
AVAILABLE_IDS = [t["type_id"] for t in ALL_TYPES if t["available"]]
PLANNED_IDS = [t["type_id"] for t in ALL_TYPES if not t["available"]]
BY_ID = {t["type_id"]: t for t in ALL_TYPES}


def test_registry_is_not_empty_and_ids_unique():
    assert ALL_TYPES, "注册表为空——registry 导入副作用没跑到"
    ids = [t["type_id"] for t in ALL_TYPES]
    assert len(ids) == len(set(ids)), f"type_id 重复: {ids}"


def test_available_set_matches_released_batches():
    """驱动齐备时可用集合为基线 4 种与扩展 14 种。

    新增开放类型须显式更新契约；真实实例、兼容对端和结构验收的区别见 README。
    """
    expected = [
        # 基线
        "csv",
        "doris",
        "excel",
        "mysql",
        # 文件与对象存储
        "parquet",
        "json",
        "s3",
        "oss",
        "duckdb",
        # PostgreSQL 线协议族
        "postgresql",
        "hologres",
        # 远端文件暂存后交 DuckDB
        "ftp",
        # 非 SQL 存储采样物化
        "mongodb",
        # DDL 只建模，不执行数据查询
        "ddl",
        # Redis / HBase / HDFS / SQL Server 的实例证据见验收 README
        "redis",
        "hbase",
        "hdfs",
        "sqlserver",
        # 本仓本地特性：SQLite 单文件源（源仓无此类型），驱动即核心依赖
        "sqlite",
    ]
    assert sorted(AVAILABLE_IDS) == sorted(expected)


def test_manual_semantic_collection_catalog():
    assert {t["type_id"] for t in ALL_TYPES if "semantic_collection" in t["capabilities"]} == {
        t["type_id"] for t in ALL_TYPES if R.get_source_type(t["type_id"]).released
    }


@pytest.mark.parametrize("type_id", ALL_TYPES and [t["type_id"] for t in ALL_TYPES])
def test_availability_is_two_dimensional(type_id):
    """``available = released and 驱动齐备``，且不可用必须给出可区分的原因。

    安装驱动不能开放 released=False 的类型；此时仍须报告 not_released。
    """
    adapter = R.get_source_type(type_id)
    entry = BY_ID[type_id]
    assert entry["available"] == (adapter.released and not adapter.missing_requirements)
    if entry["available"]:
        assert entry["unavailable_reason"] == ""
    else:
        reason = entry["unavailable_reason"]
        assert reason == "not_released" or reason.startswith("driver_missing:"), (
            f"{type_id} 的 unavailable_reason={reason!r} 无法区分「还没验收」与「装上就行」"
        )


def test_driver_missing_is_reported_separately_from_not_released():
    """驱动缺失与未验收是两条不同的路径，前端引导不同。"""

    class NeedsGhostDriver(R.SourceTypeAdapter):
        type_id = "probe-ghost-driver"
        label = "Probe"
        released = True
        requires = ("a_module_that_does_not_exist_anywhere",)

        def validate(self, params): ...

        def build_ref(self, config):
            return ""

        def test_connection(self, config):
            return {"ok": False}

    probe = NeedsGhostDriver()
    assert probe.available is False
    assert probe.unavailable_reason == ("driver_missing:a_module_that_does_not_exist_anywhere")


@pytest.mark.parametrize("type_id", [t["type_id"] for t in ALL_TYPES])
def test_every_type_declares_catalog_basics(type_id):
    entry = BY_ID[type_id]
    assert entry["type_id"], "type_id 不能为空"
    assert entry["label"], f"{type_id} 缺 label（前端类型弹窗直接显示它）"
    assert entry["category"] in KNOWN_CATEGORIES, (
        f"{type_id} 的 category={entry['category']!r} 不在前端已知分组内，会被静默归到 other"
    )
    assert isinstance(entry["fields"], list)
    assert isinstance(entry["available"], bool)


# ==========================================================================
# 已放开类型的契约
# ==========================================================================
@pytest.mark.parametrize("type_id", AVAILABLE_IDS)
def test_available_type_declares_form_fields(type_id):
    """已放开的类型必须有表单字段——前端按此动态渲染，空字段等于无法填写。"""
    fields = BY_ID[type_id]["fields"]
    assert fields, f"{type_id} 已放开但 fields 为空，前端渲染不出表单"
    for field in fields:
        assert field["key"], f"{type_id} 有字段缺 key"
        assert field["label"], f"{type_id}.{field['key']} 缺 label"
        assert field["input_type"] in {"text", "number", "password"}, (
            f"{type_id}.{field['key']} 的 input_type={field['input_type']!r} 前端不认"
        )


#: DDL 仅提供结构；解析方言来自源配置，无需注册执行 SQL 的方言档。
METADATA_ONLY_IDS = {"ddl"}


@pytest.mark.parametrize("type_id", AVAILABLE_IDS)
def test_available_type_has_dialect_profile(type_id):
    """可执行 SQL 的类型必须声明方言，供只读校验和知识候选派生使用。

    DDL 没有数据执行能力，豁免执行方言检查，但不得声明 sql_query。
    """
    if type_id in METADATA_ONLY_IDS:
        entry = BY_ID[type_id]
        assert "sql_query" not in entry["capabilities"], (
            f"{type_id} 被当作 metadata_only 豁免方言档，但它声明了 sql_query——二者矛盾，必须补方言档"
        )
        pytest.skip(f"{type_id} 不执行 SQL，方言档不适用")
    assert dr.is_registered(type_id), (
        f"{type_id} 已放开但 dialect_registry 查不到方言档；"
        f"sql_guard 会因此无法确定解析方言。已注册: {dr.registered_dialects()}"
    )
    profile = dr.profile_for(type_id)
    assert profile.sqlglot_dialect, f"{type_id} 的 sqlglot_dialect 为空"
    assert profile.grain_fn, f"{type_id} 缺 grain_fn，指标时间粒度无法组装"
    assert profile.type_aliases, f"{type_id} 的 type_aliases 为空，knowledge 候选派生会整库漏派生"


@pytest.mark.parametrize("type_id", AVAILABLE_IDS)
def test_available_type_engine_is_resolvable(type_id):
    """开放类型的连接引擎必须可解析，避免首次查询才暴露注册缺失。"""
    engine = R.get_source_type(type_id).engine
    assert engine, f"{type_id} 没声明 engine"
    connector_cls = connector_base.get_engine(engine)
    assert issubclass(connector_cls, connector_base.Connector)


@pytest.mark.parametrize("type_id", AVAILABLE_IDS)
def test_secret_fields_are_redacted_on_readback(type_id):
    """密文字段必须被 public_config 脱敏——列表页/编辑回显不能带出凭据。"""
    adapter = R.get_source_type(type_id)
    secret_keys = adapter.secret_keys()
    declared = {f["key"] for f in BY_ID[type_id]["fields"] if f["secret"]}
    assert secret_keys == declared, f"{type_id} 的 secret_keys 与 fields 声明不一致"
    if not secret_keys:
        return
    probe = {key: "s3cret-value" for key in secret_keys}
    probe["host"] = "example.internal"
    public = adapter.public_config(probe)
    for key in secret_keys:
        assert public[key] == "", f"{type_id}.{key} 未被脱敏"
    assert public["host"] == "example.internal", "非密文字段不应被改写"


# ==========================================================================
# 规划中类型的契约
# ==========================================================================
@pytest.mark.parametrize("type_id", PLANNED_IDS)
def test_planned_type_refuses_creation(type_id):
    """不可用类型须拒绝空配置，且连接测试不得返回成功。"""
    adapter = R.get_source_type(type_id)
    assert adapter.available is False
    with pytest.raises(ValueError):
        adapter.validate({})
    result = adapter.test_connection({})
    assert result.get("ok") is False, f"{type_id} 未放开却报告连接成功"


def test_planned_count_matches_plan_scope():
    """目录保留基线 4 类、扩展 14 类、本地 sqlite 1 类及未开放占位 11 类。

    available 依赖 ds-* 驱动装入环境（build venv 需 `uv pip install` 对应
    ds-postgres/ds-sqlserver/ds-mongodb/ds-hbase/ds-ftp 组），缺驱动时相应类型
    落入 planned 并在本哨兵处失败——这是设计行为：契约要求完整驱动环境。
    """
    assert len(ALL_TYPES) == 30
    assert len(AVAILABLE_IDS) == 19
    assert len(PLANNED_IDS) == 11


# ==========================================================================
# 能力协议
# ==========================================================================
def test_capability_split_actually_discriminates():
    """能力协议按方法存在性判定，所以 query/preview 不能留在基类上做占位。

    基类若提供 query 占位，所有连接器都会被误判为支持 SQL。
    """
    assert not hasattr(connector_base.Connector, "query"), (
        "Connector 基类不应有 query——见 connectors/base.py 模块 docstring"
    )
    assert not hasattr(connector_base.Connector, "preview"), "Connector 基类不应有 preview"

    class ScanOnly(connector_base.Connector):
        engine = "probe-scan-only"

        def infer_schema(self, dataset, sample=1000):
            return {}

        def scan(self, dataset, filters=None, projection=None, limit=100):
            return {}

    probe = ScanOnly()
    assert connector_base.capabilities_of(probe) == {"scan"}
    assert not isinstance(probe, connector_base.SqlQueryable)


def test_registered_engines_are_connector_subclasses():
    engines = connector_base.registered_engines()
    # 注册检查覆盖直接查询、暂存、采样和仅结构引擎。
    for name in ("sqlalchemy", "duckdb", "staged", "sampled", "schema_only"):
        assert name in engines, engines
    for name in engines:
        assert issubclass(connector_base.get_engine(name), connector_base.Connector)


def test_unknown_engine_raises_with_registered_list():
    with pytest.raises(ValueError) as excinfo:
        connector_base.get_engine("no-such-engine")
    assert "registered" in str(excinfo.value)


# ==========================================================================
# db-ref codec 注册表
# ==========================================================================
def test_ref_codec_registry_covers_every_db_ref_scheme():
    """每个 parse_db_ref 支持的 scheme 都要有 codec。

    漏注册的症状不是报错而是静默降级：治理 / 血缘 / 知识候选派生走的是
    db_connector.tables/schema，接不上时表现为「数据源建好了但知识候选一条没有」。
    """
    from dataswarm.knowledge.engine.access import ref_codec as rc

    schemes = rc.registered_schemes()
    assert {
        "sqlite",
        "mysql",
        "doris",
        "duckdb",
        # PostgreSQL 线协议族；postgres 是 libpq 短 scheme 别名。
        "postgresql",
        "postgres",
        "hologres",
    } <= set(schemes), schemes
    # 走池与自管 I/O 两类都存在，且不重叠
    pooled, self_managed = set(rc.pooled_schemes()), set(rc.self_managed_schemes())
    assert pooled and self_managed
    assert not (pooled & self_managed)
    assert pooled | self_managed == set(schemes)


@pytest.mark.parametrize("scheme", ["sqlite", "mysql", "doris", "postgresql", "hologres"])
def test_pooled_codec_implements_metadata_ports(scheme):
    """连接池 codec 须提供目录 SQL 与行映射，供 tables/schema 统一调用。"""
    from dataswarm.knowledge.engine.access import ref_codec as rc

    codec = rc.codec_for(scheme)
    assert codec.uses_pool is True
    assert codec.tables_sql()
    assert codec.describe_sql("t")
    assert codec.map_tables([("a",), ("b",)]) == ["a", "b"]
    # 多步游标端口也必须实现（SQLite 读索引是两轮交互）
    assert callable(codec.read_indexes)
    assert callable(codec.read_create_sql)


def test_self_managed_codec_implements_io_ports():
    from dataswarm.knowledge.engine.access import ref_codec as rc

    codec = rc.codec_for("duckdb")
    assert codec.uses_pool is False
    # 文件源是 VIEW：无索引语义、无持久 DDL，默认实现即可
    assert codec.indexes({}) == []
    assert codec.create_sql({}) == ""


def test_unknown_scheme_names_the_registry_in_its_error():
    from dataswarm.knowledge.engine.access import db_connector as dbc
    from dataswarm.knowledge.engine.access import ref_codec as rc

    # 使用未注册的 scheme，验证未知引用不会被其他 codec 接管。
    with pytest.raises(ValueError) as excinfo:
        dbc.parse_db_ref("cassandra://h/db")
    message = str(excinfo.value)
    assert "cassandra" in message
    assert "RefCodec" in message, "错误信息要指出该注册 codec，否则排查无方向"
    assert not rc.is_registered("cassandra")


def test_codec_registry_is_usable_without_importing_db_connector(tmp_path):
    """只 import ref_codec 也必须看到内置 codec。

    内置 codec 定义在 db_connector 里、靠 import 副作用注册。若不补这次 import，
    只导入 ref_codec 的调用方会看到空注册表，报的是「不支持的 scheme」——
    那是假报错，排查方向完全错（会去找「为什么 sqlite 没注册」）。
    用子进程验证，避免本进程已 import 过 db_connector 而让断言失去意义。
    """
    import subprocess
    import sys
    import textwrap

    script = textwrap.dedent(
        """
        import sys
        from dataswarm.knowledge.engine.access import ref_codec as rc
        assert "dataswarm.knowledge.engine.access.db_connector" not in sys.modules, "前置条件不成立"
        schemes = rc.registered_schemes()
        assert {"sqlite", "mysql", "doris", "duckdb", "postgresql"} <= set(schemes), schemes
        assert rc.codec_for("sqlite").uses_pool is True
        print("OK")
        """
    )
    proc = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
    assert "OK" in proc.stdout


@pytest.mark.parametrize(
    "scheme,hook",
    [("sqlite", "post_connect"), ("doris", "session_setup")],
)
def test_connection_tweaks_live_in_codecs(scheme, hook):
    """驱动级/会话级调整必须落在 codec 上，不再散在 db_connector 的类型分支里。

    PostgreSQL 的 ``SET search_path`` 与 Doris 的 ``enable_insert_strict``
    均通过会话钩子设置，避免连接层按数据库类型维护分支。
    """
    from dataswarm.knowledge.engine.access import ref_codec as rc

    codec = rc.codec_for(scheme)
    assert getattr(type(codec), hook) is not getattr(rc.RefCodec, hook), (
        f"{scheme} codec 未覆盖 {hook}，说明该调整还留在 db_connector 的分支里"
    )


def test_doris_session_setup_only_applies_to_writes():
    """只读会话不该改 Doris 的插入严格性（原实现只在写路径里设）。"""
    from dataswarm.knowledge.engine.access import ref_codec as rc

    executed: list[str] = []

    class _Cur:
        def execute(self, sql):
            executed.append(sql)

    rc.codec_for("doris").session_setup(_Cur(), read_only=True)
    assert executed == []
    rc.codec_for("doris").session_setup(_Cur(), read_only=False)
    assert executed == ["SET enable_insert_strict = false"]


def test_new_type_needs_no_db_connector_edit(tmp_path):
    """注册 codec 后，引用解析与元数据操作由统一入口分发。

    使用临时 SQLite 文件验证 parse_db_ref、tables、schema、list_indexes 和
    show_create_table，无需修改 db_connector 或启动外部数据库。
    """
    import sqlite3

    from dataswarm.knowledge.engine.access import db_connector as dbc
    from dataswarm.knowledge.engine.access import ref_codec as rc

    db_path = tmp_path / "probe.db"
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE sales (id INTEGER PRIMARY KEY, amt REAL, note TEXT)")
    conn.execute("CREATE INDEX idx_sales_amt ON sales(amt)")
    conn.commit()
    conn.close()

    scheme = "probedb"
    assert not rc.is_registered(scheme)

    # 外部类型注册：复用 sqlite 族的连接与目录逻辑，只换 scheme
    @rc.register_ref_codec
    class ProbeRefCodec(dbc.SqliteRefCodec):
        scheme = "probedb"
        dialect = "sqlite"

    try:
        ref = f"{scheme}://{db_path.as_posix()}"

        spec = dbc.parse_db_ref(ref)
        assert spec["type"] == scheme, spec

        listed = dbc.tables(ref)
        assert "sales" in listed["tables"], listed

        described = dbc.schema(ref, "sales")
        cols = {c["name"]: c for c in described["columns"]}
        assert set(cols) == {"id", "amt", "note"}, cols
        assert cols["id"]["pk"] is True

        indexes = dbc.list_indexes(ref, "sales")
        assert any(i["name"] == "idx_sales_amt" for i in indexes["indexes"]), indexes

        created = dbc.show_create_table(ref, "sales")
        assert "CREATE TABLE" in created["create_sql"].upper(), created
    finally:
        rc._CODECS.pop(scheme, None)
        dbc.close_all()

    assert not rc.is_registered(scheme), "测试后未清理注册表，会污染其他用例"


# ==========================================================================
# schema 统一结构：主键 / 注释 / 分区列（0-B2 配套尾项）
# ==========================================================================
def test_build_schema_carries_pk_comment_and_partition():
    out = connector_base.build_schema(
        source_id="s",
        dataset="orders",
        schema_name="public",
        columns=[
            {"name": "id", "type": "bigint", "nullable": False, "pk": True},
            {"name": "ds", "type": "date", "comment": "分区日期"},
            {"name": "amt", "type": "double"},
        ],
    )
    assert out["primary_key"] == ["id"]
    assert out["partition_key"] == "ds"
    by = {c["name"]: c for c in out["columns"]}
    assert by["ds"]["is_partition"] is True
    assert by["ds"]["comment"] == "分区日期"
    assert by["amt"]["is_partition"] is False
    assert by["amt"]["pk"] is False
    # 原有四个键必须保留（调用方与前端按名取值）
    for column in out["columns"]:
        assert {"name", "type", "nullable", "default"} <= set(column)


@pytest.mark.parametrize(
    "names,expected",
    [
        (["ds", "amt"], "ds"),
        (["DT", "amt"], "DT"),  # 大小写不敏感，返回原始列名
        (["stat_date"], "stat_date"),
        (["data_date"], "data_date"),
        (["order_date", "amt"], None),  # 不在候选名里就不猜
        ([], None),
    ],
)
def test_detect_partition_key(names, expected):
    assert connector_base.detect_partition_key(names) == expected


def test_both_engines_build_schema_through_the_helper():
    """两个引擎的 schema() 都必须经 build_schema，否则主键/注释/分区列又会各丢一套。"""
    import inspect as _inspect

    from dataswarm.knowledge.engine.access.connectors.duckdb_connector import DuckDBConnector
    from dataswarm.knowledge.engine.access.connectors.sqlalchemy_connector import SQLAlchemyConnector

    for cls in (DuckDBConnector, SQLAlchemyConnector):
        assert "build_schema(" in _inspect.getsource(cls.schema), cls.__name__


@pytest.mark.parametrize("scheme", ["sqlite", "mysql", "doris", "postgresql"])
def test_codec_map_columns_emits_pk(scheme):
    """所有族的列映射都要给 ``pk``。

    回归锁：MySQL/Doris 原本只回 ``key``，而 knowledge/schema_candidates._is_pk
    读的是 ``pk``——主键列因此恒判为非主键、漏进术语候选。Doris 是已放开类型，
    这是实打实的线上行为，不是假设。
    """
    from dataswarm.knowledge.engine.access import ref_codec as rc

    rows = {
        "sqlite": [(0, "id", "INTEGER", 1, None, 1)],
        "mysql": [("id", "int", "NO", "PRI", None, "")],
        "doris": [("id", "int", "NO", "PRI", None, "")],
        # PG 的 describe_sql 回 6 列：name/type/is_nullable/default/comment/is_pk
        "postgresql": [("id", "bigint", "NO", None, "", True)],
    }[scheme]
    columns = rc.codec_for(scheme).map_columns(rows)
    assert columns[0]["pk"] is True, columns


def test_primary_key_column_is_excluded_from_knowledge_candidates():
    """主键标记经 codec 映射后仍排除知识候选，普通文本列作为维度列交给模型判断。"""
    from dataswarm.knowledge.engine.knowledge import schema_candidates as sc
    from dataswarm.knowledge.engine.access import ref_codec as rc

    rows = [
        ("user_email", "varchar(64)", "NO", "PRI", None, ""),
        ("channel_name", "varchar(16)", "YES", "", None, ""),
    ]
    columns = {c["name"]: c for c in rc.codec_for("mysql").map_columns(rows)}
    assert sc.column_kind(columns["user_email"], "mysql") is None, "主键列不该参与候选"
    assert sc.column_kind(columns["channel_name"], "mysql") == "dimension"


# ==========================================================================
# 可选驱动的安装契约
# ==========================================================================
def test_every_declared_requirement_has_an_install_path():
    """每个 ``requires`` 的模块都要能装上：在核心依赖里，或有对应的 ds-* extra。

    否则前端会提示 ``driver_missing:xxx`` 而用户无从安装——声明了依赖却没给
    安装路径，比不声明更糟。
    """
    import tomllib

    root = Path(__file__).resolve().parents[3]
    data = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    project = data["project"]
    specs = list(project.get("dependencies") or [])
    for name, group in (project.get("optional-dependencies") or {}).items():
        if name.startswith("ds-"):
            specs.extend(group)
    blob = " ".join(specs).lower()

    def candidates(module: str) -> set[str]:
        """规范化模块路径，兼容发行包名中的点、下划线和连字符。"""
        low = module.lower()
        return {low, low.replace(".", "-"), low.replace(".", "_"), low.replace("_", "-"), low.split(".")[0]}

    required = {m for t in ALL_TYPES for m in R.get_source_type(t["type_id"]).requires}
    assert required, "没有任何类型声明 requires，断言会空转"
    missing = [m for m in sorted(required) if not any(c in blob for c in candidates(m))]
    assert not missing, (
        f"这些模块被 requires 声明但核心依赖与 ds-* extra 都没有，用户看到 driver_missing 却装不上: {missing}"
    )


def test_driver_extras_stay_out_of_core_dependencies():
    """新增驱动保持选装，默认安装不引入额外 SDK 和系统驱动要求。"""
    import tomllib

    root = Path(__file__).resolve().parents[3]
    data = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    core = " ".join(data["project"].get("dependencies") or []).lower()
    for forbidden in ("psycopg", "pyodbc", "pymongo", "happybase"):
        assert forbidden not in core, f"{forbidden} 不应进核心依赖"


def test_all_driver_extra_references_this_distribution():
    """ds-all 只能聚合当前发行包的 extra，避免安装另一个同名模块包。"""
    import tomllib

    from packaging.requirements import Requirement
    from packaging.utils import canonicalize_name

    root = Path(__file__).resolve().parents[3]
    project = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    groups = project["optional-dependencies"]
    requirements = [Requirement(spec) for spec in groups["ds-all"]]
    assert requirements
    included = set()
    for requirement in requirements:
        assert canonicalize_name(requirement.name) == canonicalize_name(project["name"])
        assert requirement.url is None
        assert requirement.extras
        assert requirement.extras <= groups.keys()
        included.update(requirement.extras)
    # SQL Server 的系统 ODBC 驱动需单独安装；其他 ds-* 组均由 ds-all 覆盖。
    assert included == {name for name in groups if name.startswith("ds-")} - {"ds-all", "ds-sqlserver"}


@pytest.mark.parametrize("scheme", sorted(__import__("dataswarm.knowledge.engine.access.ref_codec", fromlist=["x"]).pooled_schemes()))
def test_catalog_sql_parses_under_its_own_dialect(scheme):
    """每个走池 codec 手写的目录 SQL，必须能被它自己的方言解析。

    解析检查能发现拼写与语法问题，不能证明数据字典视图、字段位置和权限正确；
    这些语义仍需真实实例验收，具体环境边界见验收 README。
    """
    import sqlglot

    from dataswarm.knowledge.engine.access import ref_codec as rc

    codec = rc.codec_for(scheme)
    dialect = dr.sqlglot_dialect(codec.dialect)
    for label, sql in (
        ("tables_sql", codec.tables_sql()),
        ("describe_sql", codec.describe_sql("FACT_ORDERS")),
    ):
        try:
            sqlglot.parse_one(sql, read=dialect)
        except Exception as exc:  # noqa: BLE001
            raise AssertionError(f"{scheme}.{label} 在 {dialect} 方言下解析失败: {exc}\nSQL: {sql[:200]}") from exc


def test_unreleased_types_are_placeholders():
    """未开放类型仅声明目录占位，必须拒绝构造引用。"""
    assert len(PLANNED_IDS) == 11
    for type_id in PLANNED_IDS:
        assert BY_ID[type_id]["fields"] == []
        adapter = R.get_source_type(type_id)
        with pytest.raises(ValueError):
            adapter.build_ref({})


def test_dialect_of_every_codec_is_registered():
    """codec 声明的方言必须在 dialect_registry 里查得到（两个注册表不能脱钩）。"""
    from dataswarm.knowledge.engine.access import ref_codec as rc

    for scheme in rc.registered_schemes():
        codec = rc.codec_for(scheme)
        assert codec.dialect, f"{scheme} codec 未声明 dialect"
        assert dr.is_registered(codec.dialect), f"{scheme} codec 的 dialect={codec.dialect!r} 不在 dialect_registry"


# ==========================================================================
# catalog 统一结构
# ==========================================================================
def test_build_catalog_emits_both_flat_and_grouped_views():
    out = connector_base.build_catalog(
        source_id="s",
        engine="sqlalchemy",
        datasets=[
            {"name": "orders", "schema": "public", "type": "table"},
            {"name": "users", "schema": "public", "type": "table"},
            {"name": "audit", "schema": "ops", "type": "view"},
        ],
    )
    assert sorted(out) == ["datasets", "engine", "schemas", "source_id"]
    assert [d["name"] for d in out["datasets"]] == ["orders", "users", "audit"]
    grouped = {s["name"]: [t["name"] for t in s["tables"]] for s in out["schemas"]}
    assert grouped == {"public": ["orders", "users"], "ops": ["audit"]}


def test_build_catalog_handles_schemaless_file_sources():
    out = connector_base.build_catalog(
        source_id="s",
        engine="duckdb",
        datasets=[{"name": "fact", "schema": None, "type": "file", "format": "parquet"}],
    )
    assert out["datasets"][0]["format"] == "parquet"
    assert out["schemas"] == [{"name": "", "tables": [{"name": "fact", "type": "file"}]}]


def test_both_engines_agree_on_catalog_keys():
    """两个引擎均使用 build_catalog，保持 schemas / datasets 返回结构一致。"""
    import inspect as _inspect

    from dataswarm.knowledge.engine.access.connectors.duckdb_connector import DuckDBConnector
    from dataswarm.knowledge.engine.access.connectors.sqlalchemy_connector import SQLAlchemyConnector

    for cls in (DuckDBConnector, SQLAlchemyConnector):
        src = _inspect.getsource(cls.catalog)
        assert "build_catalog(" in src, f"{cls.__name__}.catalog 未经 build_catalog 构造，两引擎会再次各走一套形态"


# ==========================================================================
# 远端文件暂存引擎
# ==========================================================================


def test_staged_engine_delegates_rather_than_reimplements():
    """staged 连接器的 SQL 能力必须是**委托**得来，不是自己重写一套。

    它把暂存后的本地路径交给 DuckDBConnector，于是方言、只读护栏、截断行为
    全部复用。若有人日后在 staged 里自己写 query，这条会提醒他为什么不该。
    """
    import inspect as _inspect

    from dataswarm.knowledge.engine.access.connectors import staged_connector as sc

    assert connector_base.get_engine("staged") is sc.StagedFileConnector
    src = _inspect.getsource(sc.StagedFileConnector.query)
    assert "_delegate()" in src, "staged 的 query 应委托给 DuckDBConnector"
    # 能力探测要认出它能跑 SQL（委托也算具备）
    assert issubclass(sc.StagedFileConnector, connector_base.Connector)


def test_staged_cache_is_confined_to_controlled_root():
    """暂存缓存必须落在受控根目录内——远端路径是用户可填的。"""
    from dataswarm.knowledge.engine.access.connectors import paths as cpaths
    from dataswarm.knowledge.engine.access.connectors.errors import FileAccessError

    root = cpaths.staged_cache_root()
    assert root.is_dir()
    # 根目录外的路径必须被拒（缓存子目录按哈希定位见下一个用例）
    with pytest.raises(FileAccessError):
        cpaths.resolve_staged_path(str(root.parent / "escaped.csv"))
    assert cpaths.staged_cache_quota_bytes() > 0
    assert cpaths.staged_cache_ttl_seconds() > 0


def test_staged_cache_dir_is_hash_not_remote_path():
    from dataswarm.knowledge.engine.access.connectors import staged_connector as sc

    evil = "/../../etc/passwd"
    target = sc._cache_dir_for("src-1", evil)
    root = sc.staged_cache_root()
    assert root in target.parents or target == root
    assert target.name != "passwd", "远端路径不得直接成为本地目录名"
    assert len(target.name) == 16 and all(c in "0123456789abcdef" for c in target.name)


def test_ftp_type_declares_both_protocols_and_warns_on_plaintext():
    adapter = R.get_source_type("ftp")
    assert set(adapter.protocols) == {"ftp", "sftp"}
    assert adapter.engine == "staged"
    protocol_field = next(f for f in adapter.fields if f.key == "protocol")
    # 明文协议必须在表单文案里有告警，不能只写在文档里
    assert "明文" in protocol_field.placeholder, protocol_field.placeholder
    with pytest.raises(ValueError):
        adapter.validate({"protocol": "ftp", "host": "h", "user": "u", "path": "/a/../b/*.csv", "format": "csv"})


def test_stage_evicts_files_the_remote_no_longer_has(tmp_path, monkeypatch):
    """远端删掉的文件必须从缓存里清掉，否则会被静默算进聚合。

    `_delegate()` 把 DuckDB 指向 `cache_dir/*.<fmt>`，**glob 整个缓存目录**而不是
    本次 stage 的清单。所以陈旧文件留着就会进聚合——查询成功、数字是错的。
    远端按分区清理旧文件是常态，不是边缘情况。

    批 11 真连时暴露：缓存里残留的 dim_*.csv 让 catalog 把它们当成数据集。
    """
    from dataswarm.knowledge.engine.access.connectors import paths as cpaths
    from dataswarm.knowledge.engine.access.connectors import staged_connector as sc

    monkeypatch.setattr(cpaths, "staged_cache_root", lambda: tmp_path)
    monkeypatch.setattr(sc, "staged_cache_root", lambda: tmp_path)
    monkeypatch.setattr(sc, "resolve_staged_path", lambda p: Path(p))

    class _FakeFetcher(sc.RemoteFetcher):
        """远端只剩 current.csv，old.csv 已被清理掉。"""

        def list_files(self, pattern):
            return [("/data/current.csv", 5, time.time())]

        def download(self, remote_path, target):
            target.write_text("a,b\n", encoding="utf-8")

    source = connector_base.SourceDefinition(
        "evict",
        "ftp",
        "t",
        "staged",
        {
            "protocol": "ftp",
            "host": "h",
            "port": 21,
            "user": "u",
            "password": "p",
            "path": "/data/*.csv",
            "format": "csv",
        },
    )
    conn = sc.StagedFileConnector(source)
    monkeypatch.setattr(conn, "_fetcher", lambda: _FakeFetcher())

    # 先造出「上一轮拉过、现在远端已删」的陈旧文件
    cache_dir = sc._cache_dir_for("evict", "/data/*.csv", source.config)
    stale = cache_dir / "old.csv"
    stale.write_text("x,y\n", encoding="utf-8")

    report = conn.stage()
    assert not stale.exists(), "远端已删的文件仍留在缓存里，会被算进聚合"
    assert report["evicted"] == ["old.csv"], report["evicted"]
    assert [Path(p).name for p in report["files"]] == ["current.csv"]
    # 本次拉到的文件当然要留下
    assert (cache_dir / "current.csv").is_file()


def test_webhdfs_does_not_inherit_process_proxy_by_default():
    """WebHDFS 默认必须直连，不继承进程的 HTTP_PROXY —— 批 11 真连抓到的缺陷。

    OPEN 会被 NameNode 以 307 重定向到 **DataNode 的主机名**，那个名字是
    NameNode 按 DataNode 注册信息在运行期生成的。进程若设了 HTTP_PROXY，
    requests 默认 `trust_env=True` 会把这个内网地址也发给代理 → 502 Bad
    Gateway，且错误里完全不提代理。

    用户无法用 NO_PROXY 规避（重定向目标配置时未知），而且只测 LISTSTATUS 的
    连通性检查还会通过（NameNode 地址常在 NO_PROXY 里），真正取数才失败——
    所以这件事必须由代码兜住，不能推给部署。
    """
    from dataswarm.knowledge.engine.access.connectors.staged_connector import _WebHdfsFetcher

    base = {"host": "nn.example.com", "port": 9870, "user": "hdfs"}
    assert _WebHdfsFetcher(base)._session.trust_env is False
    # 确有经代理访问的部署可以显式打开
    assert _WebHdfsFetcher({**base, "use_proxy": True})._session.trust_env is True
    # 字段要暴露出来，否则用户没法打开
    assert any(f.key == "use_proxy" for f in R.get_source_type("hdfs").fields)


def test_staged_runtime_also_refuses_dotdot_not_only_validate():
    """运行期必须自己拦 ``..``，不能只靠 adapter.validate()。

    治理通路从 ref.location 反解 config，不经过 adapter.validate()；
    因此 stage() 也须在创建 fetcher 前检查路径穿越。

    断言落在 `_remote_pattern()` 上——它是远端路径的单一出口，且在创建 fetcher
    之前执行，所以这条测试不需要任何远端服务。
    """
    from dataswarm.knowledge.engine.access.connectors import staged_connector as sc
    from dataswarm.knowledge.engine.access.connectors.errors import ConnectorError

    def make(path):
        source = connector_base.SourceDefinition(
            "trav",
            "ftp",
            "t",
            "staged",
            {"protocol": "ftp", "host": "h", "port": 21, "user": "u", "password": "p", "path": path, "format": "csv"},
        )
        return sc.StagedFileConnector(source)

    for bad in ("/data/../../etc/*.csv", "../*.csv", "/a/../b/*.csv"):
        with pytest.raises(ConnectorError):
            make(bad).stage()
    # 合法路径不会在这一步被拦（后续才去连远端，这里只取 pattern）
    assert make("/data/*.csv")._remote_pattern() == "/data/*.csv"


def test_staged_default_port_has_a_single_source_of_truth():
    """治理通路解析 location 时的默认端口必须与连接器声明的一致。

    原先 `_staged_config_from_location` 硬编码 `22 if sftp else 21`，于是
    `webhdfs` 落到 21（FTP 的端口），与 `DEFAULT_PORTS` 声明的 9870 矛盾。
    adapter 生成的 ref 总带显式端口所以一直没暴露——但那是巧合不是保证。

    按 `DEFAULT_PORTS` 参数化，新增 staged 协议时自动覆盖，不需要再想起这条。
    """
    from dataswarm.knowledge.engine.access.connectors.staged_connector import DEFAULT_PORTS
    from dataswarm.knowledge.engine.access import db_connector as dbc

    for protocol, expected in DEFAULT_PORTS.items():
        assert dbc._staged_default_port(protocol) == expected, protocol
        # 走完整解析路径：不带端口的 location 必须补成同一个值
        spec = {"location": f"{protocol}://h.example.com/data/*.csv", "source_type": "ftp", "table_name": "t"}
        got = dbc._staged_config_from_location(spec)["port"]
        assert got == expected, f"{protocol} 解出 {got}，应为 {expected}"
    # 显式端口优先于默认值
    spec = {"location": "webhdfs://h.example.com:50070/data/*.csv", "source_type": "hdfs", "table_name": "t"}
    assert dbc._staged_config_from_location(spec)["port"] == 50070


# ==========================================================================
# 采样存储引擎
# ==========================================================================
def test_sampled_connector_does_not_build_mql_pipelines():
    """SQL 在采样物化后交由 DuckDB 执行，不下推为 MQL 聚合管道。

    避免两套查询语义转换后产生不一致结果；查询入口仍须执行只读校验。
    """
    import inspect as _inspect

    from dataswarm.knowledge.engine.access.connectors import sampled_connector as sc

    src = _inspect.getsource(sc)
    for banned in ("$match", "$group", "$lookup", "aggregate("):
        assert banned not in src, f"出现 MQL 聚合管道构造（{banned}）"
    query_src = _inspect.getsource(sc.SampledStoreConnector.query)
    assert "_materialize(" in query_src, "query 应先物化"
    assert "validate_read_only_sql" in query_src, "query 必须过只读护栏"


def test_sampled_connector_declares_both_capabilities():
    """采样存储提供原生 scan，并通过物化提供 SQL 查询与预览能力。"""
    from dataswarm.knowledge.engine.access.connectors import sampled_connector as sc

    assert connector_base.get_engine("sampled") is sc.SampledStoreConnector
    for hook in ("infer_schema", "scan"):
        assert hasattr(sc.SampledStoreConnector, hook), hook
    for hook in ("query", "preview"):
        assert hasattr(sc.SampledStoreConnector, hook), hook


def test_flatten_keeps_arrays_whole_and_bounds_depth():
    """数组不展开成下标、嵌套有深度上限——两者都会让列集随数据漂移。"""
    from dataswarm.knowledge.engine.access.connectors import sampled_connector as sc

    flat = sc._flatten(
        {
            "a": {"b": {"c": {"d": {"e": 1}}}},
            "tags": [1, 2, 3],
            "top": 5,
        }
    )
    assert "tags" in flat and not any(k.startswith("tags.") for k in flat), flat
    assert flat["top"] == 5
    # 超过 MAX_FLATTEN_DEPTH 的子树整体保留，不继续展开
    deep = [k for k in flat if k.startswith("a.")]
    assert deep, flat
    assert max(k.count(".") for k in deep) <= sc.MAX_FLATTEN_DEPTH, deep


def test_mixed_types_materialize_as_varchar_not_a_guess():
    """漂移字段落 VARCHAR——物化层不替业务决定类型。"""
    from dataswarm.knowledge.engine.access.connectors import sampled_connector as sc

    assert sc._duck_type("mixed") == "VARCHAR"
    assert sc._duck_type("JSON") == "VARCHAR"
    assert sc._duck_type("NULL") == "VARCHAR"
    assert sc._duck_type("BIGINT") == "BIGINT"


def test_hbase_does_not_push_synthetic_rowkey_column_down():
    """合成列不能下推给存储——真连才暴露的一类缺陷（批 10 门 B4 抓到）。

    ``_row`` 是连接器自己造的 RowKey 列，HBase 侧不存在。它出现在
    ``infer_schema`` 的列清单里，上层按列清单选列时必然会传下来；原样下推会被
    RegionServer 以 ``NoSuchColumnFamilyException`` 拒掉（HBase 把不带冒号的
    名字当列族看）。离线测试发现不了，因为桩不会校验列族是否存在。
    """
    from dataswarm.knowledge.engine.access.connectors.sampled_connector import HBaseStore

    push = HBaseStore._pushdown_columns
    assert push(None) is None
    assert push([]) is None
    # 真实列照常下推
    assert push(["d:order_id", "d:order_amt"]) == [b"d:order_id", b"d:order_amt"]
    # 合成列被剔除，真实列仍下推
    assert push(["_row", "d:order_id"]) == [b"d:order_id"]
    # 只选了合成列 → 退化为全列扫（而不是传一个 HBase 不认的列族）
    assert push([HBaseStore.ROW_KEY_COLUMN]) is None


def test_mongodb_codec_is_self_managed_with_sampling_contract():
    from dataswarm.knowledge.engine.access import ref_codec as rc

    codec = rc.codec_for("mongodb")
    assert codec.uses_pool is False, "文档库不走 Engine 池"
    assert codec.dialect == "duckdb", "查询跑在物化后的 DuckDB 表上"
    # 文档库无索引语义（默认实现返回空），不该抛
    assert codec.indexes({}) == []


# ==========================================================================
# 仅结构源
# ==========================================================================


def test_metadata_only_source_has_no_sql_methods():
    """ddl 源没有数据，就不该有 query / preview。

    关键在**不留占位**：能力协议按方法存在性判定，留个抛 NotImplementedError 的
    占位会让 capabilities_of 误报它能执行 SQL。
    """
    from dataswarm.knowledge.engine.access.connectors import schema_only_connector as sc

    assert connector_base.get_engine("schema_only") is sc.SchemaOnlyConnector
    assert not hasattr(sc.SchemaOnlyConnector, "query")
    assert not hasattr(sc.SchemaOnlyConnector, "preview")
    assert hasattr(sc.SchemaOnlyConnector, "manifest")

    probe = sc.SchemaOnlyConnector(
        connector_base.SourceDefinition(
            "p",
            "ddl",
            "p",
            "schema_only",
            {"ddl_text": "CREATE TABLE t (id BIGINT PRIMARY KEY, name VARCHAR(8));"},
        )
    )
    assert connector_base.capabilities_of(probe) == {"metadata_only"}
    assert not isinstance(probe, connector_base.SqlQueryable)
    assert isinstance(probe, connector_base.MetadataOnly)


def test_ddl_parses_table_level_primary_key_and_backticks():
    """表级 PRIMARY KEY (a) 与反引号标识符都要能识别。

    只认列级 ``id BIGINT PRIMARY KEY`` 会让 MySQL 风格 DDL 的主键全丢，
    而主键是 schema_candidates 排除技术列的依据。
    """
    from dataswarm.knowledge.engine.access.connectors.schema_only_connector import parse_ddl

    mysql_ddl = """
CREATE TABLE `orders` (
  `id` BIGINT NOT NULL,
  `amt` DECIMAL(10,2),
  PRIMARY KEY (`id`)
);
"""
    tables = parse_ddl(mysql_ddl, "mysql")
    assert len(tables) == 1 and tables[0]["name"] == "orders"
    by = {c["name"]: c for c in tables[0]["columns"]}
    assert by["id"]["pk"] is True and by["id"]["nullable"] is False, by["id"]
    assert by["amt"]["pk"] is False


def test_ddl_without_create_statement_is_refused():
    from dataswarm.knowledge.engine.access.connectors.errors import ConnectorError
    from dataswarm.knowledge.engine.access.connectors.schema_only_connector import parse_ddl

    for bad in ("", "SELECT 1", "这不是 SQL"):
        with pytest.raises(ConnectorError):
            parse_ddl(bad)
