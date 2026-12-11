# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""引擎自己的日志初始化。

基座的日志初始化是给 ``jiuwenswarm`` 这个包配置的，管不到引擎的包 ``dataswarm.knowledge``。
引擎是一个单独的进程，日志写在自己的一份文件里，排查问题时容易找到。

日志同时输出到控制台和一个按大小轮转的文件；日志里隐去密钥和令牌。
引擎代码里照常使用 ``logging.getLogger(__name__)``，不需要修改。

环境变量：
    ``DATASWARM_ENGINE_LOG_LEVEL``   日志级别，默认 INFO，例如 DEBUG、WARNING
    ``DATASWARM_ENGINE_LOG_FILE``    日志文件的位置，默认 ``<数据目录>/logs/knowledge-engine.log``
"""

from __future__ import annotations

import logging
import os
import pathlib
import traceback
from logging.handlers import RotatingFileHandler

from ..engine.common.paths import get_user_workspace_dir
from ..engine.common.redact import mask_sensitive

LOGGER_NAME = "dataswarm.knowledge"
LOG_LEVEL_ENV = "DATASWARM_ENGINE_LOG_LEVEL"
LOG_FILE_ENV = "DATASWARM_ENGINE_LOG_FILE"
LOG_FORMAT = "%(asctime)s [%(levelname)s] %(name)s: %(message)s"
LOG_FILE_NAME = "knowledge-engine.log"
MAX_BYTES = 5_000_000
BACKUP_COUNT = 3


class RedactingFilter(logging.Filter):
    """Hide credentials in log messages and in tracebacks."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
            masked = mask_sensitive(message)
            if masked != message:
                record.msg = masked
                record.args = ()
        except Exception:  # noqa: BLE001 —— 脱敏失败不能让日志写不出来
            pass
        # 异常栈不经过 getMessage()，要单独处理：先把脱敏后的文本放进去，再移除原始的异常信息
        try:
            if record.exc_info and not record.exc_text:
                record.exc_text = mask_sensitive("".join(traceback.format_exception(record.exc_info[1])))
                record.exc_info = None
        except Exception:  # noqa: BLE001
            pass
        return True


def log_file_path() -> pathlib.Path:
    """Return the engine's log file."""
    configured = os.environ.get(LOG_FILE_ENV, "").strip()
    if configured:
        return pathlib.Path(configured).expanduser()
    return get_user_workspace_dir() / "logs" / LOG_FILE_NAME


def _level(name: str) -> int:
    return logging.getLevelName(name.strip().upper()) if name.strip() else logging.INFO


def setup_logging() -> logging.Logger:
    """Initialize logging for the engine. Calling it again does not add duplicate output.

    Returns:
        The engine's logger, named ``dataswarm.knowledge``. Loggers of the engine's modules
        (``dataswarm.knowledge.…``) propagate to it.
    """
    logger = logging.getLogger(LOGGER_NAME)
    if getattr(logger, "_engine_configured", False):
        return logger
    level = _level(os.environ.get(LOG_LEVEL_ENV, ""))
    logger.setLevel(level if isinstance(level, int) else logging.INFO)
    logger.propagate = False
    formatter = logging.Formatter(LOG_FORMAT)
    redactor = RedactingFilter()

    console = logging.StreamHandler()
    console.setFormatter(formatter)
    console.addFilter(redactor)
    logger.addHandler(console)

    log_file = log_file_path()
    try:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        file_handler: logging.Handler | None = RotatingFileHandler(
            log_file, maxBytes=MAX_BYTES, backupCount=BACKUP_COUNT, encoding="utf-8"
        )
    except OSError as exc:
        file_handler = None
        logger.warning("[logging] 日志文件不可用，只输出到控制台：%s", exc)
    if file_handler is not None:
        file_handler.setFormatter(formatter)
        file_handler.addFilter(redactor)
        logger.addHandler(file_handler)
    logger.info("[logging] 引擎的日志级别 %s，日志文件 %s", logging.getLevelName(logger.level), log_file)
    logger._engine_configured = True  # type: ignore[attr-defined]
    return logger
