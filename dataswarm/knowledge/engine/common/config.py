# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""引擎的配置文件：``<数据目录>/config/knowledge.yaml``。

引擎不读写基座的 ``config.yaml``。它需要的配置只有模型相关的几项，放在自己的文件里，
节点名和原来从基座配置里读取的那几项一致：

    ``models.defaults``、``ai_analysis``、``react``   对话模型
    ``knowledge_extraction``                          知识抽取用的模型（页面上设置时写到这里）
    ``embed``                                         向量嵌入模型
    ``endpoint_profile_overrides``                    按网关地址选择推理参数的写法
    ``context_window_tokens``                         模型能接收的上下文长度

配置值可以写 ``${变量名}`` 或 ``${变量名:-默认值}``，读取时用进程的环境变量替换，
写法与 bash 一致。环境变量由启动脚本加载 ``.env`` 之后提供。

文件不存在时（第一次启动），从同一目录下基座的 ``config.yaml`` 复制一次上面这几项，
之后只认引擎自己的文件。要重新同步，删掉这个文件再重启引擎。
"""

from __future__ import annotations

import copy
import logging
import os
import re
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import yaml  # type: ignore[import-untyped]

from .paths import get_user_workspace_dir
from .redact import mask_sensitive

logger = logging.getLogger(__name__)

CONFIG_FILENAME = "knowledge.yaml"
BASE_CONFIG_FILENAME = "config.yaml"

_PLACEHOLDER = re.compile(r"\$\{([^:}]+)(?::-([^}]*))?\}")
_WRITE_LOCK = threading.Lock()
_FILE_HEADER = (
    "# 数据知识引擎的配置。模型配置在第一次启动时从基座的 config.yaml 复制过来，之后以本文件为准。\n"
    "# 值可以写成 ${变量名} 或 ${变量名:-默认值}，读取时用环境变量替换。\n"
)


def default_config_path() -> Path:
    """Return the engine configuration file: ``<data dir>/config/knowledge.yaml``."""
    return get_user_workspace_dir() / "config" / CONFIG_FILENAME


def resolve_env_vars(value: Any) -> Any:
    """Replace ``${NAME}`` and ``${NAME:-default}`` in configuration values with environment variables.

    The syntax follows bash: the default applies when the variable is unset or empty.
    Dictionaries and lists are resolved recursively; other values are returned unchanged.
    """
    if isinstance(value, str):

        def replace(match: re.Match[str]) -> str:
            current = os.environ.get(match.group(1))
            default = match.group(2)
            if default is not None:
                return current if current else default
            return current if current is not None else ""

        return _PLACEHOLDER.sub(replace, value)
    if isinstance(value, dict):
        return {key: resolve_env_vars(item) for key, item in value.items()}
    if isinstance(value, list):
        return [resolve_env_vars(item) for item in value]
    return value


def read_config(path: Path | None = None) -> dict:
    """Read the configuration as written, keeping ``${NAME}`` placeholders.

    An unreadable or malformed file yields an empty dictionary. When the engine's own file is
    missing, :func:`import_base_config` runs first so the first start copies the model settings.
    """
    target = Path(path) if path is not None else default_config_path()
    if path is None and not target.is_file():
        import_base_config()
    try:
        text = target.read_text(encoding="utf-8")
    except OSError as exc:
        logger.warning("[config] 配置文件读取失败，按空配置处理：%s", exc)
        return {}
    try:
        raw = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        logger.warning("[config] 配置文件无法解析，按空配置处理：%s", mask_sensitive(exc))
        return {}
    return raw if isinstance(raw, dict) else {}


def load_config(path: Path | None = None) -> dict:
    """Read the configuration with environment variables resolved in place of ``${NAME}``."""
    return resolve_env_vars(read_config(path))


def update_config(mutator: Callable[[dict], dict | None], *, path: Path | None = None) -> dict:
    """Read, modify and write back the configuration under a lock.

    Args:
        mutator: Receives a copy of the configuration (placeholders unresolved) and returns the
            new configuration, or ``None`` to leave the file untouched.
        path: The file to update; defaults to the engine's own configuration file.

    Returns:
        The configuration after the change, with placeholders unresolved.
    """
    target = Path(path) if path is not None else default_config_path()
    if path is None and not target.is_file():
        import_base_config()
    with _WRITE_LOCK:
        data = read_config(target)
        new_data = mutator(copy.deepcopy(data))
        if new_data is None:
            return data
        _write_config(target, new_data)
        return new_data


def imported_base_nodes(base: dict) -> dict:
    """Pick the model-related settings the engine needs out of the base platform's configuration."""
    imported: dict[str, Any] = {}
    models = base.get("models")
    defaults = models.get("defaults") if isinstance(models, dict) else None
    if isinstance(defaults, list) and defaults:
        imported["models"] = {"defaults": copy.deepcopy(defaults)}
    for key in ("ai_analysis", "knowledge_extraction", "endpoint_profile_overrides"):
        if isinstance(base.get(key), dict):
            imported[key] = copy.deepcopy(base[key])
    react = base.get("react")
    if isinstance(react, dict):
        if isinstance(react.get("model_client_config"), dict):
            imported["react"] = {
                key: copy.deepcopy(react[key])
                for key in ("model_name", "model_client_config", "model_config_obj")
                if key in react
            }
        context_engine = react.get("context_engine_config")
        if isinstance(context_engine, dict):
            for key in ("context_window_tokens", "model_context_window_tokens"):
                if key in context_engine:
                    imported[key] = copy.deepcopy(context_engine[key])
    embed = base.get("embed")
    if isinstance(embed, dict):
        node = {
            "api_key": embed.get("embed_api_key"),
            "base_url": embed.get("embed_base_url"),
            "model": embed.get("embed_model"),
        }
        imported["embed"] = {key: value for key, value in node.items() if value}
    return imported


