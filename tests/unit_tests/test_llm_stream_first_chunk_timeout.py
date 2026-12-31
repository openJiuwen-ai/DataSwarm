# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""LLM 流式首块超时强制验证（回归 2026-11-07 评测挂起）。

评测观测（file-smoke-promptfix 轮，fmt-* 三用例同时挂起）：LLM 调用挂起
10+ 分钟无重试无报错（llm.log 只有 llm_call_start，无 LLM_CALL_ERROR），
config ``stream_first_chunk_timeout: 300`` 疑似未生效，只能靠外层
run_case 的 300s WS 静默检测兜底。

用例：起一个「接受连接但永不回包」的假 HTTP 服务器（等价于网关黑洞/
模型端挂死），按服务端 build_model_from_entry 同款字段构造 openjiuwen
Model（Anthropic 线格式），断言 ``model.stream()`` 在
``stream_first_chunk_timeout`` 窗口内报流超时错误而不是无限挂起——
首块超时的强制执行点在 openjiuwen ``Model.stream``（对
``__anext__`` 做 ``asyncio.wait_for``），原始 model_client 无此机制。
"""
from __future__ import annotations

import asyncio
import time
from typing import AsyncIterator

import pytest

from openjiuwen.core.foundation.llm import Model
from openjiuwen.core.foundation.llm.schema.config import (
    ModelClientConfig,
    ModelRequestConfig,
)

FIRST_CHUNK_TIMEOUT = 2.0
# 兜底硬超时：若首块超时机制失效，用例以这一时限失败（而非挂死测试进程）
HARD_DEADLINE = 15.0


class _DeadServer:
    """接受 TCP 连接后既不读也不写的黑洞服务器（模拟网关/模型端挂死）。"""

    def __init__(self) -> None:
        self._server: asyncio.AbstractServer | None = None
        self._handlers: set[asyncio.Task] = set()

    async def start(self) -> str:
        self._server = await asyncio.start_server(self._hold, "127.0.0.1", 0)
        host, port = self._server.sockets[0].getsockname()[:2]
        return f"http://{host}:{int(port)}"

    async def _hold(self, reader: asyncio.StreamReader,
                    writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        if task is not None:
            self._handlers.add(task)
        try:
            await asyncio.sleep(3600)  # 永不回包
        except asyncio.CancelledError:
            pass
        finally:
            writer.close()
            if task is not None:
                self._handlers.discard(task)

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
        handlers = list(self._handlers)
        for task in handlers:
            task.cancel()
        if handlers:
            await asyncio.gather(*handlers, return_exceptions=True)
        if self._server is not None:
            await self._server.wait_closed()


def _build_model(api_base: str) -> Model:
    """与服务端 build_model_from_entry 同款字段（interface_deep.py:917 同构）。"""
    mcc = ModelClientConfig(
        api_base=api_base,
        api_key="test-key",
        model_name="dead-model",
        client_provider="Anthropic",
        timeout=1800.0,  # 与生产配置一致：传输层超时须远大于应用层流超时
        stream_first_chunk_timeout=FIRST_CHUNK_TIMEOUT,
        stream_idle_timeout=FIRST_CHUNK_TIMEOUT,
        verify_ssl=False,
        max_retries=0,
    )
    return Model(model_client_config=mcc, model_config=ModelRequestConfig(model="dead-model"))


async def _consume(model: Model) -> AsyncIterator:
    messages = [{"role": "user", "content": "hi"}]
    chunks: list = []
    async for chunk in model.stream(messages):
        chunks.append(chunk)
    return chunks


@pytest.fixture()
async def dead_server():
    server = _DeadServer()
    base = await server.start()
    yield base, server
    await server.stop()


async def test_first_chunk_timeout_raises_instead_of_hanging(dead_server):
    """首块永不到达 → stream_first_chunk_timeout 内必须报错（而非挂死）。

    修复判定：若本用例超 HARD_DEADLINE 仍未抛错，说明流超时未生效
    （2026-11-07 评测挂起的复现路径）。
    """
    base, _ = dead_server
    model = _build_model(base)

    started_at = time.monotonic()
    with pytest.raises(Exception) as excinfo:
        await asyncio.wait_for(_consume(model), timeout=HARD_DEADLINE)
    elapsed = time.monotonic() - started_at

    # 首块超时(2s)窗口内报错，而不是等传输层 1800s 或无限挂起
    assert elapsed < FIRST_CHUNK_TIMEOUT + 10, (
        f"流式首块超时未生效：{elapsed:.1f}s 才报错（阈值 {FIRST_CHUNK_TIMEOUT}s）"
    )
    # 错误必须携带流超时语义（上层 LLMRetryRail 才能识别为可重试流超时）
    assert "timeout" in str(excinfo.value).lower(), str(excinfo.value)


async def test_first_chunk_timeout_error_is_reported_not_swallowed(dead_server):
    """超时错误必须向外抛出（可被上层 LLMRetryRail 识别），不允许被吞掉
    后表现为「调用静默挂起」。"""
    base, _ = dead_server
    model = _build_model(base)

    with pytest.raises(Exception) as excinfo:
        await asyncio.wait_for(_consume(model), timeout=HARD_DEADLINE)
    message = str(excinfo.value)
    assert message, "超时被吞成了空异常（上层无法感知失败）"
