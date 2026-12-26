# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Knowledge-extraction model settings, contributed into the native Models settings module.

The item renders the current channel (or the primary-chat fallback) and opens Modal + Form
dialogs to edit and clear it. Backend actions call the knowledge engine's
``/v1/settings/knowledge-extraction`` API over loopback HTTP.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Any

from openjiuwen.core.events import HandlerLevel

from jiuwenswarm.extensions_v2.webui.constants import WebUIEvent
from jiuwenswarm.extensions_v2.webui.models import (
    RenderNode,
    UiActionInput,
    UiActionOutput,
    UiRenderInput,
)

logger = logging.getLogger(__name__)

PACKAGE = "dataswarm.knowledge-extraction.settings"
SLOT = "application.settings"
INSTANCE = "config"
API_PATH = "/v1/settings/knowledge-extraction"

OPEN_EDIT = "ds.extraction.edit"
SUBMIT_EDIT = "ds.extraction.submit"
CANCEL_EDIT = "ds.extraction.cancel"
OPEN_CLEAR = "ds.extraction.clear.open"
CONFIRM_CLEAR = "ds.extraction.clear.confirm"
CANCEL_CLEAR = "ds.extraction.clear.cancel"
TEST = "ds.extraction.test"
RELOAD = "ds.extraction.reload"

_ACTIONS = (
    ("ui.click", OPEN_EDIT), ("ui.click", SUBMIT_EDIT), ("ui.click", CANCEL_EDIT),
    ("ui.click", OPEN_CLEAR), ("ui.click", CONFIRM_CLEAR), ("ui.click", CANCEL_CLEAR),
    ("ui.click", TEST), ("ui.click", RELOAD),
    ("ui.cancel", CANCEL_EDIT), ("ui.cancel", CANCEL_CLEAR),
)

Text = dict[str, str]


def _text(zh: str, en: str) -> Text:
    return {"zh": zh, "en": en}


def _event(action: str, **args: Any) -> dict[str, Any]:
    return {"id": action, "args": args}


def _engine_base() -> str:
    """Knowledge engine origin for backend calls; defaults to the local engine port."""
    base = (
        os.getenv("DATASWARM_ENGINE_URL")
        or os.getenv("DATASWARM_ENGINE_PUBLIC_URL")
        or "http://127.0.0.1:" + (os.getenv("DATASWARM_ENGINE_PORT") or "30003")
    ).strip()
    if any(ch.isspace() or ord(ch) < 32 or ch in "\\?#\x7f" for ch in base):
        raise ValueError("invalid knowledge service URL")
    parsed = urllib.parse.urlsplit(base)
    local = parsed.hostname in {"127.0.0.1", "localhost", "::1"}
    if (
        not parsed.hostname
        or parsed.username is not None
        or parsed.port == 0
        or parsed.netloc.endswith(":")
        or (parsed.scheme != "https" and not (local and parsed.scheme == "http"))
    ):
        raise ValueError("invalid knowledge service URL")
    return base.rstrip("/")


class SettingsApiError(RuntimeError):
    """A failed engine settings call with the message safe to show to the user."""


