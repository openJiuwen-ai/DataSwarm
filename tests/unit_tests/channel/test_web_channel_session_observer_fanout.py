# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.
"""F-074 回归：会话事件除物理寻址的发起方外，须随路投递给观察者连接。

观察者 = 通过携带 session_id 的请求（session.get_metadata 等）完成 re-register
的连接（_clients_by_key 按 RoutingKey.session_id 入桶）。修复前 send() 的 V2
分支 delivery.ws_id 命中即只发发起方并 return，旁观运行中会话的客户端收不到
任何实时事件、会话结束也无补拉触发——视图永久停在打开时刻的快照。
"""

import asyncio
import json

from jiuwenswarm.common.schema.message import EventType, Message
from jiuwenswarm.gateway.channel_manager.base import RobotMessageRouter
from jiuwenswarm.gateway.channel_manager.web.web_connect import WebChannel, WebChannelConfig
from jiuwenswarm.gateway.routing.keys import RoutingKey, WebDeliveryTarget
from jiuwenswarm.gateway.routing.session_sharing import RoutingTarget


class _FakeClient:
    def __init__(self):
        self.frames = []
        self.closed = False
        self.remote_address = ("127.0.0.1", 12345)

    async def send(self, data):
        self.frames.append(json.loads(data))


def _chat_final_msg(session_id: str) -> Message:
    return Message(
        id="req-obs-1",
        type="event",
        channel_id="web",
        session_id=session_id,
        params={},
        timestamp=0.0,
        ok=True,
        payload={
            "content": "final answer",
            "session_id": session_id,
        },
        event_type=EventType.CHAT_FINAL,
    )


async def _flush_frames(*clients: _FakeClient, rounds: int = 40) -> None:
    """writer 协程异步送帧，轮询等待所有客户端至少收到内容或超限。"""
    for _ in range(rounds):
        if all(client.frames for client in clients):
            return
        await asyncio.sleep(0.005)


async def _make_channel_with_clients(session_id: str):
    channel = WebChannel(WebChannelConfig(enabled=True), RobotMessageRouter())
    driver = _FakeClient()
    observer = _FakeClient()
    outsider = _FakeClient()

    rk_driver = RoutingKey(
        channel_id="web", app_id="default", user_id="u1",
        session_id=session_id, agent_ref=None,
    )
    rk_observer = RoutingKey(
        channel_id="web", app_id="default", user_id="u1",
        session_id=session_id, agent_ref=None,
    )
    rk_outsider = RoutingKey(
        channel_id="web", app_id="default", user_id="u1",
        session_id="sess-other", agent_ref=None,
    )
    await channel.register_ws(driver, rk_driver)
    await channel.register_ws(observer, rk_observer)
    await channel.register_ws(outsider, rk_outsider)
    return channel, driver, observer, outsider


async def test_chat_event_delivered_to_session_observer_beside_driver():
    """delivery.ws_id 命中发起方时，同会话观察者也必须收到（F-074 主断言）。"""
    channel, driver, observer, outsider = await _make_channel_with_clients("sess-obs")
    try:
        routing_target = RoutingTarget(
            intent="godview",
            routing_keys=[RoutingKey(
                channel_id="web", app_id="default", user_id="u1",
                session_id="sess-obs", agent_ref=None,
            )],
            member_names=(),
            delivery=WebDeliveryTarget(channel_id="web", ws_id=driver._jiuwen_ws_id),
        )
        await channel.send(_chat_final_msg("sess-obs"), routing_target=routing_target)

        await _flush_frames(driver, observer)
        assert len(driver.frames) == 1, "发起方应恰好收到一帧（不因会话桶双收）"
        assert len(observer.frames) == 1, "同会话观察者应随路收到事件（F-074）"
        assert outsider.frames == [], "异会话连接不得收到"
        assert driver.frames[0]["event"] == "chat.final"
        assert observer.frames[0] == driver.frames[0], "观察者与发起方收到同一帧"
    finally:
        await channel.unregister_ws(driver)
        await channel.unregister_ws(observer)
        await channel.unregister_ws(outsider)


async def test_chat_event_reaches_observer_when_driver_ws_gone():
    """发起方连接已断（delivery 落空）时，观察者仍按会话键收到事件。"""
    channel, driver, observer, outsider = await _make_channel_with_clients("sess-obs")
    try:
        driver.closed = True
        routing_target = RoutingTarget(
            intent="godview",
            routing_keys=[],
            member_names=(),
            delivery=WebDeliveryTarget(channel_id="web", ws_id=driver._jiuwen_ws_id),
        )
        await channel.send(_chat_final_msg("sess-obs"), routing_target=routing_target)

        await _flush_frames(observer)
        assert len(observer.frames) == 1, "发起方断连后，观察者经会话键兜底收到事件"
        assert observer.frames[0]["event"] == "chat.final"
        assert outsider.frames == [], "异会话连接不得收到"
    finally:
        await channel.unregister_ws(driver)
        await channel.unregister_ws(observer)
        await channel.unregister_ws(outsider)
