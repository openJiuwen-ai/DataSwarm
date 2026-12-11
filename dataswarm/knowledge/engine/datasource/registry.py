# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""数据源类型、表单字段、可用状态和执行引擎的注册表。

SourceTypeAdapter 声明字段、校验规则、db-ref 构造和连通性测试，前端按字段
声明渲染表单。category 用于分组；available 由发布状态及运行时依赖共同决定。
"""
from __future__ import annotations

import ipaddress
import re
import socket
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class SourceField:
    """表单字段声明：前端按此 schema 动态渲染，不写死任何类型。"""

    key: str
    label: str
    required: bool = False
    secret: bool = False
    placeholder: str = ""
    input_type: str = "text"  # text | number | password


class SourceTypeAdapter(ABC):
    """数据源类型的配置与能力声明。

    released 显式控制产品开放状态；requires 声明需要探测的 Python 模块。
    available 只有在类型已开放且依赖齐备时为真。安装驱动不会自动放开类型，
    unavailable_reason 区分未发布和缺少驱动，供前端提供对应提示。
    """

    type_id: str = ""
    label: str = ""
    category: str = "other"
    #: 产品是否开放该类型；具体已验证范围见验收文档。
    released: bool = True
    #: 运行所需的 Python 模块名；缺任一即不可用。
    requires: tuple[str, ...] = ()
    engine: str = "sqlalchemy"
    capabilities: set[str] = set()
    fields: list[SourceField] = []

    @property
    def missing_requirements(self) -> tuple[str, ...]:
        """声明依赖里当前不可导入的模块（只探测，不真正 import）。"""
        from importlib.util import find_spec

        missing: list[str] = []
        for module in self.requires:
            try:
                if find_spec(module) is None:
                    missing.append(module)
            except (ImportError, ValueError):
                # 父包本身缺失时 find_spec 会抛，同样算缺依赖
                missing.append(module)
        return tuple(missing)

    @property
    def available(self) -> bool:
        return bool(self.released) and not self.missing_requirements

    @property
    def unavailable_reason(self) -> str:
        """返回不可用原因；可用时返回空串。

        not_released 表示类型未开放，driver_missing:<mod> 表示缺少运行时依赖。
        """
        if not self.released:
            return "not_released"
        missing = self.missing_requirements
        if missing:
            return "driver_missing:" + ",".join(missing)
        return ""

    @abstractmethod
    def validate(self, params: dict) -> None:
        """校验连接参数，不合法抛 ValueError（message 直接给前端）。"""

    @abstractmethod
    def build_ref(self, config: dict) -> str:
        """连接参数 → db-ref（下游治理/编排用这个 ref 走 db_connector）。"""

    @abstractmethod
    def test_connection(self, config: dict) -> dict:
        """连通性测试（保存前/列表页均可调），返回 {ok, message?/error?}。"""

    def secret_keys(self) -> set[str]:
        return {f.key for f in self.fields if f.secret}

    def public_config(self, config: dict) -> dict:
        """脱敏：secret 字段替换为空串（列表/编辑回显不泄露凭据）。"""
        return {k: ("" if k in self.secret_keys() else v) for k, v in config.items()}


_SOURCE_TYPE_REGISTRY: dict[str, type[SourceTypeAdapter]] = {}


def register_source_type(cls: type[SourceTypeAdapter]) -> type[SourceTypeAdapter]:  # pylint: disable=decorator-add-wraps
    """装饰器：注册数据源类型。type_id 冲突时后注册的报错（防静默覆盖）。

    类装饰器原样返回 cls，无内层函数可包装，functools.wraps 不适用（H4004 属误报）。
    """
    type_id = getattr(cls, "type_id", "")
    if not type_id:
        raise ValueError(f"{cls.__name__}.type_id 不能为空")
    if type_id in _SOURCE_TYPE_REGISTRY:
        raise ValueError(f"source type already registered: {type_id}")
    _SOURCE_TYPE_REGISTRY[type_id] = cls
    return cls


def get_source_type(type_id: str) -> SourceTypeAdapter:
    cls = _SOURCE_TYPE_REGISTRY.get(type_id)
    if cls is None:
        raise ValueError(
            f"unknown source type: {type_id!r} (supported: {sorted(_SOURCE_TYPE_REGISTRY)})"
        )
    return cls()


def list_source_types() -> list[dict]:
    """类型目录：前端据此渲染类型选择弹窗（分类 + 可用状态）与动态表单。

    ``available`` / ``unavailable_reason`` 是实例属性（需要运行时探测驱动），
    故此处实例化 adapter 读取——adapter 的 ``__init__`` 无副作用，代价可忽略。
    """
    return [
        {
            "type_id": cls.type_id,
            "label": cls.label,
            "category": cls.category,
            "available": (adapter := cls()).available,
            "unavailable_reason": adapter.unavailable_reason,
            "engine": cls.engine,
            "capabilities": sorted(cls.capabilities),
            "fields": [
                {
                    "key": f.key,
                    "label": f.label,
                    "required": f.required,
                    "secret": f.secret,
                    "placeholder": f.placeholder,
                    "input_type": f.input_type,
                }
                for f in cls.fields
            ],
        }
        for cls in _SOURCE_TYPE_REGISTRY.values()
    ]


# ==========================================================================
# 内置类型
# ==========================================================================
def _validate_db_fields(params: dict) -> None:
    errors: list[str] = []
    for key in ("host", "database"):
        if not str(params.get(key, "")).strip():
            errors.append(f"{key} is required")
    try:
        port = int(params.get("port") or 0)
        if not (1 <= port <= 65535):
            errors.append("port must be 1-65535")
    except (TypeError, ValueError):
        errors.append("port must be an integer")
    if errors:
        raise ValueError("; ".join(errors))


def _validate_optional_port(params: dict, key: str) -> None:
    """可选端口字段：留空合法；填了必须是 1-65535 整数（如 be_http_port）。"""
    raw = params.get(key)
    if raw is None or str(raw).strip() == "":
        return
    try:
        port = int(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{key} must be an integer") from exc
    if not (1 <= port <= 65535):
        raise ValueError(f"{key} must be 1-65535")


#: 文件源 location 允许的 scheme。DuckDB httpfs 能直读 http(s)，但那是任意
#: URL 取回——不在白名单内，避免把数据源表单变成 SSRF 入口。
_FILE_LOCATION_SCHEMES = ("s3://", "s3a://", "oss://", "gs://")

_METADATA_HOSTS = {"metadata.google.internal", "metadata", "instance-data"}


def _validate_file_location(location: str, type_id: str) -> None:
    """校验文件源 location：对象存储 URI 放行，本地路径走受控根目录。"""
    lowered = location.lower()
    if lowered.startswith(_FILE_LOCATION_SCHEMES):
        return
    if "://" in location:
        raise ValueError(
            f"{type_id} location 只支持本地路径或 "
            f"{'/'.join(s.rstrip(':/') for s in _FILE_LOCATION_SCHEMES)} URI"
        )
    from ..access.connectors.paths import resolve_local_path

    try:
        resolve_local_path(location, must_exist=False)
    except Exception as exc:
        raise ValueError(str(exc)) from exc


def _validate_object_store_endpoint(endpoint: str, *, allow_loopback: bool = False) -> None:
    """S3 / MinIO 可显式指定回环端点。其他非公网地址和云元数据仍不可用。

    此检查不解析 DNS，不能阻止公网域名解析到私网地址；部署侧仍需出网策略。
    """
    raw = str(endpoint or "").strip()
    if not raw:
        return
    # DuckDB expects an authority, never userinfo, an arbitrary URL path or query.
    authority = re.fullmatch(
        r"(?:(?:http|https)://)?(?P<host>\[[0-9a-f:.]+\]|[\w.-]+)(?::(?P<port>[0-9]{1,5}))?/?",
        raw, re.IGNORECASE | re.ASCII,
    )
    if not authority or (authority["port"] and not 1 <= int(authority["port"]) <= 65535):
        raise ValueError("endpoint 必须为主机及可选端口，可使用 http:// 或 https://")
    host = authority["host"].strip("[]").lower().rstrip(".")
    if not host or host in _METADATA_HOSTS:
        raise ValueError("endpoint 不能指向空主机或元数据地址")
    if host == "localhost":
        if not allow_loopback:
            raise ValueError("endpoint 不能指向本机")
        return
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        if authority["host"].startswith("["):
            raise ValueError("endpoint IPv6 地址格式无效") from None
        # Some clients resolve legacy numeric forms (e.g. 127.1 or 0xa9fea9fe)
        # as IP literals. Require the canonical dotted form instead.
        try:
            socket.inet_aton(host)
        except OSError:
            return  # DNS name; DNS resolution is subject to deployment egress rules.
        raise ValueError("endpoint IP 地址格式无效") from None
    if allow_loopback and address.is_loopback:
        return
    if not address.is_global or address.is_multicast:
        raise ValueError(f"endpoint 不能指向回环/私网/元数据地址: {host}")


def _test_db_connection(config: dict, default_port: int) -> dict:
    config = {**config, "port": int(config.get("port") or default_port)}
    source_type = "doris" if default_port == 9030 else "mysql"
    return _test_sqlalchemy_source(config, source_type)


@register_source_type
class DorisAdapter(SourceTypeAdapter):
    type_id = "doris"
    label = "Doris"
    category = "message"
    engine = "sqlalchemy"
    requires = ("sqlalchemy", "pymysql")
    capabilities = {"test_connection", "catalog", "schema", "preview", "sql_query", "semantic_collection"}
    fields = [
        SourceField("host", "Host", required=True, placeholder="10.0.0.1"),
        SourceField("port", "Port", required=True, input_type="number", placeholder="9030"),
        SourceField("user", "User", placeholder="root"),
        SourceField("password", "Password", secret=True, input_type="password"),
        SourceField("database", "Database", required=True, placeholder="olist"),
        SourceField("be_host", "BE Host", placeholder="10.0.0.1"),
        SourceField("be_http_port", "BE HTTP Port", input_type="number", placeholder="8040"),
    ]

    def validate(self, params: dict) -> None:
        _validate_db_fields(params)
        _validate_optional_port(params, "be_http_port")

    def build_ref(self, config: dict) -> str:
        return f"doris://{config.get('host')}:{int(config.get('port') or 9030)}/{config.get('database')}"

    def test_connection(self, config: dict) -> dict:
        return _test_db_connection(config, 9030)


@register_source_type
class MysqlAdapter(SourceTypeAdapter):
    type_id = "mysql"
    label = "MySQL"
    category = "relational"
    engine = "sqlalchemy"
    requires = ("sqlalchemy", "pymysql")
    capabilities = {"test_connection", "catalog", "schema", "preview", "sql_query", "semantic_collection"}
    fields = [
        SourceField("host", "Host", required=True, placeholder="10.0.0.1"),
        SourceField("port", "Port", required=True, input_type="number", placeholder="3306"),
        SourceField("user", "User", placeholder="root"),
        SourceField("password", "Password", secret=True, input_type="password"),
        SourceField("database", "Database", required=True, placeholder="mydb"),
    ]

    def validate(self, params: dict) -> None:
        _validate_db_fields(params)

    def build_ref(self, config: dict) -> str:
        return f"mysql://{config.get('host')}:{int(config.get('port') or 3306)}/{config.get('database')}"

    def test_connection(self, config: dict) -> dict:
        return _test_db_connection(config, 3306)


@register_source_type
class SqliteAdapter(SourceTypeAdapter):
    """SQLite 单文件库：走与 mysql 同款的 create → bind → 派生/语义采集通路。

    ref 形态 sqlite://<绝对路径>（workspace_context.normalize_db_ref 同款归一）。
    注意：fields 不含 database，_probe_blocked 视为文件型不做保存前探活——
    路径有效性由 test_connection（表单/手工）与绑定后的采集任务兜底。
    """

    type_id = "sqlite"
    label = "SQLite"
    category = "file"
    # 走 SqlAlchemyConnector 的 sqlite URL 分支（_url_for 按 path 建sqlite:///<path>），
    # catalog/preview/query 由连接器框架承接；此前 engine="sqlite" 无对应引擎注册，
    # 数据源 API 首次调用即 ValueError（源仓 test_source_type_conformance 照亮的存量缺口）。
    engine = "sqlalchemy"
    capabilities = {"test_connection", "catalog", "schema", "preview", "sql_query", "semantic_collection"}
    fields = [
        SourceField("path", "Database File Path", required=True, placeholder="D:/data/chinook.db"),
    ]

    def validate(self, params: dict) -> None:
        path = str(params.get("path", "")).strip()
        if not path:
            raise ValueError("path is required for sqlite source")
        from ..access.connectors.paths import resolve_local_path

        try:
            resolve_local_path(path, must_exist=False)
        except Exception as exc:
            raise ValueError(str(exc)) from exc

    def build_ref(self, config: dict) -> str:
        path = Path(str(config.get("path", ""))).expanduser()
        return f"sqlite://{path.resolve()}"

    def test_connection(self, config: dict) -> dict:
        from ..access.connectors.sqlite_file import count_user_tables

        path = Path(str(config.get("path", ""))).expanduser()
        if not path.exists():
            return {"ok": False, "error": f"file not found: {path}"}
        try:
            n_tables = count_user_tables(path)
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
        return {"ok": True, "message": f"SQLite database readable ({n_tables} tables)"}


def _test_sqlalchemy_source(config: dict, source_type: str) -> dict:
    from ..access.connectors.base import SourceDefinition
    from ..access.connectors.sqlalchemy_connector import SQLAlchemyConnector

    source = SourceDefinition(
        source_id="connection_test",
        source_type=source_type,
        name="connection_test",
        engine="sqlalchemy",
        config=dict(config),
    )
    return SQLAlchemyConnector(source).test_connection()


class _PostgresLikeAdapter(SourceTypeAdapter):
    category = "relational"
    engine = "sqlalchemy"
    capabilities = {"test_connection", "catalog", "schema", "preview", "sql_query", "semantic_collection"}
    fields = [
        SourceField("host", "Host", required=True, placeholder="127.0.0.1"),
        SourceField("port", "Port", required=True, input_type="number", placeholder="5432"),
        SourceField("user", "User", required=True, placeholder="readonly"),
        SourceField("password", "Password", secret=True, input_type="password"),
        SourceField("database", "Database", required=True, placeholder="app"),
        SourceField("schema", "Schema", placeholder="public"),
    ]

    default_port = 5432

    def validate(self, params: dict) -> None:
        from dataswarm.knowledge.engine.access.db_connector import pg_search_path_options

        _validate_db_fields(params)
        pg_search_path_options(params.get("schema"))

    def build_ref(self, config: dict) -> str:
        return (f"{self.type_id}://{config.get('host')}:"
                f"{int(config.get('port') or self.default_port)}/{config.get('database')}")

    def test_connection(self, config: dict) -> dict:
        return _test_sqlalchemy_source(config, self.type_id)


@register_source_type
class PostgreSQLAdapter(_PostgresLikeAdapter):
    type_id = "postgresql"
    label = "PostgreSQL"
    requires = ("sqlalchemy", "psycopg")


@register_source_type
class HologresAdapter(_PostgresLikeAdapter):
    """复用 PostgreSQL 协议的连接和目录路径，默认端口为 80。

    表单支持 AccessKey ID/Secret 形式的 user/password；原厂环境尚未验收。
    """

    type_id = "hologres"
    label = "Hologres"
    requires = ("sqlalchemy", "psycopg")
    default_port = 80
    fields = [
        SourceField("host", "Host", required=True,
                    placeholder="xxx-cn-hangzhou.hologres.aliyuncs.com"),
        SourceField("port", "Port", required=True, input_type="number", placeholder="80"),
        SourceField("user", "User / AccessKey ID", required=True),
        SourceField("password", "Password / AccessKey Secret", secret=True,
                    input_type="password"),
        SourceField("database", "Database", required=True, placeholder="my_db"),
        SourceField("schema", "Schema", placeholder="public"),
    ]




@register_source_type
class SqlServerAdapter(SourceTypeAdapter):
    """SQL Server 配置，支持 ODBC 驱动、Windows 集成认证和 TLS 选项。

    pyodbc 需要系统 ODBC Driver 17/18，因此 ds-sqlserver 不包含在 ds-all 中。
    ODBC Driver 18 默认强制加密并校验证书，自签证书的实例需开启“信任服务器证书”。
    已验证 LocalDB/ODBC 17，以及 Linux 上 SQL Server 2022 的远端 TCP、SQL 认证和
    ODBC 18 TLS。
    """

    type_id = "sqlserver"
    label = "SQL Server"
    category = "relational"
    engine = "sqlalchemy"
    released = True
    requires = ("sqlalchemy", "pyodbc")
    capabilities = {"test_connection", "catalog", "schema", "preview", "sql_query", "semantic_collection"}
    default_port = 1433
    fields = [
        SourceField("host", "Host", required=True, placeholder="10.0.0.1"),
        SourceField("port", "Port", required=True, input_type="number", placeholder="1433"),
        SourceField("user", "User", placeholder="readonly（Windows 身份认证时留空）"),
        SourceField("password", "Password", secret=True, input_type="password"),
        SourceField("database", "Database", required=True, placeholder="mydb"),
        SourceField("driver", "ODBC Driver",
                    placeholder="ODBC Driver 18 for SQL Server"),
        SourceField("trusted_connection", "Windows 身份认证",
                    placeholder="true / false（默认 false，使用 SQL 账号）"),
        SourceField("encrypt", "加密连接",
                    placeholder="留空=驱动默认（ODBC 18 为 yes）；yes / no / strict"),
        SourceField("trust_server_certificate", "信任服务器证书",
                    placeholder="true / false（自签证书时填 true，默认 false）"),
    ]

    def validate(self, params: dict) -> None:
        from dataswarm.knowledge.engine.access.db_connector import sqlserver_tls_options

        _validate_db_fields(params)
        trusted = str(params.get("trusted_connection") or "false").strip().lower()
        if trusted not in {"true", "false", "1", "0", "yes", "no"}:
            raise ValueError("trusted_connection must be true or false")
        if trusted not in {"true", "1", "yes"} and not str(params.get("user", "")).strip():
            raise ValueError("user is required for sqlserver source")
        sqlserver_tls_options(params)

    def build_ref(self, config: dict) -> str:
        port = int(config.get("port") or self.default_port)
        return f"sqlserver://{config.get('host')}:{port}/{config.get('database')}"

    def test_connection(self, config: dict) -> dict:
        return _test_sqlalchemy_source(config, self.type_id)








@register_source_type
class RedisAdapter(SourceTypeAdapter):
    """将显式 datasets 中的 Hash、Stream、ZSet 映射为逻辑表。

    不自动扫描全库发现数据集；Hash 扫描由 pattern 和 max_keys 共同约束。
    """

    type_id = "redis"
    label = "Redis"
    category = "nosql"
    engine = "sampled"
    # 现有真服务证据基于 Redis 5.0.14 社区构建，未覆盖 Redis 7/8。
    requires = ("redis", "duckdb")
    capabilities = {"test_connection", "catalog", "schema", "preview", "sql_query", "semantic_collection"}
    default_port = 6379
    fields = [
        SourceField("host", "Host", required=True, placeholder="127.0.0.1"),
        SourceField("port", "Port", required=True, input_type="number",
                    placeholder="6379"),
        SourceField("password", "Password", secret=True, input_type="password"),
        SourceField("db", "DB Index", input_type="number", placeholder="0"),
        SourceField("datasets", "逻辑表声明", required=True,
                    placeholder="hash:order:*,stream:events,zset:leaderboard"),
        SourceField("max_keys", "单次扫描键数上限", input_type="number",
                    placeholder="5000"),
    ]

    def validate(self, params: dict) -> None:
        from ..access.connectors.sampled_connector import RedisStore

        if not str(params.get("host") or "").strip():
            raise ValueError("host is required")
        _validate_optional_port(params, "port")
        raw = str(params.get("datasets") or "").strip()
        if not raw:
            raise ValueError(
                "datasets 必填：Redis 没有「表」的概念，逻辑表须显式声明"
                "（形如 hash:order:*,stream:events），不支持扫全库自动发现"
            )
        for item in (x.strip() for x in raw.split(",") if x.strip()):
            # 顺带把「拒绝全键扫描」的规则在校验期就执行掉
            RedisStore.parse_dataset(item)

    def build_ref(self, config: dict) -> str:
        return (f"redis://{config.get('host')}:"
                f"{int(config.get('port') or self.default_port)}/"
                f"{int(config.get('db') or 0)}")

    def test_connection(self, config: dict) -> dict:
        from ..access.connectors.base import SourceDefinition
        from ..access.connectors.sampled_connector import SampledStoreConnector

        source = SourceDefinition(
            "connection_test", self.type_id, "connection_test", self.engine, dict(config)
        )
        connector = SampledStoreConnector(source)
        try:
            return connector.test_connection()
        finally:
            connector.close()


@register_source_type
class HBaseAdapter(SourceTypeAdapter):
    """通过 happybase 访问 HBase Thrift Server。

    需要服务端启用 Thrift。已验证范围为 standalone；多 RegionServer、region
    split、HDFS rootdir、Kerberos 和 Thrift2 不在现有验收范围内。
    """

    type_id = "hbase"
    label = "HBase"
    category = "nosql"
    engine = "sampled"
    released = True
    requires = ("happybase", "duckdb")
    capabilities = {"test_connection", "catalog", "schema", "preview", "sql_query", "semantic_collection"}
    default_port = 9090
    fields = [
        SourceField("host", "Thrift Host", required=True, placeholder="10.0.0.1"),
        SourceField("port", "Thrift Port", required=True, input_type="number",
                    placeholder="9090（需集群已 hbase thrift start）"),
        SourceField("sample_size", "Schema 采样行数", input_type="number",
                    placeholder="1000"),
        SourceField("materialize_limit", "单次查询物化行数上限",
                    input_type="number", placeholder="50000"),
    ]

    def validate(self, params: dict) -> None:
        if not str(params.get("host") or "").strip():
            raise ValueError("host is required")
        _validate_optional_port(params, "port")
        for key in ("sample_size", "materialize_limit"):
            raw = params.get(key)
            if raw is None or str(raw).strip() == "":
                continue
            try:
                if int(raw) <= 0:
                    raise ValueError(f"{key} must be a positive integer")
            except (TypeError, ValueError) as exc:
                raise ValueError(f"{key} must be a positive integer") from exc

    def build_ref(self, config: dict) -> str:
        return (f"hbase://{config.get('host')}:"
                f"{int(config.get('port') or self.default_port)}")

    def test_connection(self, config: dict) -> dict:
        from ..access.connectors.base import SourceDefinition
        from ..access.connectors.sampled_connector import SampledStoreConnector

        source = SourceDefinition(
            "connection_test", self.type_id, "connection_test", self.engine, dict(config)
        )
        connector = SampledStoreConnector(source)
        try:
            return connector.test_connection()
        finally:
            connector.close()


@register_source_type
class DdlAdapter(SourceTypeAdapter):
    """提供 DDL 结构元数据，用于建模和知识候选派生。

    不包含业务数据，不支持预览或查询。结构和配对数据库查询分别验证。
    """

    type_id = "ddl"
    label = "DDL 文本"
    category = "other"
    engine = "schema_only"
    requires = ("sqlglot",)
    # 没有 preview / sql_query——它没有数据
    capabilities = {"test_connection", "catalog", "schema", "semantic_collection"}
    fields = [
        SourceField("ddl_text", "CREATE TABLE 语句", required=True,
                    placeholder="CREATE TABLE orders (id BIGINT PRIMARY KEY, ...);"),
        SourceField("dialect", "DDL 方言",
                    placeholder="留空自动识别；可填 postgres / mysql / tsql"),
    ]

    def validate(self, params: dict) -> None:
        text = str(params.get("ddl_text") or "").strip()
        if not text:
            raise ValueError("ddl_text is required for ddl source")
        dialect = str(params.get("dialect") or "").strip().lower()
        if dialect and dialect not in ("postgres", "postgresql", "mysql", "tsql",
                                       "sqlite", "duckdb", "doris"):
            raise ValueError(f"unsupported ddl dialect: {dialect}")
        # 当场解析，解析不出 CREATE TABLE 就不该让它存进去
        from ..access.connectors.schema_only_connector import parse_ddl

        try:
            parse_ddl(text, dialect or None)
        except Exception as exc:
            raise ValueError(str(exc)) from exc

    def build_ref(self, config: dict) -> str:
        """DDL 源 → ``ddl://<指纹>``。

        DDL 文本本身不进 ref（可能很长，且 ref 要能当标识符用）。指纹用于
        同一份 DDL 的幂等识别；结构从数据源配置里读。
        """
        import hashlib

        text = str(config.get("ddl_text") or "")
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]
        return f"ddl://{digest}"

    def test_connection(self, config: dict) -> dict:
        from ..access.connectors.base import SourceDefinition
        from ..access.connectors.schema_only_connector import SchemaOnlyConnector

        source = SourceDefinition(
            "connection_test", self.type_id, "connection_test", self.engine, dict(config)
        )
        connector = SchemaOnlyConnector(source)
        try:
            return connector.test_connection()
        finally:
            connector.close()




@register_source_type
class MongoDbAdapter(SourceTypeAdapter):
    """通过 sampled 引擎推断 schema，并将有界扫描结果物化到 DuckDB。

    聚合使用 SQL 执行；保留采样、类型漂移和截断信息。
    """

    type_id = "mongodb"
    label = "MongoDB"
    category = "nosql"
    engine = "sampled"
    requires = ("pymongo", "duckdb")
    capabilities = {"test_connection", "catalog", "schema", "preview", "sql_query", "semantic_collection"}
    default_port = 27017
    fields = [
        SourceField("host", "Host", required=True, placeholder="127.0.0.1"),
        SourceField("port", "Port", required=True, input_type="number",
                    placeholder="27017"),
        SourceField("user", "User", placeholder="（无认证可留空）"),
        SourceField("password", "Password", secret=True, input_type="password"),
        SourceField("database", "Database", required=True, placeholder="analytics"),
        SourceField("auth_source", "Auth Source", placeholder="admin"),
        SourceField("sample_size", "Schema 采样文档数", input_type="number",
                    placeholder="1000"),
        SourceField("materialize_limit", "单次查询物化行数上限",
                    input_type="number", placeholder="50000"),
    ]

    def validate(self, params: dict) -> None:
        if not str(params.get("host", "")).strip():
            raise ValueError("host is required")
        if not str(params.get("database", "")).strip():
            raise ValueError("database is required for mongodb source")
        _validate_optional_port(params, "port")
        for key in ("sample_size", "materialize_limit"):
            raw = params.get(key)
            if raw is None or str(raw).strip() == "":
                continue
            try:
                if int(raw) <= 0:
                    raise ValueError(f"{key} must be a positive integer")
            except (TypeError, ValueError) as exc:
                raise ValueError(f"{key} must be a positive integer") from exc

    def build_ref(self, config: dict) -> str:
        return (f"mongodb://{config.get('host')}:"
                f"{int(config.get('port') or self.default_port)}/"
                f"{config.get('database')}")

    def test_connection(self, config: dict) -> dict:
        from ..access.connectors.base import SourceDefinition
        from ..access.connectors.sampled_connector import SampledStoreConnector

        source = SourceDefinition(
            "connection_test", self.type_id, "connection_test", self.engine, dict(config)
        )
        connector = SampledStoreConnector(source)
        try:
            return connector.test_connection()
        finally:
            connector.close()


@register_source_type
class FtpAdapter(SourceTypeAdapter):
    """通过 staged 引擎下载 FTP/SFTP 文件并交给 DuckDB 查询。

    FTP 的凭据和数据均为明文；SFTP 使用加密传输并校验服务器密钥。
    """

    type_id = "ftp"
    label = "FTP / SFTP"
    category = "file"
    engine = "staged"
    # FTP 使用标准库；类型同时提供 SFTP，因此统一检查 Paramiko 依赖。
    requires = ("duckdb", "paramiko")
    capabilities = {"test_connection", "catalog", "schema", "preview", "sql_query", "semantic_collection"}
    protocols = ("sftp", "ftp")
    formats = ("csv", "parquet", "json")
    fields = [
        SourceField("protocol", "Protocol", required=True,
                    placeholder="sftp（推荐）或 ftp（明文传输，不加密）"),
        SourceField("host", "Host", required=True, placeholder="10.0.0.1"),
        SourceField("port", "Port", input_type="number", placeholder="sftp=22 / ftp=21"),
        SourceField("user", "User", required=True, placeholder="readonly"),
        SourceField("password", "Password", secret=True, input_type="password"),
        SourceField("known_hosts", "SFTP known_hosts file",
                    placeholder="本地可信 known_hosts 文件；留空使用用户默认文件"),
        SourceField("host_key_sha256", "SFTP host key fingerprint",
                    placeholder="SHA256:...（与 known_hosts 二选一）"),
        SourceField("path", "Remote Path (glob)", required=True,
                    placeholder="/data/orders/*.csv"),
        SourceField("format", "Format", required=True, placeholder="csv"),
        SourceField("table_name", "Table Name", placeholder="data"),
    ]

    def validate(self, params: dict) -> None:
        protocol = str(params.get("protocol") or "").strip().lower()
        if protocol not in self.protocols:
            raise ValueError(f"protocol must be {' or '.join(self.protocols)}")
        if protocol == "sftp":
            known_hosts = str(params.get("known_hosts") or "").strip()
            fingerprint = str(params.get("host_key_sha256") or "").strip()
            if known_hosts and fingerprint:
                raise ValueError("choose known_hosts or host_key_sha256, not both")
            if fingerprint and not re.fullmatch(r"SHA256:[A-Za-z0-9+/]{43}=?", fingerprint):
                raise ValueError("host_key_sha256 must be an OpenSSH SHA256 fingerprint")
        if not str(params.get("host") or "").strip():
            raise ValueError("host is required")
        if not str(params.get("user") or "").strip():
            raise ValueError("user is required for ftp/sftp source")
        _validate_optional_port(params, "port")
        remote = str(params.get("path") or "").strip()
        if not remote:
            raise ValueError("path is required for ftp/sftp source")
        if ".." in remote:
            # 远端路径不会变成本地写入路径（缓存目录按哈希定位），但 ``..``
            # 在远端侧也是越权读取的信号，直接拒。
            raise ValueError("path must not contain '..'")
        if str(params.get("format") or "").strip().lower() not in self.formats:
            raise ValueError(f"format must be {', '.join(self.formats)}")

    def build_ref(self, config: dict) -> str:
        """FTP 源 → duckdb:// ref（指向远端 URI，由 codec 负责暂存后再查）。

        凭据不进 ref：ref 只带 protocol://host:port/path，凭据留在数据源配置里，
        与 MySQL 族「完整 ref 凭据为空、按连接四元组查」同一纪律。
        """
        from dataswarm.knowledge.engine.access.db_connector import build_file_source_ref

        protocol = str(config.get("protocol") or "sftp").strip().lower()
        default_port = 22 if protocol == "sftp" else 21
        port = int(config.get("port") or default_port)
        remote = str(config.get("path") or "")
        location = f"{protocol}://{config.get('host')}:{port}{remote}"
        return build_file_source_ref(
            self.type_id, location,
            str(config.get("table_name") or "") or None,
        )

    def test_connection(self, config: dict) -> dict:
        from ..access.connectors.base import SourceDefinition
        from ..access.connectors.staged_connector import StagedFileConnector

        source = SourceDefinition(
            "connection_test", self.type_id, "connection_test", self.engine, dict(config)
        )
        connector = StagedFileConnector(source)
        try:
            return connector.test_connection()
        finally:
            connector.close()


@register_source_type
class HdfsAdapter(FtpAdapter):
    """通过 WebHDFS 下载到受控缓存后查询，复用 staged 文件路径。

    已验证范围为 Hadoop 3.3.6 伪分布式；Kerberos/SPNEGO、HA NameNode、
    Hadoop 2 端口形态和 swebhdfs 尚未覆盖。
    """

    type_id = "hdfs"
    label = "HDFS"
    released = True
    requires = ("requests", "duckdb")
    protocols = ("webhdfs",)
    capabilities = FtpAdapter.capabilities | {"semantic_collection"}
    fields = [
        SourceField("protocol", "Protocol", required=True, placeholder="webhdfs"),
        SourceField("host", "NameNode Host", required=True, placeholder="10.0.0.1"),
        SourceField("port", "NameNode HTTP Port", input_type="number",
                    placeholder="9870（Hadoop 3）/ 50070（Hadoop 2）"),
        SourceField("user", "Proxy User", required=True, placeholder="hdfs"),
        SourceField("password", "Password", secret=True, input_type="password",
                    placeholder="（简单认证通常留空；Kerberos 暂不支持）"),
        SourceField("path", "HDFS Path (glob)", required=True,
                    placeholder="/warehouse/orders/*.parquet"),
        SourceField("format", "Format", required=True, placeholder="parquet"),
        SourceField("table_name", "Table Name", placeholder="data"),
        SourceField("use_https", "使用 HTTPS", placeholder="留空=否"),
        SourceField("use_proxy", "经 HTTP 代理访问",
                    placeholder="留空=直连（OPEN 会被重定向到 DataNode 内网地址，"
                                "走代理通常会 502）"),
    ]

    def build_ref(self, config: dict) -> str:
        from dataswarm.knowledge.engine.access.db_connector import build_file_source_ref

        port = int(config.get("port") or 9870)
        remote = str(config.get("path") or "")
        location = f"webhdfs://{config.get('host')}:{port}{remote}"
        return build_file_source_ref(
            self.type_id, location, str(config.get("table_name") or "") or None,
        )


@register_source_type
class ParquetAdapter(SourceTypeAdapter):
    type_id = "parquet"
    label = "Parquet"
    category = "file"
    engine = "duckdb"
    requires = ("duckdb",)
    capabilities = {"test_connection", "catalog", "schema", "preview", "sql_query", "semantic_collection"}
    fields = [
        SourceField("location", "File Path or URI", required=True, placeholder="orders/*.parquet"),
        SourceField("table_name", "Table Name", placeholder="data"),
    ]

    def validate(self, params: dict) -> None:
        location = str(params.get("location") or params.get("path") or "").strip()
        if not location:
            raise ValueError(f"location is required for {self.type_id} source")
        _validate_file_location(location, self.type_id)

    def build_ref(self, config: dict) -> str:
        """构造包含文件位置和类型的 duckdb:// ref，供治理接口解析。"""
        from dataswarm.knowledge.engine.access.db_connector import build_file_source_ref

        return build_file_source_ref(
            self.type_id,
            str(config.get("location") or config.get("path") or ""),
            str(config.get("table_name") or "") or None,
        )

    def test_connection(self, config: dict) -> dict:
        from ..access.connectors.base import SourceDefinition
        from ..access.connectors.duckdb_connector import DuckDBConnector

        source = SourceDefinition("connection_test", self.type_id, "connection_test", self.engine, dict(config))
        return DuckDBConnector(source).test_connection()