def _request(method: str, suffix: str = "", body: dict[str, Any] | None = None) -> dict[str, Any]:
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    headers = {"Accept": "application/json"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(_engine_base() + API_PATH + suffix, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        message = raw[:300]
        try:
            envelope = json.loads(raw)
            error = envelope.get("error") if isinstance(envelope, dict) else None
            if isinstance(error, dict) and error.get("message"):
                message = str(error["message"])
        except ValueError:
            pass
        raise SettingsApiError(message) from exc
    except (OSError, ValueError) as exc:
        raise SettingsApiError(str(exc)) from exc
    value = payload.get("data") if isinstance(payload, dict) else None
    return value if isinstance(value, dict) else {}


@dataclass
class SettingsState:
    loaded: bool = False
    configured: bool = False
    env_override: bool = False
    config: dict[str, Any] = field(default_factory=dict)
    load_error: str = ""
    dialog: str = ""
    save_error: str = ""
    clear_error: str = ""
    test_result: tuple[bool, str] | None = None

    def apply(self, payload: dict[str, Any]) -> None:
        self.loaded = True
        self.load_error = ""
        self.configured = bool(payload.get("configured"))
        self.env_override = bool(payload.get("env_override"))
        config = payload.get("config")
        self.config = dict(config) if isinstance(config, dict) else {}

    def draft(self) -> dict[str, Any]:
        config = self.config
        return {
            "protocol": "anthropic" if str(config.get("client_provider") or "").lower() == "anthropic" else "openai",
            "api_base": str(config.get("api_base") or ""),
            "api_key": str(config.get("api_key") or ""),
            "model_name": str(config.get("model_name") or ""),
            "enable_thinking": bool(config.get("enable_thinking", False)),
        }


def _load(state: SettingsState) -> None:
    state.apply(_request("GET"))


def _save(state: SettingsState, body: dict[str, Any]) -> None:
    state.apply(_request("PUT", body=body))
    state.dialog = ""
    state.save_error = ""
    state.test_result = None


def _clear(state: SettingsState) -> None:
    state.apply(_request("DELETE"))
    state.dialog = ""
    state.clear_error = ""
    state.test_result = None


def _test(state: SettingsState) -> None:
    body = {
        "model_name": str(state.config.get("model_name") or ""),
        "api_key": str(state.config.get("api_key") or ""),
        "api_base": str(state.config.get("api_base") or ""),
        "client_provider": str(state.config.get("client_provider") or "OpenAI"),
        "enable_thinking": bool(state.config.get("enable_thinking", False)),
    }
    _request("POST", ":test", body)
    state.test_result = (True, "ok")


def _required_rule(zh: str, en: str) -> list[dict[str, Any]]:
    return [{"required": True, "whitespace": True, "message": _text(zh, en)}]


def _edit_dialog(state: SettingsState) -> RenderNode:
    draft = state.draft()
    fields = RenderNode("Form", {
        "id": "extraction",
        "layout": "vertical",
        "initialValues": draft,
    }, children=(
        RenderNode("Form.Item", {"name": "protocol", "label": _text("接入协议", "API protocol")}, children=(
            RenderNode("Select", {"options": [
                {"value": "openai", "label": "OpenAI"},
                {"value": "anthropic", "label": "Anthropic"},
            ]}),
        )),
        RenderNode("Form.Item", {
            "name": "api_base", "label": _text("API 地址", "API URL"),
            "rules": _required_rule("请填写 API 地址", "Enter the API URL."),
        }, children=(RenderNode("Input", {"maxLength": 2048}),)),
        RenderNode("Form.Item", {
            "name": "api_key", "label": _text("API 密钥", "API key"),
            "rules": _required_rule("请填写 API 密钥", "Enter an API key."),
        }, children=(RenderNode("Input.Password", {"maxLength": 4096}),)),
        RenderNode("Form.Item", {
            "name": "model_name", "label": _text("模型", "Model"),
            "rules": _required_rule("请填写模型名称", "Enter a model name."),
        }, children=(RenderNode("Input", {"maxLength": 256}),)),
        RenderNode("Form.Item", {
            "name": "enable_thinking", "label": _text("开启思考模式", "Enable thinking mode"),
            "extra": _text("开启后模型会先深度思考再提取，结果可能更准，但耗时明显增加；默认关闭。",
                           "The model thinks more deeply before extracting, which may improve accuracy "
                           "but noticeably increases latency; off by default."),
        }, children=(RenderNode("Switch", {}),)),
    ))
    body: list[RenderNode] = [fields]
    if state.save_error:
        body.append(RenderNode("Text", {"value": state.save_error, "type": "danger"}))
    footer = [
        RenderNode("Button", {"value": _text("取消", "Cancel")}, events={"ui.click": _event(CANCEL_EDIT)}),
        RenderNode("Button", {
            "type": "primary",
            "value": _text("保存", "Save"),
            "form": "extraction",
            "htmlType": "submit",
        }, events={"ui.click": _event(SUBMIT_EDIT)}),
    ]
    return RenderNode("Modal", {
        "open": True,
        "title": _text("配置知识提取模型", "Configure knowledge extraction model"),
        "centered": True,
        "width": 520,
        "footer": footer,
    }, children=(RenderNode("Box", {"direction": "column", "gap": "md"}, children=tuple(body)),),
        events={"ui.cancel": _event(CANCEL_EDIT)})


def _clear_dialog(state: SettingsState) -> RenderNode:
    body: list[RenderNode] = [RenderNode("Text", {"value": _text(
        "清除后将改用对话主模型进行知识提取，确定清除吗？",
        "Knowledge extraction will switch to the primary chat model after clearing. Clear anyway?",
    )})]
    if state.clear_error:
        body.append(RenderNode("Text", {"value": state.clear_error, "type": "danger"}))
    footer = [
        RenderNode("Button", {"value": _text("取消", "Cancel")}, events={"ui.click": _event(CANCEL_CLEAR)}),
        RenderNode("Button", {
            "type": "primary",
            "danger": True,
            "value": _text("删除", "Delete"),
        }, events={"ui.click": _event(CONFIRM_CLEAR)}),
    ]
    return RenderNode("Modal", {
        "open": True,
        "title": _text("清除知识提取模型", "Clear knowledge extraction model"),
        "centered": True,
        "width": 440,
        "footer": footer,
    }, children=(RenderNode("Box", {"direction": "column", "gap": "md"}, children=tuple(body)),),
        events={"ui.cancel": _event(CANCEL_CLEAR)})


def _root(state: SettingsState) -> RenderNode:
    children: list[RenderNode] = []
    if state.load_error:
        children.append(RenderNode("Box", {"direction": "row", "gap": "sm", "align": "center"}, children=(
            RenderNode("Text", {"value": state.load_error, "type": "danger"}),
            RenderNode("Button", {"value": _text("重试", "Retry")}, events={"ui.click": _event(RELOAD)}),
        )))
    if state.env_override:
        children.append(RenderNode("Text", {"value": _text(
            "检测到环境变量 KNOWLEDGE_EXTRACT_* 已配置，优先于本界面配置，界面修改不会生效",
            "Environment variables KNOWLEDGE_EXTRACT_* are configured and take precedence over this panel; "
            "changes here will not take effect",
        ), "type": "warning"}))

    if state.configured:
        model = str(state.config.get("model_name") or "")
        display_name = _text(model, model)
        thinking = _text("思考模式已开启", "Thinking mode on") if state.config.get("enable_thinking") \
            else _text("思考模式已关闭", "Thinking mode off")
        api_base = str(state.config.get("api_base") or "")
        metadata = _text(f"{api_base} · {thinking['zh']}", f"{api_base} · {thinking['en']}")
    else:
        display_name = _text("对话主模型", "Primary chat model")
        metadata = _text("未配置，默认使用对话主模型", "Not configured; defaults to the primary chat model")

    buttons = [
        RenderNode("Button", {
            "type": "primary",
            "value": _text("修改", "Modify") if state.configured else _text("配置", "Configure"),
        }, events={"ui.click": _event(OPEN_EDIT)}),
    ]
    if state.configured:
        buttons.extend([
            RenderNode("Button", {"value": _text("测试连接", "Test connection")},
                       events={"ui.click": _event(TEST)}),
            RenderNode("Button", {"danger": True, "value": _text("删除", "Delete")},
                       events={"ui.click": _event(OPEN_CLEAR)}),
        ])
    info = RenderNode("Box", {"direction": "column", "gap": "none", "flex": 1}, children=(
        RenderNode("Text", {"value": display_name, "strong": True}),
        RenderNode("Text", {"value": metadata, "type": "secondary", "size": "small"}),
    ))
    children.append(RenderNode("Box", {"direction": "row", "gap": "sm", "align": "center"}, children=(
        info,
        RenderNode("Box", {"direction": "row", "gap": "sm", "align": "center"}, children=tuple(buttons)),
    )))

    if state.test_result is not None:
        ok, detail = state.test_result
        message = _text("连接测试成功", "Connection test succeeded") if ok else _text(
            f"连接测试失败：{detail}", f"Connection test failed: {detail}")
        children.append(RenderNode("Text", {"value": message, "type": "success" if ok else "danger"}))

    if state.dialog == "edit":
        children.append(_edit_dialog(state))
    elif state.dialog == "clear":
        children.append(_clear_dialog(state))
    return RenderNode("Box", {"direction": "column", "gap": "sm"}, children=tuple(children))


class KnowledgeExtractionSettings:
    """Per-connection settings item handler."""

    def __init__(self) -> None:
        self._states: dict[str, SettingsState] = {}

    def _state(self, connection_id: str) -> SettingsState:
        return self._states.setdefault(connection_id or "default", SettingsState())

    def register(self, registrar: Any) -> None:
        registrar.register_event_handler(
            WebUIEvent.READY.value,
            self.on_ready,
            {"target.slot_id": SLOT, "target.package_id": PACKAGE, "target.instance_key": INSTANCE},
            HandlerLevel.USER,
        )
        for event_type, action in _ACTIONS:
            registrar.register_event_handler(
                event_type,
                self.on_action,
                {"target.slot_id": SLOT, "target.package_id": PACKAGE, "payload.action_id": action},
                HandlerLevel.USER,
            )

    @staticmethod
    async def _render(ops: Any, target: Any, state: SettingsState) -> None:
        await ops.ui.render(UiRenderInput(target=target, root=_root(state)))

    async def on_ready(self, event: Any, ops: Any, next_handler: Any) -> UiActionOutput:
        receipt = await next_handler(event)
        if not receipt.accepted:
            return receipt
        if ops is None:
            return UiActionOutput(accepted=False, status="context_unavailable")
        request = event.event_input
        state = self._state(request.target.connection_id)
        try:
            await asyncio.to_thread(_load, state)
        except Exception as exc:  # noqa: BLE001 - an unreachable engine only shows the item error
            state.load_error = str(exc).strip() or "load failed"
        await self._render(ops, request.target, state)
        return receipt

    async def on_action(self, event: Any, ops: Any, next_handler: Any) -> UiActionOutput:
        request = event.event_input
        if not isinstance(request, UiActionInput):
            raise TypeError("settings actions require UiActionInput")
        receipt = await next_handler(event)
        if not receipt.accepted:
            return receipt
        if ops is None:
            return UiActionOutput(accepted=False, status="context_unavailable")
        state = self._state(request.target.connection_id)
        action = str(request.payload.get("action_id") or "")
        data = request.payload.get("data") if isinstance(request.payload.get("data"), dict) else {}

        if action == RELOAD:
            try:
                await asyncio.to_thread(_load, state)
            except Exception as exc:  # noqa: BLE001
                state.load_error = str(exc).strip() or "load failed"
        elif action == OPEN_EDIT:
            state.dialog, state.save_error, state.test_result = "edit", "", None
        elif action == CANCEL_EDIT:
            state.dialog, state.save_error = "", ""
        elif action == OPEN_CLEAR:
            state.dialog, state.clear_error, state.test_result = "clear", "", None
        elif action == CANCEL_CLEAR:
            state.dialog, state.clear_error = "", ""
        elif action == SUBMIT_EDIT:
            body = {
                "client_provider": "Anthropic" if data.get("protocol") == "anthropic" else "OpenAI",
                "api_base": str(data.get("api_base") or "").strip(),
                "api_key": str(data.get("api_key") or "").strip(),
                "model_name": str(data.get("model_name") or "").strip(),
                "enable_thinking": bool(data.get("enable_thinking", False)),
            }
            missing = [key for key in ("model_name", "api_key", "api_base") if not body[key]]
            if missing:
                state.save_error = "请填写模型名称、API 密钥和 API 地址"
            else:
                try:
                    await asyncio.to_thread(_save, state, body)
                except Exception as exc:  # noqa: BLE001
                    state.save_error = str(exc).strip() or "save failed"
        elif action == CONFIRM_CLEAR:
            try:
                await asyncio.to_thread(_clear, state)
            except Exception as exc:  # noqa: BLE001
                state.clear_error = str(exc).strip() or "clear failed"
        elif action == TEST:
            state.test_result = None
            try:
                await asyncio.to_thread(_test, state)
                state.test_result = (True, "ok")
            except Exception as exc:  # noqa: BLE001
                state.test_result = (False, str(exc).strip() or "failed")

        await self._render(ops, request.target, state)
        return receipt


def create_extension() -> KnowledgeExtractionSettings:
    return KnowledgeExtractionSettings()


__all__ = ["PACKAGE", "KnowledgeExtractionSettings", "create_extension"]
