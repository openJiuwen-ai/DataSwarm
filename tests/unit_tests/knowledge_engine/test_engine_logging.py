# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""引擎自己的日志初始化（第 3 步）。

引擎单独成进程之后，它的日志要由引擎自己配置：输出到控制台和一个文件，并且隐去密钥。
"""

from __future__ import annotations

import logging
import pathlib

import pytest

from dataswarm.knowledge.service import logging_setup
from dataswarm.knowledge.service.logging_setup import setup_logging


@pytest.fixture
def engine_log(monkeypatch, tmp_path) -> tuple[logging.Logger, pathlib.Path]:
    """把引擎的日志记录器恢复到没有配置过的状态，日志文件指向临时目录。"""
    log_file = tmp_path / "engine.log"
    monkeypatch.setenv("DATASWARM_ENGINE_LOG_FILE", str(log_file))
    monkeypatch.delenv("DATASWARM_ENGINE_LOG_LEVEL", raising=False)
    logger = logging.getLogger(logging_setup.LOGGER_NAME)
    saved = (logger.handlers[:], logger.level, logger.propagate, getattr(logger, "_engine_configured", None))
    logger.handlers.clear()
    yield logger, log_file
    for handler in logger.handlers:
        handler.close()
    logger.handlers[:] = saved[0]
    logger.setLevel(saved[1])
    logger.propagate = saved[2]
    if saved[3] is None:
        if hasattr(logger, "_engine_configured"):
            delattr(logger, "_engine_configured")
    else:
        logger._engine_configured = saved[3]  # type: ignore[attr-defined]


def test_engine_modules_write_to_the_engine_log_file(engine_log):
    logger, log_file = engine_log
    setup_logging()
    logging.getLogger("dataswarm.knowledge.engine.demo").warning("hello from the engine")
    text = log_file.read_text(encoding="utf-8")
    assert "hello from the engine" in text
    assert "WARNING" in text and "dataswarm.knowledge.engine.demo" in text
    assert logger.handlers


def test_credentials_are_masked_in_messages_and_tracebacks(engine_log):
    _, log_file = engine_log
    setup_logging()
    module_logger = logging.getLogger("dataswarm.knowledge.engine.demo")
    module_logger.warning("connect to mysql://app:secret@10.0.0.1/db failed")
    try:
        raise RuntimeError("api_key=sk-abcdef123456 rejected")
    except RuntimeError:
        module_logger.exception("request failed")
    text = log_file.read_text(encoding="utf-8")
    assert "mysql://***@10.0.0.1/db" in text
    assert "secret" not in text
    # 值被隐去。测试进程里可能还装有基座的全局脱敏（隐去的写法不同），所以只核对密钥没有出现
    assert "sk-abcdef123456" not in text
    assert "api_key=" in text
    # 异常栈仍然保留，只是里面的凭据被隐去
    assert "Traceback" in text and "RuntimeError" in text


def test_setup_logging_does_not_add_output_twice(engine_log):
    logger, _ = engine_log
    setup_logging()
    setup_logging()
    assert len(logger.handlers) == 2  # 控制台和文件各一个


def test_log_level_comes_from_the_environment(engine_log, monkeypatch):
    logger, _ = engine_log
    monkeypatch.setenv("DATASWARM_ENGINE_LOG_LEVEL", "debug")
    setup_logging()
    assert logger.level == logging.DEBUG


def test_default_log_level_is_info(engine_log):
    logger, _ = engine_log
    setup_logging()
    assert logger.level == logging.INFO


def test_engine_logs_do_not_also_reach_the_root_logger(engine_log):
    logger, _ = engine_log
    setup_logging()
    assert logger.propagate is False


def test_unusable_log_file_falls_back_to_the_console(engine_log, monkeypatch, tmp_path, capsys):
    """日志文件打不开时，日志仍然输出到控制台，初始化不报错。"""
    logger, _ = engine_log
    # 让日志文件的位置指向一个无法写入的地方：它的上级是一个普通文件
    blocker = tmp_path / "blocker"
    blocker.write_text("not a directory", encoding="utf-8")
    monkeypatch.setenv("DATASWARM_ENGINE_LOG_FILE", str(blocker / "engine.log"))
    setup_logging()
    assert len(logger.handlers) == 1
    logging.getLogger("dataswarm.knowledge.engine.demo").warning("still logged")
    assert "still logged" in capsys.readouterr().err


def test_redacting_filter_keeps_the_log_record():
    record = logging.LogRecord("x", logging.ERROR, __file__, 1, "token=%s abc", ("secret-value",), None)
    assert logging_setup.RedactingFilter().filter(record) is True
    assert record.getMessage() == "token=*** abc"


def test_redacting_filter_masks_tracebacks():
    try:
        raise RuntimeError("api_key=sk-abcdef123456 rejected")
    except RuntimeError as exc:
        record = logging.LogRecord(
            "x", logging.ERROR, __file__, 1, "request failed", None, (type(exc), exc, exc.__traceback__)
        )
    assert logging_setup.RedactingFilter().filter(record) is True
    assert record.exc_info is None
    assert "api_key=*** rejected" in (record.exc_text or "")
    assert "sk-abcdef123456" not in (record.exc_text or "")
