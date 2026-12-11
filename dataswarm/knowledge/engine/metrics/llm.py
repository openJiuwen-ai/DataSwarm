# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""metrics/llm.py —— 引擎读模型配置的唯一入口，加单次 JSON 调用的同步入口。

- 模型配置：``load_llm_config`` 只读引擎自己的 ``<数据目录>/config/knowledge.yaml``，
  不引用基座代码。文档抽取、schema 派生、分析 worker 也从这里取配置。
- 调用：``call_llm_sync`` 和文档抽取走同一个客户端
  （``knowledge/extraction_llm.py`` 的 ``provider_from_config`` → ``ExtractionLLMProvider``），
  协议映射、超时、TLS、JSON 约束只有一份实现。

契约：**失败/超时/未配置返回空串，永不抛异常**——调用方（术语消歧、指标 SQL
生成、意图解析）判空降级为「无法回答 + 原因」，绝不编造数值。
"""
from __future__ import annotations

import importlib.util
import logging
from pathlib import Path

# 客户端依赖（openai SDK；Anthropic 网关另需 anthropic SDK）是否装了
LLM_AVAILABLE = importlib.util.find_spec("openai") is not None

logger = logging.getLogger(__name__)


def default_config_path() -> Path:
    """默认配置路径：引擎自己的配置文件（``<数据目录>/config/knowledge.yaml``）。

    数据目录跟随 ``JIUWENSWARM_DATA_DIR``，多实例或桌面形态注入数据目录后，
    各实例读各自的配置，不会串到别的实例。
    """
    from ..common import config as engine_config

    return engine_config.default_config_path()


def load_llm_config(config_path: str | None = None) -> dict:
    """多级 fallback 读取 LLM 配置（ai_analysis > react.model_client_config >
    models.defaults 的 is_default 条目/首位）。

    与对话侧 ``get_default_models`` 同源语义的两处对齐（2026-11-03）：
    - **``${VAR}`` 占位符解析**：发布模板的 models.defaults 是
      ``${MODEL_NAME}/${API_BASE}/${API_KEY}``，实际值在环境变量里；对话侧经
      ``resolve_env_vars`` 展开。裸读不展开会拿到字面量去请求网关——exe 首装
      形态下对话成功、本链路必失败（APIConnectionError）。
    - **取 is_default 条目**：对话主模型是 ``is_default=True`` 的条目，不一定是
      列表首位；取首位会在多模型配置下用错模型。

    Args:
        config_path: 显式配置文件路径；None 用引擎自己的配置文件（文件还不存在时，
            先从基座的配置文件导入一次模型配置）。

    Returns:
        ``{model_name, api_base, api_key, verify_ssl, client_provider}``；
        ``api_key`` 可能为空串——调用方须判空降级；``client_provider`` 指示
        网关协议（Anthropic /v1/messages 或 OpenAI /v1/chat/completions）。
    """
    from ..common import config as engine_config

    config: dict = {"model_name": "", "api_base": "", "api_key": "", "verify_ssl": True,
                    "client_provider": "OpenAI"}
    raw = engine_config.read_config(Path(config_path) if config_path else None)
    if not isinstance(raw, dict):
        return config
    candidate: dict | None = None
    if isinstance(raw.get("ai_analysis"), dict):
        cand = raw["ai_analysis"]
        candidate = {"model_name": cand.get("model_name"), "api_base": cand.get("api_base"),
                     "api_key": cand.get("api_key"), "client_provider": cand.get("client_provider"),
                     "max_tokens": cand.get("max_tokens"), "context_window": cand.get("context_window")}
    elif isinstance(raw.get("react"), dict) and isinstance(
            raw["react"].get("model_client_config"), dict):
        cand = raw["react"]["model_client_config"]
        candidate = {"model_name": raw["react"].get("model_name") or cand.get("model_name"),
                     "api_base": cand.get("api_base"), "api_key": cand.get("api_key"),
                     "client_provider": cand.get("client_provider"),
                     "max_tokens": (raw["react"].get("model_config_obj") or {}).get("max_tokens"),
                     "context_window": (raw["react"].get("model_config_obj") or {}).get("context_window")}
    else:
        defaults = raw.get("models")
        if isinstance(defaults, dict):
            defaults = defaults.get("defaults")
        if isinstance(defaults, list) and defaults:
            # 对话主模型 = is_default=True 的条目（不一定是首位）；无标记时沿用首位
            entry = next((item for item in defaults
                          if isinstance(item, dict) and item.get("is_default")), defaults[0])
            cand = entry.get("model_client_config") or {}
            candidate = {"model_name": cand.get("model_name"), "api_base": cand.get("api_base"),
                         "api_key": cand.get("api_key"), "verify_ssl": cand.get("verify_ssl"),
                         "client_provider": cand.get("client_provider"),
                         "max_tokens": (entry.get("model_config_obj") or {}).get("max_tokens"),
                         "context_window": (entry.get("model_config_obj") or {}).get("context_window")}
    if candidate:
        # 发布模板的值是 ${VAR} 占位符，真值在环境变量里——与对话侧同样展开
        candidate = engine_config.resolve_env_vars(candidate)
        for key in ("model_name", "api_base", "api_key", "verify_ssl", "client_provider", "max_tokens", "context_window"):
            if candidate.get(key) is not None:
                config[key] = candidate[key]
    return config


def call_llm_sync(system_prompt: str, user_prompt: str, *,
                  config_path: str | None = None,
                  temperature: float = 0.0,
                  timeout_s: int = 90) -> str:
    """调 LLM 要一个 JSON 对象，失败/超时/未配置返回空串（不抛异常）。

    Args:
        system_prompt: 系统提示词（应要求只输出 JSON）。
        user_prompt: 用户提示词。
        config_path: 显式配置文件路径；None 用引擎自己的配置文件。
        temperature: 意图解析用 0.0——要稳定不要创意。
        timeout_s: 单次请求超时。

    Returns:
        LLM 响应文本（未解析）；失败时空串，调用方判空降级。
    """
    try:
        from ..knowledge.extraction_llm import provider_from_config

        config = load_llm_config(config_path)
        if not all(config.get(key) for key in ("model_name", "api_base", "api_key")):
            raise RuntimeError(f"模型配置不全（{config_path or default_config_path()}）")
        # 单次调用、调用方不重试：SDK 层对连接中断/429/5xx 重试 1 次
        provider = provider_from_config(config, timeout_s=timeout_s, sdk_retries=1)
        return provider.complete(system_prompt, user_prompt, temperature=temperature)
    except Exception as exc:  # noqa: BLE001 —— 降级契约：永不抛
        logger.warning("[metrics.llm][warn] LLM 调用失败: %s: %s", type(exc).__name__, exc)
        return ""