@register_source_type
class JsonAdapter(ParquetAdapter):
    type_id = "json"
    label = "JSON"


@register_source_type
class DuckDBAdapter(ParquetAdapter):
    """已有 DuckDB 单文件库；表名来自库内目录，不生成文件视图。"""

    type_id = "duckdb"
    label = "DuckDB (Native File)"
    category = "relational"
    fields = [
        SourceField("location", "Database File Path", required=True,
                    placeholder="D:/data/analytics.duckdb"),
    ]

    def validate(self, params: dict) -> None:
        from ..access.connectors.paths import resolve_local_path

        location = str(params.get("location") or params.get("path") or "").strip()
        if not location or location == ":memory:" or "://" in location or any(
            char in location for char in "*?"
        ):
            raise ValueError("DuckDB requires an existing local database file")
        try:
            path = resolve_local_path(location)
        except Exception as exc:
            raise ValueError(str(exc)) from exc
        if not path.is_file():
            raise ValueError("DuckDB location must be a database file")

    def build_ref(self, config: dict) -> str:
        from dataswarm.knowledge.engine.access.db_connector import build_file_source_ref
        from ..access.connectors.paths import resolve_local_path

        # 相对路径以配置的数据根目录解析；持久化绝对路径避免绑定后随 cwd 漂移。
        location = str(config.get("location") or config.get("path") or "").strip()
        return build_file_source_ref(self.type_id, str(resolve_local_path(location)))


