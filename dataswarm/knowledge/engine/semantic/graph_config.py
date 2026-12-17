# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Instance-owned Neo4j settings. The environment seeds legacy instances only."""
from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from urllib.parse import urlsplit

from cryptography.fernet import InvalidToken
from filelock import FileLock

from ..common.paths import get_user_workspace_dir
from ..common.settings_store import Conflict, ConnectionFailed, credential_cipher, store_snapshot


@dataclass(frozen=True)
class GraphConfig:
    """An immutable connection snapshot for one graph consumer."""

    enabled: bool = False
    uri: str = ""
    username: str = ""
    password: str = field(default="", repr=False)
    database: str = "neo4j"
    revision: int = 0

    def public(self) -> dict:
        """Expose saved status, never a password or legacy credentials encoded in the URI."""
        return {"enabled": self.enabled, "uri": self.uri if _valid_uri(self.uri) else "",
                "username": self.username, "database": self.database, "revision": self.revision,
                "password_set": bool(self.password)}


def _path() -> Path:
    return get_user_workspace_dir() / "config" / "graph.json"


def _legacy() -> GraphConfig:
    return GraphConfig(
        enabled=os.getenv("SEMANTICA_GRAPH_ENABLED", "").strip().lower() in {"true", "1", "on", "yes", "enabled"},
        uri=os.getenv("SEMANTICA_URI", "").strip(),
        username=os.getenv("SEMANTICA_USERNAME", "").strip(),
        password=os.getenv("SEMANTICA_PASSWORD", "").strip(),
        database=os.getenv("SEMANTICA_DATABASE", "").strip() or "neo4j",
    )


def load() -> GraphConfig:
    """Read one consistent version. Never silently replace a corrupt file with environment values."""
    try:
        data = json.loads(_path().read_text(encoding="utf-8"))
    except FileNotFoundError:
        return _legacy()
    try:
        if not isinstance(data, dict) or "password" in data:
            raise TypeError
        encrypted = data.pop("encrypted_password", "")
        if not isinstance(encrypted, str):
            raise TypeError
        password = credential_cipher(_path().with_suffix(".key")).decrypt(encrypted.encode()).decode() if encrypted else ""
        config = GraphConfig(password=password, **data)
        if type(config.enabled) is not bool or type(config.revision) is not int or any(
            not isinstance(value, str) for value in (config.uri, config.username, config.database, config.password)
        ):
            raise TypeError
    except (TypeError, InvalidToken):
        raise ValueError("图谱配置或凭据无法读取") from None
    return config


def _store(target: Path, config: GraphConfig) -> None:
    # mkstemp creates the file with user-only permissions on POSIX.
    data = asdict(config)
    password = data.pop("password")
    if password:
        data["encrypted_password"] = credential_cipher(target.with_suffix(".key"), create=True).encrypt(password.encode()).decode()
    store_snapshot(target, data)


def migrate() -> None:
    """Snapshot legacy settings once, including explicit disablement."""
    path = _path()
    if path.exists() or not any(os.getenv("SEMANTICA_" + k) for k in (
        "GRAPH_ENABLED", "URI", "USERNAME", "PASSWORD", "DATABASE"
    )):
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with FileLock(str(path) + ".lock", timeout=5):
        if not path.exists():
            _store(path, replace(_legacy(), revision=1))


def _valid_uri(uri: str) -> bool:
    try:
        parsed = urlsplit(uri)
        return bool(parsed.scheme in {"bolt", "bolt+s", "bolt+ssc", "neo4j", "neo4j+s", "neo4j+ssc"}
                    and parsed.hostname and parsed.username is None and parsed.port != 0
                    and not parsed.path and not parsed.query and not parsed.fragment
                    and not any(c.isspace() or c in "\\@?#" or ord(c) < 32 for c in uri))
    except ValueError:
        return False


def _draft(current: GraphConfig, body: dict) -> GraphConfig:
    if set(body) - {"enabled", "uri", "database", "username", "password", "clear_password", "revision"}:
        raise ValueError("存在不支持的配置项")
    if type(body.get("revision")) is not int or body["revision"] != current.revision:
        raise Conflict("配置已更新，请重新读取后再操作")
    if type(body.get("enabled")) is not bool or type(body.get("clear_password", False)) is not bool:
        raise ValueError("开关值必须为布尔类型")
    if body.get("clear_password") and body["enabled"]:
        raise ValueError("启用图投影时不能清除密码")
    if body.get("clear_password") and "password" in body:
        raise ValueError("不能同时替换和清除密码")
    values = {}
    for key, limit in (("uri", 1024), ("username", 256), ("database", 256), ("password", 4096)):
        raw = body.get(key, getattr(current, key))
        if not isinstance(raw, str) or len(raw) > limit or any(ord(c) < 32 for c in raw):
            raise ValueError("图谱配置字段格式错误")
        values[key] = raw if key == "password" else raw.strip()
    values["database"] = values["database"] or "neo4j"
    if values["uri"] and not _valid_uri(values["uri"]):
        raise ValueError("请填写不含账号、密码或参数的 bolt 或 neo4j 地址")
    if body.get("clear_password"):
        values["password"] = ""
    elif "password" in body and not values["password"]:
        raise ValueError("清除密码需要明确选择清除操作")
    elif current.password and "password" not in body and any(
            values[k] != getattr(current, k) for k in ("uri", "database", "username")):
        raise ValueError("更换地址、数据库或用户名时请重新输入密码")
    return GraphConfig(enabled=body["enabled"], revision=current.revision, **values)


def _probe(config: GraphConfig) -> None:
    """Test authentication and a read on the selected database, without writing graph data."""
    if not (config.uri and config.username and config.password):
        raise ValueError("请填写连接地址、用户名和密码")
    try:
        from neo4j import READ_ACCESS, GraphDatabase
        from neo4j.exceptions import DriverError, Neo4jError
    except ImportError:
        raise ConnectionFailed("知识服务未安装 Neo4j 驱动") from None

    try:
        with (
            GraphDatabase.driver(config.uri, auth=(config.username, config.password),
                                 connection_timeout=5, connection_acquisition_timeout=8,
                                 max_transaction_retry_time=0) as driver,
            driver.session(database=config.database, default_access_mode=READ_ACCESS) as session,
        ):
            session.run("RETURN 1 AS ok").consume()
    except (DriverError, Neo4jError, OSError, ValueError, RuntimeError):
        # Driver errors can include connection details and server-provided text.
        raise ConnectionFailed("无法连接目标数据库，请核对地址、凭据、数据库名及访问权限") from None


def apply(body: dict, *, test_only: bool) -> dict:
    """Check a draft before replacing the active version, without holding a lock over network IO."""
    current = load()
    candidate = _draft(current, body)
    if candidate.enabled or test_only:
        _probe(candidate)
    if test_only:
        return {"ok": True, "revision": current.revision}
    path = _path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with FileLock(str(path) + ".lock", timeout=5):
        if load() != current:
            raise Conflict("配置已更新，请重新读取后再操作")
        saved = replace(candidate, revision=current.revision + 1)
        _store(path, saved)
    return saved.public()
