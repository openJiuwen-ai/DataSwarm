# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""DataSwarm regressions extracted from base tests; unchanged base cases are excluded."""

from __future__ import annotations
from types import SimpleNamespace
import pytest
from jiuwenswarm.common.schema import Message
from jiuwenswarm.gateway.message_handler.message_handler import MessageHandler


class _FakeAgentClient:
    sent_requests: list[object] = []

    @staticmethod
    async def send_request(env: object) -> SimpleNamespace:
        _FakeAgentClient.sent_requests.append(env)
        return SimpleNamespace(
            request_id="interrupt-1",
            channel_id="tui",
            ok=True,
            payload={"event_type": "chat.interrupt_result", "success": True},
            metadata=None,
        )

    @staticmethod
    async def send_request_stream(env: object):
        if False:
            yield env


class _DuplicateRidAgentClient:
    @staticmethod
    async def send_request(env: object) -> SimpleNamespace:
        raise AssertionError("duplicate rid test should not call send_request")

    @staticmethod
    async def send_request_stream(env: object):
        if False:
            yield env
        raise RuntimeError(
            "WebSocketAgentServerClient: duplicate in-flight request_id='rid-dup'; refusing to register queue (would mis-route responses, e.g. stream chunks to unary waiters)."
        )


class _TestMessageHandler(MessageHandler):
    @classmethod
    def create(cls) -> "_TestMessageHandler":
        setattr(MessageHandler, "_instance", None)
        setattr(cls, "_instance", None)
        _FakeAgentClient.sent_requests = []
        return cls(_FakeAgentClient())

    @classmethod
    def create_with_client(cls, client: object) -> "_TestMessageHandler":
        setattr(MessageHandler, "_instance", None)
        setattr(cls, "_instance", None)
        return cls(client)

    async def cancel_stream_tasks_for_channel(self, msg: Message) -> int:
        return await getattr(self, "_cancel_stream_tasks_for_channel")(msg)

    async def cancel_agent_work_for_session(self, msg: Message, session_id: str) -> None:
        await getattr(self, "_cancel_agent_work_for_session")(msg, session_id)


async def _drain_robot_messages(handler: _TestMessageHandler) -> list[Message]:
    messages: list[Message] = []
    while True:
        msg = await handler.consume_robot_messages(timeout=0.01)
        if msg is None:
            return messages
        messages.append(msg)


@pytest.mark.asyncio
async def test_process_stream_publishes_error_on_duplicate_request_id() -> None:
    """同 request_id 并发请求被 E2A 防串线机制拒绝时必须发可见 chat.error。

    回归背景：曾静默 raise 成无人消费的 Task 异常，评测 ck-23/24 会话零响应、
    客户端等满 1200s 超时（run-20261020-2033 批次实锤）。
    """
    handler = _TestMessageHandler.create_with_client(_DuplicateRidAgentClient())
    env = SimpleNamespace(request_id="rid-dup", channel="web", params={"content": "hello"})
    await handler.process_stream(env, session_id="sess-dup", request_metadata={"source": "test"})
    outputs = await _drain_robot_messages(handler)
    payloads = [msg.payload for msg in outputs]
    assert any(
        (
            payload.get("event_type") == "chat.error"
            and payload.get("code") == "DUPLICATE_IN_FLIGHT_REQUEST_ID"
            and ("duplicate in-flight request_id" in payload.get("error", ""))
            for payload in payloads
            if isinstance(payload, dict)
        )
    )
    assert any(
        (
            payload.get("event_type") == "chat.processing_status" and payload.get("is_processing") is False
            for payload in payloads
            if isinstance(payload, dict)
        )
    )