@register_source_type
class S3Adapter(SourceTypeAdapter):
    """S3 兼容对象存储（AWS S3 / MinIO / Ceph RGW）。

    走 DuckDB httpfs 扩展直读，无需额外 Python 依赖——
    ``DuckDBConnector._configure_object_store`` 已实现 ``INSTALL/LOAD httpfs``
    与 s3_region / s3_endpoint / s3_access_key_id / s3_secret_access_key 配置。
    """

    type_id = "s3"
    label = "S3 / MinIO"
    category = "file"
    engine = "duckdb"
    requires = ("duckdb",)
    capabilities = {"test_connection", "catalog", "schema", "preview", "sql_query", "semantic_collection"}
    #: 允许的 location scheme（子类改这一行即换存储，见 OssAdapter）。
    uri_schemes: tuple[str, ...] = ("s3://", "s3a://")
    #: DuckDB 支持的文件格式（_view_sql 的三个 reader 分支）。
    formats = ("csv", "parquet", "json")
    fields = [
        SourceField("location", "S3 URI", required=True, placeholder="s3://bucket/path/*.parquet"),
        SourceField("format", "Format", required=True, placeholder="parquet"),
        SourceField("table_name", "Table Name", placeholder="data"),
        SourceField("endpoint", "Endpoint",
                    placeholder="s3.example.com 或 http://127.0.0.1:9000（留空=AWS）"),
        SourceField("region", "Region", placeholder="us-east-1"),
        SourceField("access_key", "Access Key"),
        SourceField("secret_key", "Secret Key", secret=True, input_type="password"),
        # 留空时按 endpoint 推断 HTTPS 和寻址方式：
        # 带 http:// → 关 SSL；配了 endpoint → path-style。裸 host:port 不带 scheme
        # 时 SSL 保持开启（安全默认），自建 HTTP 端点需在此显式填 false。
        SourceField("use_ssl", "使用 HTTPS",
                    placeholder="留空按 endpoint 推断；自建 HTTP 端点填 false"),
        SourceField("url_style", "URL 寻址方式",
                    placeholder="留空自动：配了 endpoint 用 path，AWS 用 vhost"),
    ]

    def validate(self, params: dict) -> None:
        location = str(params.get("location") or "").strip()
        if not location.lower().startswith(self.uri_schemes):
            raise ValueError(
                f"location must be a {' or '.join(self.uri_schemes)} URI"
            )
        if str(params.get("format") or "").strip().lower() not in set(self.formats):
            raise ValueError(f"format must be {', '.join(self.formats)}")
        # 用户提供的 endpoint 仍需经过地址边界校验。
        _validate_object_store_endpoint(str(params.get("endpoint") or ""), allow_loopback=self.type_id == "s3")

    def build_ref(self, config: dict) -> str:
        """构造对象存储的 duckdb:// ref；endpoint 和凭据保留在配置中。"""
        from dataswarm.knowledge.engine.access.db_connector import build_file_source_ref

        return build_file_source_ref(
            self.type_id,
            str(config.get("location") or ""),
            str(config.get("table_name") or "") or None,
        )

    def test_connection(self, config: dict) -> dict:
        from ..access.connectors.base import SourceDefinition
        from ..access.connectors.duckdb_connector import DuckDBConnector

        source = SourceDefinition("connection_test", self.type_id, "connection_test", self.engine, dict(config))
        return DuckDBConnector(source).test_connection()


