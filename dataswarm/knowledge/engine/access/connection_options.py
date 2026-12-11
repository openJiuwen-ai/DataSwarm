"""Shared connection configuration validation; no connections or credential lookup."""
import re

_PG_SCHEMA_RE = re.compile(r'^[^\s,"\'\\;]+$')


def pg_search_path_options(schema) -> str:
    """PostgreSQL 协议族数据源的 ``Schema`` 字段 → libpq ``options`` 片段。

    配置了 schema 时，裸表名按 ``"<schema>", public`` 的顺序解析，与用户在表单里选的
    schema 一致；未配置时返回空串，保持服务端默认 search_path。浏览预览、db-ref
    连接串和 psycopg 直连共用此函数。

    Raises:
        ValueError: schema 不是单个标识符。
    """
    value = str(schema or "").strip()
    if not value:
        return ""
    if not _PG_SCHEMA_RE.match(value):
        raise ValueError("schema must be a single identifier (no spaces, commas, quotes or backslashes)")
    return f'-c search_path="{value}",public'


_TRUE_FLAGS = {"true", "1", "yes"}
_FALSE_FLAGS = {"false", "0", "no", ""}
#: ODBC Encrypt 取值；true / false 归一为 yes / no，留空表示沿用驱动默认（ODBC 18 为 yes）。
_SQLSERVER_ENCRYPT_VALUES = {"yes": "yes", "true": "yes", "mandatory": "mandatory",
                             "no": "no", "false": "no", "optional": "optional", "strict": "strict"}


def sqlserver_tls_options(config: dict) -> dict[str, str]:
    """SQL Server 连接的 ODBC TLS 关键字（Encrypt / TrustServerCertificate）。

    ODBC Driver 18 默认 Encrypt=yes 并校验服务端证书，自签证书的实例需要
    TrustServerCertificate=yes 才能连上。未填写时不输出任何关键字，保持驱动默认。
    浏览预览、db-ref 连接串和 pyodbc 直连三条路径共用此函数，避免行为分叉。

    Raises:
        ValueError: 取值非法，或 strict 模式与信任服务器证书同时开启。
    """
    encrypt_raw = str(config.get("encrypt") or "").strip().lower()
    if encrypt_raw and encrypt_raw not in _SQLSERVER_ENCRYPT_VALUES:
        raise ValueError("encrypt must be one of yes / no / strict")
    trust_raw = str(config.get("trust_server_certificate") or "").strip().lower()
    if trust_raw not in _TRUE_FLAGS | _FALSE_FLAGS:
        raise ValueError("trust_server_certificate must be true or false")
    options: dict[str, str] = {}
    encrypt = _SQLSERVER_ENCRYPT_VALUES.get(encrypt_raw, "")
    if encrypt:
        options["Encrypt"] = encrypt
    if trust_raw in _TRUE_FLAGS:
        if encrypt == "strict":
            raise ValueError("strict 加密始终校验服务端证书，不能同时信任服务器证书")
        options["TrustServerCertificate"] = "yes"
    return options

