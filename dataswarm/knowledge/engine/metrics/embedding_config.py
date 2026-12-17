# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Instance-level embedding settings and a stateless OpenAI-compatible connection test."""
from __future__ import annotations

import asyncio
import json
import math
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from cryptography.fernet import InvalidToken
from filelock import FileLock

from ..common.paths import get_user_workspace_dir
from ..common.settings_store import Conflict, ConnectionFailed, credential_cipher, store_snapshot
from . import embedding


@dataclass(frozen=True)
class EmbeddingConfig:
    """A versioned service connection independent of the chat memory model."""

    base_url: str = ""
    model: str = ""
    api_key: str = field(default="", repr=False)
    enabled: bool = False
    revision: int = 0

    def public(self) -> dict:
        """Expose only non-secret connection metadata."""
        return {"base_url": self.base_url if _valid_url(self.base_url) else "", "model": self.model,
                "enabled": self.enabled, "revision": self.revision, "api_key_set": bool(self.api_key)}


def _path() -> Path:
    return get_user_workspace_dir() / "config" / "embedding.json"


def load_saved() -> EmbeddingConfig | None:
    """Read a saved snapshot. Only a missing file enables legacy lookup."""
    path = _path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    if not isinstance(data, dict) or "api_key" in data:
        raise ValueError("向量配置文件格式错误")
    try:
        encrypted = data.pop("encrypted_api_key", "")
        if not isinstance(encrypted, str):
            raise TypeError
        key = credential_cipher(path.with_suffix(".key")).decrypt(encrypted.encode()).decode() if encrypted else ""
        result = EmbeddingConfig(api_key=key, **data)
        if (type(result.enabled) is not bool or type(result.revision) is not int
                or not isinstance(result.model, str) or not isinstance(result.base_url, str)):
            raise TypeError
        return result
    except (InvalidToken, TypeError):
        raise ValueError("向量配置或凭据无法读取") from None


def load() -> EmbeddingConfig:
    """Show existing environment and knowledge.yaml settings until the first save."""
    saved = load_saved()
    if saved is not None:
        return saved
    legacy = embedding.legacy_settings()
    return EmbeddingConfig(base_url=legacy["base_url"], model=legacy["model"], api_key=legacy["api_key"],
                           enabled=all(legacy.values()))


def _valid_url(value: str) -> bool:
    try:
        url = urlsplit(value)
        return bool(url.scheme in {"http", "https"} and url.hostname and url.username is None
                    and url.port != 0 and not url.query and not url.fragment
                    and not any(c.isspace() or c in "\\?#" or ord(c) < 32 for c in value))
    except ValueError:
        return False


def _draft(current: EmbeddingConfig, body: dict) -> EmbeddingConfig:
    if set(body) - {"enabled", "base_url", "model", "api_key", "clear_api_key", "revision"}:
        raise ValueError("存在不支持的配置项")
    if type(body.get("revision")) is not int or body["revision"] != current.revision:
        raise Conflict("配置已更新，请重新读取后再操作")
    if type(body.get("enabled")) is not bool or type(body.get("clear_api_key", False)) is not bool:
        raise ValueError("开关值必须为布尔类型")
    values = {}
    for name, limit in (("base_url", 2048), ("model", 256), ("api_key", 4096)):
        raw = body.get(name, getattr(current, name))
        if not isinstance(raw, str) or len(raw) > limit or any(ord(c) < 32 for c in raw):
            raise ValueError("向量配置字段格式错误")
        values[name] = raw.strip()
    base = values["base_url"].rstrip("/")
    if base and not _valid_url(base):
        raise ValueError("请填写不含凭据、查询参数的 HTTP 或 HTTPS 地址")
    if body.get("clear_api_key"):
        if body["enabled"] or "api_key" in body:
            raise ValueError("请先停用并明确选择清除密钥")
        values["api_key"] = ""
    elif "api_key" in body and not values["api_key"]:
        raise ValueError("清除密钥需要明确选择清除操作")
    elif current.api_key and "api_key" not in body and base != current.base_url.rstrip("/"):
        raise ValueError("更换服务地址时请重新输入密钥")
    return EmbeddingConfig(**{**values, "base_url": base}, enabled=body["enabled"], revision=current.revision)


async def _probe(config: EmbeddingConfig) -> int:
    if not all((config.model, config.base_url, config.api_key)):
        raise ValueError("请填写模型、服务地址和密钥")
    url = config.base_url.removesuffix("/embeddings") + "/embeddings"
    try:
        async with httpx.AsyncClient(timeout=15, follow_redirects=False) as client:
            vectors = await asyncio.wait_for(embedding._post_embeddings(
                client, url, {"Authorization": "Bearer " + config.api_key}, config.model, ["ping"]), 20)
        if len(vectors) != 1 or not isinstance(vectors[0], list) or not vectors[0] or not all(
                type(n) in (float, int) and math.isfinite(n) for n in vectors[0]):
            raise ConnectionFailed("模型未返回有效向量")
        return len(vectors[0])
    except (TimeoutError, httpx.TimeoutException):
        raise ConnectionFailed("向量服务连接超时") from None
    except (httpx.HTTPError, RuntimeError, AttributeError, TypeError, ValueError, OverflowError):
        raise ConnectionFailed("向量服务未返回有效结果，请核对地址、模型和密钥") from None


def apply(body: dict, *, test_only: bool) -> dict:
    """Probe the draft before commit. Never log a provider response or a submitted credential."""
    current = load()
    candidate = _draft(current, body)
    if candidate.enabled or test_only:
        dims = asyncio.run(_probe(candidate))
        if test_only:
            return {"ok": True, "dims": dims, "model": candidate.model}
    path = _path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with FileLock(str(path) + ".lock", timeout=5):
        if load() != current:
            raise Conflict("配置已更新，请重新读取后再操作")
        saved = replace(candidate, revision=current.revision + 1)
        data = asdict(saved)
        key = data.pop("api_key")
        if key:
            cipher = credential_cipher(path.with_suffix(".key"), create=True)
            data["encrypted_api_key"] = cipher.encrypt(key.encode()).decode()
        store_snapshot(path, data)
    return saved.public()