@register_source_type
class OssAdapter(S3Adapter):
    """阿里云 OSS —— 走 S3 兼容端点，与 S3Adapter 同一套执行路径。

    阿里云原厂的 S3 兼容端点形如
    ``https://s3.oss-cn-hangzhou.aliyuncs.com``，需要显式使用 ``vhost`` 寻址，
    region 填实际地域 ID（如 ``cn-hangzhou``）。本地 S3 兼容服务的验证不代表
    阿里云原厂鉴权和寻址已通过验收。

    边界：不支持 OSS 私有协议特性（如 Bucket 回源规则、图片处理参数）。
    """

    type_id = "oss"
    label = "OSS"
    uri_schemes = ("oss://", "s3://")
    fields = [
        SourceField("location", "OSS URI", required=True, placeholder="oss://bucket/path/*.parquet"),
        SourceField("format", "Format", required=True, placeholder="parquet"),
        SourceField("table_name", "Table Name", placeholder="data"),
        SourceField(
            "endpoint", "Endpoint", required=True,
            placeholder="https://s3.oss-cn-hangzhou.aliyuncs.com",
        ),
        SourceField("region", "Region", placeholder="cn-hangzhou"),
        SourceField("access_key", "AccessKey ID"),
        SourceField("secret_key", "AccessKey Secret", secret=True, input_type="password"),
        SourceField("use_ssl", "使用 HTTPS", placeholder="阿里云填 true（HTTPS）"),
        SourceField("url_style", "URL 寻址方式", placeholder="阿里云填 vhost；兼容服务按其配置填写"),
    ]

    def validate(self, params: dict) -> None:
        super().validate(params)
        # OSS 没有默认 endpoint（不像 AWS 有 s3.amazonaws.com），留空必然连不上，
        # 与其让用户建完源才发现，不如在校验期要求填。
        if not str(params.get("endpoint") or "").strip():
            raise ValueError("endpoint is required for OSS (例: https://s3.oss-cn-hangzhou.aliyuncs.com)")


