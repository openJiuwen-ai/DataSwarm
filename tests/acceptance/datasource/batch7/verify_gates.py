# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Redis/HBase/HDFS 的离线契约与扫描护栏检查。

使用纯函数和受控客户端验证引擎映射、ref、逻辑表语法及扫描边界。
本脚本不连接服务；真实实例结果及其边界见各批验收记录。
"""

import sys

from dataswarm.knowledge.engine.access.connectors.base import get_engine, registered_engines
from dataswarm.knowledge.engine.access.connectors.errors import ConnectorError
from dataswarm.knowledge.engine.datasource import registry as R
from dataswarm.knowledge.engine.access import db_connector as dbc

TARGETS = ("redis", "hbase", "hdfs")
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


# ======================================================================
print("\n########## 门 A：声明与校验 ##########")


def a_declared_availability():
    types = {t["type_id"]: t for t in R.list_source_types()}
    for tid in TARGETS:
        entry = types[tid]
        adapter = R.get_source_type(tid)
        assert adapter.released is True, tid
        assert entry["available"] == (not adapter.missing_requirements), entry
        assert entry["fields"], f"{tid} 无表单字段"
        assert R.get_source_type(tid).requires, f"{tid} 未声明 requires"
    return "redis/hbase/hdfs 已放开；可用性与驱动状态一致，字段与 requires 齐备"


def a_engine_reuse_is_real():
    """验证源类型映射到声明的 sampled 或 staged 引擎。"""
    expected = {
        "redis": "sampled",  # 采样建模引擎
        "hbase": "sampled",  # 同上
        "hdfs": "staged",  # 远端文件暂存引擎
    }
    types = {t["type_id"]: t for t in R.list_source_types()}
    for tid, engine in expected.items():
        assert types[tid]["engine"] == engine, (tid, types[tid]["engine"], engine)
        assert get_engine(engine), engine
    return f"三个类型复用 sampled/staged；现有引擎 {registered_engines()}"


def a_hdfs_inherits_ftp_wholesale():
    """HDFS 通过 FtpAdapter 复用暂存契约，协议配置独立声明。"""
    from dataswarm.knowledge.engine.datasource.registry import FtpAdapter, HdfsAdapter

    assert issubclass(HdfsAdapter, FtpAdapter)
    own = {n for n, v in vars(HdfsAdapter).items() if callable(v) and not n.startswith("__")}
    assert own <= {"build_ref"}, f"hdfs 自带了多余逻辑: {own}"
    adapter = R.get_source_type("hdfs")
    assert adapter.protocols == ("webhdfs",), adapter.protocols
    return f"仅覆写 build_ref；协议={adapter.protocols}"


def a_validate_rules():
    # redis：必须显式声明逻辑表，且拒绝全键扫描
    redis = R.get_source_type("redis")
    base = {"host": "127.0.0.1", "port": 6379}
    expect_raises(lambda: redis.validate(base), ValueError, "redis 缺 datasets")
    expect_raises(lambda: redis.validate({**base, "datasets": "hash:*"}), ConnectorError, "redis 全键扫描")
    expect_raises(lambda: redis.validate({**base, "datasets": "list:foo"}), ConnectorError, "redis 不支持的结构类型")
    redis.validate({**base, "datasets": "hash:order:*,stream:events,zset:top"})

    # hbase
    hbase = R.get_source_type("hbase")
    expect_raises(lambda: hbase.validate({}), ValueError, "hbase 缺 host")
    hbase.validate({"host": "h", "port": 9090})

    # hdfs：继承 ftp 的校验（含 path 穿越拦截）
    hdfs = R.get_source_type("hdfs")
    ok = {"protocol": "webhdfs", "host": "h", "user": "hdfs", "path": "/warehouse/*.parquet", "format": "parquet"}
    hdfs.validate(ok)
    expect_raises(lambda: hdfs.validate({**ok, "path": "/a/../../etc/*.parquet"}), ValueError, "hdfs path 含 ..")
    expect_raises(lambda: hdfs.validate({**ok, "protocol": "ftp"}), ValueError, "hdfs 只接受 webhdfs 协议")
    return "redis 拒全键扫描与非法结构；hbase/hdfs 必填与路径穿越均被拦"


def a_secret_fields_marked():
    expected = {
        "redis": {"password"},
        "hbase": set(),
        "hdfs": {"password"},
    }
    for tid, secrets in expected.items():
        got = R.get_source_type(tid).secret_keys()
        assert got == secrets, (tid, got, secrets)
        if secrets:
            probe = {k: "s3cret" for k in secrets}
            probe["host"] = "h"
            pub = R.get_source_type(tid).public_config(probe)
            for key in secrets:
                assert pub[key] == "", (tid, key, pub)
    return "各类型密文字段标注正确且回显为空"


check("A1", "声明与当前放开状态", a_declared_availability)
check("A2", "引擎复用成立", a_engine_reuse_is_real)
check("A3", "hdfs 整族继承 ftp", a_hdfs_inherits_ftp_wholesale)
check("A4", "参数校验与能力边界", a_validate_rules)
check("A5", "密文字段标注", a_secret_fields_marked)

blocked("A6", "真实连通性（3 个类型）", "本批离线检查不发起真实连接；已有实例验收记录见批 9/10/11。")

# ======================================================================
print("\n########## 门 B：建模（离线部分）##########")


def b_build_ref_roundtrip():
    cases = [
        ("redis", {"host": "h", "port": 6379, "db": 0}, "redis://h:6379/0"),
        ("hbase", {"host": "h", "port": 9090}, "hbase://h:9090"),
    ]
    for tid, config, expected in cases:
        ref = R.get_source_type(tid).build_ref(config)
        assert ref == expected, (tid, ref, expected)
    # hdfs 走 duckdb 文件源 ref，location 需往返无损
    hdfs_ref = R.get_source_type("hdfs").build_ref(
        {"host": "nn", "port": 9870, "path": "/wh/*.parquet", "format": "parquet", "table_name": "orders"}
    )
    spec = dbc.parse_db_ref(hdfs_ref)
    assert spec["source_type"] == "hdfs", spec
    assert spec["location"] == "webhdfs://nn:9870/wh/*.parquet", spec["location"]
    return "3 个类型 build_ref 形态正确；hdfs 的嵌套 location 往返无损"


def b_sampled_stores_registered():
    from dataswarm.knowledge.engine.access.connectors import sampled_connector as sc

    assert set(sc._STORES) == {"mongodb", "redis", "hbase"}, set(sc._STORES)
    for kind in ("redis", "hbase"):
        assert issubclass(sc._STORES[kind], sc.SampledStore)
    return f"采样存储注册表：{sorted(sc._STORES)}（redis/hbase 复用同一抽象）"


def b_webhdfs_fetcher_registered():
    from dataswarm.knowledge.engine.access.connectors import staged_connector as stc

    assert set(stc._FETCHERS) == {"ftp", "sftp", "webhdfs"}, set(stc._FETCHERS)
    assert issubclass(stc._FETCHERS["webhdfs"], stc.RemoteFetcher)
    assert stc.DEFAULT_PORTS["webhdfs"] == 9870, stc.DEFAULT_PORTS
    return f"远端取数器注册表：{sorted(stc._FETCHERS)}；webhdfs 默认端口 9870"


def b_redis_dataset_grammar():
    """redis 的逻辑表语法与全键扫描拦截（纯函数，可离线验）。"""
    from dataswarm.knowledge.engine.access.connectors.sampled_connector import RedisStore

    assert RedisStore.parse_dataset("hash:order:*") == ("hash", "order:*")
    assert RedisStore.parse_dataset("stream:events") == ("stream", "events")
    assert RedisStore.parse_dataset("zset:top") == ("zset", "top")
    for bad, label in (
        ("hash:*", "全键扫描"),
        ("hash:**", "全键扫描"),
        ("list:x", "不支持的结构"),
        ("hash:", "缺 pattern"),
        ("order:*", "缺 kind"),
    ):
        expect_raises(lambda b=bad: RedisStore.parse_dataset(b), ConnectorError, label)
    return "三种结构语法正确；全键扫描/非法结构/缺项均被拒"


check("B1", "build_ref 往返", b_build_ref_roundtrip)
check("B2", "采样存储复用", b_sampled_stores_registered)
check("B3", "WebHDFS 取数器复用", b_webhdfs_fetcher_registered)
check("B4", "redis 逻辑表语法", b_redis_dataset_grammar)

blocked("B5", "真实 catalog / schema / 采样", "本批不读取服务端元数据或样本；已有验证范围见批 9/10/11。")

# ======================================================================
print("\n########## 门 C：数据分析跑通 ##########")

blocked(
    "C",
    "3 个类型的真实数据分析",
    "本批离线检查不执行门 C；历史真实分析结果见批 9/10/11。"
    "复验步骤：建同构 5 万行数据 → 跑同一组 5 道题 → 与基准比对"
    "（Q1=2318839.92、Q5=7.142%）。",
)

# ======================================================================
print("\n########## 门 D：护栏 ##########")


def d_redis_refuses_full_keyspace_at_runtime():
    """运行期应在调用客户端前拒绝全键扫描；有效扫描受键数上限约束。"""
    from dataswarm.knowledge.engine.access.connectors.sampled_connector import RedisStore

    class ControlledClient:
        def __init__(self):
            self.calls = []
            self.allow_scan = False

        def scan_iter(self, **kwargs):
            self.calls.append(kwargs)
            if not self.allow_scan:
                raise AssertionError("拒绝非法逻辑表之前触发了客户端扫描")
            return iter(("order:1", "order:2", "order:3", "order:4"))

        def __getattr__(self, name):
            raise AssertionError(f"不应调用客户端接口 {name}")

    # 跳过真实客户端构造，任何非预期客户端访问都会使检查失败。
    store = object.__new__(RedisStore)
    store._client = client = ControlledClient()
    store._max_keys = 2
    store.truncation_events = {}
    store._datasets = []
    expect_raises(store.list_datasets, ConnectorError, "未声明逻辑表")
    store._datasets = ["hash:*"]
    expect_raises(store.list_datasets, ConnectorError, "目录中的全键扫描")
    expect_raises(lambda: store.sample("hash:*", 10), ConnectorError, "采样中的全键扫描")
    expect_raises(lambda: store.scan("hash:**", None, None, 10), ConnectorError, "运行期全键扫描")
    assert client.calls == [], client.calls

    store._datasets = ["hash:order:*"]
    assert store.list_datasets() == ["hash:order:*"]
    assert client.calls == [], client.calls
    client.allow_scan = True
    assert store._scan_keys("order:*", 10) == (["order:1", "order:2"], True)
    assert client.calls == [{"match": "order:*", "count": 500}], client.calls
    return "目录/采样/扫描在客户端调用前拒绝全键扫描；有效 SCAN 遵守 max_keys"


check("D1", "redis 拒绝全键扫描", d_redis_refuses_full_keyspace_at_runtime)

blocked("D2", "真实只读与截断行为", "本批未覆盖真实服务的只读权限、大结果截断和超时中断。")

# ======================================================================
print("\n" + "=" * 70)
print(f"通过 {len(PASS)} 项，失败 {len(FAIL)} 项，阻断 {len(SKIP)} 项")
if SKIP:
    print("\n阻断明细（本批未覆盖的实例检查，非新增代码缺陷）：")
    for skip_gate, skip_name, skip_reason in SKIP:
        print(f"  {skip_gate} {skip_name}\n    {skip_reason}")
if FAIL:
    print("\n失败明细：")
    for fail_gate, fail_name, fail_err in FAIL:
        print(f"  {fail_gate} {fail_name}\n    {fail_err}")
    sys.exit(1)
print("\n第 7 批离线检查通过；三类的真实服务证据与边界见相应验收记录")