def import_base_config() -> bool:
    """Copy the model settings from the base platform's ``config.yaml`` when the engine file is missing.

    This runs once, on the first start. The base file is only read, never modified. Values keep
    their ``${NAME}`` placeholders, so no secret is copied into a second file.

    Returns:
        Whether the engine configuration file was created.
    """
    target = default_config_path()
    if target.exists():
        return False
    source = target.with_name(BASE_CONFIG_FILENAME)
    try:
        raw = yaml.safe_load(source.read_text(encoding="utf-8")) if source.is_file() else None
    except (OSError, yaml.YAMLError) as exc:
        logger.warning("[config] 基座的配置文件读取失败，暂不导入：%s", mask_sensitive(exc))
        return False
    imported = imported_base_nodes(raw) if isinstance(raw, dict) else {}
    if not imported:
        return False
    _write_config(target, imported)
    logger.info("[config] 第一次启动：已从基座的配置文件复制模型配置，之后以 %s 为准", target)
    return True


def context_window_tokens(model_name: str, model_window: Any = None) -> int:
    """Return how many tokens of context the model accepts.

    Priority: ``context_window_tokens`` in the engine configuration, the model entry's
    ``context_window``, the core library's built-in value for the model name, then 200000.
    """
    configured = _positive_int(load_config().get("context_window_tokens"))
    if configured is not None:
        return configured
    from openjiuwen.core.context_engine.context.context_utils import ContextUtils  # type: ignore[import-untyped]

    return int(ContextUtils.resolve_context_max(model_name, _positive_int(model_window)))


def endpoint_profile_override(api_base: str | None) -> str | None:
    """Return the ``endpoint_profile`` configured for the gateway host, if any.

    Self-hosted gateways are identified by their host in ``endpoint_profile_overrides``;
    an explicit profile on the model entry always wins over this lookup.
    """
    host = (urlparse(str(api_base or "")).hostname or "").lower()
    if not host:
        return None
    overrides = load_config().get("endpoint_profile_overrides")
    profile = overrides.get(host) if isinstance(overrides, dict) else None
    return str(profile) if profile else None


def _positive_int(value: Any) -> int | None:
    if isinstance(value, bool) or value is None or value == "":
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed > 0 else None


def _write_config(target: Path, data: dict) -> None:
    """Write the configuration atomically: a temporary file in the same directory, then replace."""
    target.parent.mkdir(parents=True, exist_ok=True)
    text = _FILE_HEADER + yaml.safe_dump(data, allow_unicode=True, sort_keys=False, default_flow_style=False)
    temporary = target.with_name(f"{target.name}.{os.getpid()}.tmp")
    try:
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, target)
    except OSError:
        if temporary.exists():
            temporary.unlink()
        raise