def _validate_dir_has_files(resolved, path, patterns, label: str) -> None:
    """目录源注册时校验目录内容（F-083 P1，csv/excel 同款）。

    空目录此前只在 test_connection 暴露——create/bind 全过，直到语义采集
    才以无指引的 ConnectorError 失败（excel 评测实证）。仅在路径已是目录
    时校验：不存在的路径保持 must_exist=False 语义（支持先注册后落盘的
    单文件场景），不收紧行为面。
    """
    if not resolved.is_dir():
        return
    if isinstance(patterns, str):
        patterns = (patterns,)
    # 逐模式 any()（双层 any 的 generator-of-generator 陷阱：any() 迭代到的
    # 元素是 glob 对象本身，恒 truthy——has_files 曾因此恒真、校验静默失效，
    # 端到端实测抓出（单测未覆盖空目录路径时的教训））
    try:
        for pattern in patterns:
            if any(resolved.glob(pattern)):
                return
    except OSError as exc:
        raise ValueError(f"cannot read directory {path}: {exc}") from exc
    raise ValueError(f"directory contains no {label} workbooks/files: {path}")


@register_source_type
class CsvAdapter(SourceTypeAdapter):
    type_id = "csv"
    label = "CSV"
    category = "file"
    engine = "duckdb"
    requires = ("duckdb",)
    capabilities = {"test_connection", "catalog", "schema", "preview", "sql_query", "semantic_collection"}
    fields = [
        SourceField("path", "File or Directory Path", required=True, placeholder="D:/data/orders.csv or D:/data"),
    ]

    def validate(self, params: dict) -> None:
        path = str(params.get("path", "")).strip()
        if not path:
            raise ValueError("path is required for csv source")
        from ..access.connectors.paths import resolve_local_path

        try:
            resolved = resolve_local_path(path, must_exist=False)
        except Exception as exc:
            raise ValueError(str(exc)) from exc
        _validate_dir_has_files(resolved, path, "*.csv", "CSV")

    def build_ref(self, config: dict) -> str:
        """CSV 源 → duckdb:// ref（经 db_connector 桥接 DuckDBConnector，与 doris 同构）。"""
        from dataswarm.knowledge.engine.access.db_connector import build_file_source_ref

        return build_file_source_ref("csv", str(config.get("path", "")))

    def test_connection(self, config: dict) -> dict:
        path = Path(str(config.get("path", ""))).expanduser()
        if not path.exists():
            return {"ok": False, "error": f"file not found: {path}"}
        if path.is_dir() and not any(path.glob("*.csv")):
            return {"ok": False, "error": f"directory contains no CSV files: {path}"}
        # Existence is not readability: a non-UTF-8 file only fails once rows are read,
        # so read one row through the same DuckDB path the catalog and queries use.
        from ..access.connectors.base import SourceDefinition
        from ..access.connectors.duckdb_connector import DuckDBConnector

        source = SourceDefinition("connection_test", self.type_id, "connection_test", self.engine, dict(config))
        result = DuckDBConnector(source).test_connection()
        if not result.get("ok"):
            return result
        return {"ok": True, "message": "CSV file or directory is readable"}


@register_source_type
class ExcelAdapter(SourceTypeAdapter):
    type_id = "excel"
    label = "Excel"
    category = "file"
    engine = "duckdb"
    requires = ("duckdb", "openpyxl")
    capabilities = {"test_connection", "catalog", "schema", "preview", "sql_query", "semantic_collection"}
    fields = [
        SourceField("path", "File or Directory Path", required=True, placeholder="D:/data/orders.xlsx or D:/data"),
        SourceField("sheet", "Worksheet", placeholder="first sheet"),
    ]

    def validate(self, params: dict) -> None:
        path = str(params.get("path", "")).strip()
        if not path:
            raise ValueError("path is required for excel source")
        from ..access.connectors.paths import resolve_local_path

        try:
            resolved = resolve_local_path(path, must_exist=False)
        except Exception as exc:
            raise ValueError(str(exc)) from exc
        _validate_dir_has_files(resolved, path, ("*.xlsx", "*.xlsm", "*.xls"), "Excel")
        if str(params.get("sheet") or "").strip() and Path(resolved).is_dir():
            raise ValueError("sheet applies to a single workbook, not a directory")

    def build_ref(self, config: dict) -> str:
        """Excel 源 → duckdb:// ref（_prepare 经 pandas.read_excel 注册 VIEW；目录则每文件一视图）。"""
        from dataswarm.knowledge.engine.access.db_connector import build_file_source_ref

        return build_file_source_ref("excel", str(config.get("path", "")), sheet=str(config.get("sheet") or ""))

    def test_connection(self, config: dict) -> dict:
        path = Path(str(config.get("path", ""))).expanduser()
        if not path.exists():
            return {"ok": False, "error": f"file not found: {path}"}
        if path.is_dir():
            workbooks = [p for p in path.iterdir() if p.suffix.lower() in (".xlsx", ".xlsm", ".xls")]
            if not workbooks:
                return {"ok": False, "error": f"directory contains no Excel workbooks: {path}"}
            return {"ok": True, "message": f"{len(workbooks)} workbook(s) readable"}
        if path.suffix.lower() not in (".xlsx", ".xlsm", ".xls"):
            return {"ok": False, "error": "only .xls / .xlsx / .xlsm workbooks are supported"}
        if path.suffix.lower() == ".xls":
            try:
                import xlrd

                workbook = xlrd.open_workbook(str(path))
                sheets = workbook.sheet_names()
                workbook.release_resources()
            except ImportError:
                return {"ok": False, "error": "xlrd is required for .xls (Excel 97-2003) workbooks"}
            except Exception as exc:
                return {"ok": False, "error": str(exc)}
            return _workbook_sheet_result(sheets, config)
        try:
            from openpyxl import load_workbook

            workbook = load_workbook(path, read_only=True)
            sheets = list(workbook.sheetnames)
            workbook.close()
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
        return _workbook_sheet_result(sheets, config)


def _workbook_sheet_result(sheets: list[str], config: dict) -> dict:
    """Check the chosen worksheet exists; name the others so a cover sheet is easy to skip."""
    wanted = str(config.get("sheet") or "").strip()
    if wanted and wanted not in sheets:
        return {"ok": False, "error": f"worksheet not found: {wanted}; available: {', '.join(sheets)}"}
    reading = wanted or (sheets[0] if sheets else "")
    message = "workbook readable"
    if len(sheets) > 1:
        message += f"; reading sheet '{reading}' of {len(sheets)}: {', '.join(sheets)}"
    return {"ok": True, "message": message, "sheets": sheets}


# ==========================================================================
# 规划中的类型（目录可见、弹窗置灰，创建/测试连接会被拒绝）
# 分类参考主流数仓数据源：关系型 / NoSQL / 文件与对象存储 / API 与业务系统 / 消息队列与大数据
# ==========================================================================
_PLANNED_SOURCE_TYPES: list[tuple[str, str, str]] = [
    ("oracle", "Oracle", "relational"),
    # 已有适配器的类型在各自类中声明发布状态，不在此重复注册。
    ("rest_api", "RESTful API", "api"),
    ("webhook", "Webhook", "api"),
    ("erp", "ERP", "api"),
    ("crm", "CRM", "api"),
    ("oa", "OA", "api"),
    ("kafka", "Kafka", "message"),
    ("rabbitmq", "RabbitMQ", "message"),
    ("rocketmq", "RocketMQ", "message"),
    ("hive", "Hive", "message"),
    ("spark", "Spark", "message"),
]


def _register_planned_source_types() -> None:
    for planned_type_id, planned_label, planned_category in _PLANNED_SOURCE_TYPES:

        class PlannedSourceType(SourceTypeAdapter):
            type_id = planned_type_id
            label = planned_label
            category = planned_category
            released = False

            def validate(self, params: dict) -> None:
                raise ValueError(f"source type '{self.type_id}' is not available yet")

            def build_ref(self, config: dict) -> str:
                raise ValueError(f"source type '{self.type_id}' is not available yet")

            def test_connection(self, config: dict) -> dict:
                return {"ok": False, "error": f"source type '{self.type_id}' is not available yet"}

        register_source_type(PlannedSourceType)


_register_planned_source_types()
