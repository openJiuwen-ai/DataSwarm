# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Contribute the analysis basis panel and its conversation entry card.

The panel page and this plugin belong to the jiuwenswarm presentation adaptation;
analysis state is read from the knowledge engine's public HTTP/SSE endpoints.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import urllib.parse
import urllib.request
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from openjiuwen.core.events import Event, EventHandlerOps, EventNext, HandlerLevel
from openjiuwen.core.extension import ExtensionRegistrar

from jiuwenswarm.extensions_v2.webui.call_context import WebUIConnectionContext, current_connection
from jiuwenswarm.extensions_v2.webui.constants import CODE_DELIVERY_FAILED, WebUIEvent
from jiuwenswarm.extensions_v2.webui.models import (
    RenderNode,
    RenderStatus,
    RenderTarget,
    UiActionInput,
    UiActionOutput,
    UiRenderInput,
)

logger = logging.getLogger(__name__)

PACKAGE_ID = "dataswarm.analysis.panel"
SLOT_PANEL = "conversation.panel.right"
SLOT_CARD = "conversation.session.content.after"
SLOT_SUMMARY = "conversation.header.actions"
SUMMARY_INSTANCE_KEY = "ds.analysis.summary"
PANEL_INSTANCE_KEY = "ds.analysis.panel"
CARD_ACTION_OPEN = "ds.analysis.panel.open"
DEFAULT_ENGINE_PORT = "30003"
DEFAULT_WORKSPACE = "default"
OPEN_WHEN = ("tool.call:analysis_task", "tool.done:analysis_task")
ASSETS_DIR = Path(__file__).parent / "assets"


def _engine_public_base() -> str:
    """Knowledge engine origin reachable by the browser."""
    base = (
        (
            os.getenv("DATASWARM_ENGINE_PUBLIC_URL")
            or os.getenv("DATASWARM_ENGINE_URL")
            or f"http://127.0.0.1:{os.getenv('DATASWARM_ENGINE_PORT') or DEFAULT_ENGINE_PORT}"
        )
        .strip()
        .rstrip("/")
    )
    if not base or any(ch.isspace() or ord(ch) < 32 or ch in "\\?#\x7f" for ch in base):
        raise ValueError("invalid DATASWARM_ENGINE_PUBLIC_URL")
    parsed = urllib.parse.urlsplit(base)
    if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username is not None:
        raise ValueError("invalid DATASWARM_ENGINE_PUBLIC_URL")
    return base


def _workspace_id(session_id: str) -> str:
    """Resolve the session's workspace from trusted metadata, falling back to default."""
    if not session_id:
        return DEFAULT_WORKSPACE
    try:
        from jiuwenswarm.server.runtime.session.session_metadata import get_session_metadata

        metadata = get_session_metadata(session_id) or {}
    except Exception:  # noqa: BLE001 - metadata lookup failure keeps the default workspace
        return DEFAULT_WORKSPACE
    value = metadata.get("workspace_id") if isinstance(metadata, dict) else ""
    return str(value or "").strip() or DEFAULT_WORKSPACE


def _registration_expired(item: dict[str, Any]) -> bool:
    """A registration alone is not evidence for a historical reply."""
    if item.get("status") != "running" or item.get("revision") != 0:
        return False
    if any(item.get(key) for key in ("intent", "context", "tasks", "report")):
        return False
    try:
        budget = float((item.get("limits") or {}).get("wall_seconds") or 0)
        created = datetime.fromisoformat(item["created_at"])
        return 0 < budget < (datetime.now(UTC) - created).total_seconds()
    except (KeyError, TypeError, ValueError):
        return False


def _fetch_latest(session_id: str, workspace_id: str) -> dict[str, Any] | None:
    """Read the newest analysis summary for one session from the engine's public endpoint."""
    query = urllib.parse.urlencode({"session_id": session_id})
    workspace = urllib.parse.quote(workspace_id, safe="")
    base = os.getenv("DATASWARM_ENGINE_URL") or _engine_public_base()
    url = f"{base.rstrip('/')}/v1/workspaces/{workspace}/analyses?{query}"
    request = urllib.request.Request(url, headers={"Accept": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=2.0) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except Exception:
        logger.debug("[dataswarm-analysis-panel] latest analysis unavailable", exc_info=True)
        return None
    data = payload.get("data") if isinstance(payload, dict) else None
    sessions = data.get("items") if isinstance(data, dict) else None
    if not isinstance(sessions, list):
        return None
    matches = [
        item
        for item in sessions
        if isinstance(item, dict) and item.get("session_id") == session_id and item.get("workspace_id") == workspace_id
    ]
    return next((item for item in matches if not _registration_expired(item)), matches[0] if matches else None)


def _short(value: Any, limit: int) -> str:
    text = " ".join(value.split()) if isinstance(value, str) else ""
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _status(trace: dict[str, Any]) -> str:
    if _registration_expired(trace):
        return "仅登记问题"
    return {
        "completed": "已完成",
        "partial": "部分完成",
        "failed": "未完成",
        "interrupted": "已中断",
        "cancelled": "已取消",
    }.get(str(trace.get("status")), str(trace.get("current_stage") or "分析中"))


def _text(value: str, **props: Any) -> RenderNode:
    return RenderNode("Text", {"value": value, "size": "small", **props})


def _row(*items: RenderNode) -> RenderNode:
    return RenderNode(
        "Box",
        {
            "direction": "row",
            "gap": "sm",
            "align": "center",
            "justify": "between",
            "wrap": True,
        },
        children=items,
    )


def _task_line(task: dict[str, Any]) -> RenderNode:
    status = (task.get("completion") or {}).get("status") or task.get("status")
    label = {
        "completed": "已完成",
        "succeeded": "已完成",
        "qualified": "已完成",
        "partial": "部分完成",
        "running": "执行中",
        "repairing": "修复中",
        "planned": "等待执行",
        "interrupted": "已中断",
        "failed": "未完成",
        "cancelled": "已取消",
    }.get(str(status), "待确认")
    purpose = _short((task.get("spec") or {}).get("purpose"), 68) or "分析子任务"
    return _row(
        RenderNode("Box", {"flex": 1, "style": {"minWidth": 100}}, children=(_text(purpose),)),
        _text(label, type="success" if label == "已完成" else "secondary"),
    )


def _reply_card(trace: dict[str, Any]) -> RenderNode:
    """Project only saved display fields. SQL and full task details stay in the panel."""
    intent = trace.get("intent") or {}
    report = trace.get("report") or {}
    tasks = list((trace.get("tasks") or {}).values())
    total = trace.get("task_count", len(tasks))
    done = trace.get("completed_tasks", 0)
    stage = _short(trace.get("current_stage"), 32)
    status = _status(trace)
    delivery = {"sent": "报告已发送", "rendered": "报告已生成"}.get(str(report.get("delivery_status")))
    if report.get("status") == "failed" and not delivery:
        delivery = "报告生成失败"
    title = RenderNode("Text", {"value": {"zh": "分析依据", "en": "Analysis Basis"}, "strong": True})
    items = [_row(title, _text(delivery or status, type="success" if delivery == "报告已发送" else "secondary"))]
    question = _short(intent.get("question_std") or trace.get("question"), 132)
    if question:
        items.append(RenderNode("Text", {"value": question}))
    concepts = dict.fromkeys(
        _short(mention.get("text"), 18) for mention in intent.get("mentions") or [] if isinstance(mention, dict)
    )
    kind = {
        "lookup": "直接取数",
        "analysis": "业务分析",
        "diagnosis": "原因诊断",
        "exploration": "探索分析",
        "computation": "数据计算",
        "report_only": "整理报告",
    }.get(str(intent.get("intent")))
    tags = [part for part in (kind, *concepts) if part][:6]
    if tags:
        items.append(_text(" · ".join(tags), type="secondary"))
    sql_count = sum(
        1
        for task in tasks
        for result in (task.get("results") or [task.get("result")])
        if result and (result.get("sql") or "").strip()
    )
    if total:
        items.append(
            _row(
                _text(f"{done}/{total} 个子任务已完成", strong=True),
                _text(f"{sql_count} 条 SQL", type="secondary"),
            )
        )
        # The host hides empty Flex nodes unless display is explicit.
        fill = RenderNode(
            "Box",
            {
                "style": {
                    "display": "block",
                    "height": 5,
                    "width": f"{max(0, min(100, round(100 * done / total)))}%",
                    "backgroundColor": "var(--color-chat-accent)",
                    "borderRadius": 4,
                }
            },
        )
        items.append(
            RenderNode(
                "Box",
                {
                    "style": {
                        "height": 5,
                        "backgroundColor": "var(--color-border-default)",
                        "borderRadius": 4,
                    }
                },
                children=(fill,),
            )
        )
        items.extend(_task_line(task) for task in tasks[:3])
        if len(tasks) > 3:
            items.append(_text(f"另有 {len(tasks) - 3} 个子任务，可在面板查看", type="secondary"))
    summary = _short(report.get("summary") or report.get("answer_summary"), 160)
    label = "报告摘要"
    if not summary:
        summary = _short((trace.get("current_answer") or {}).get("summary"), 120)
        label = "阶段判断"
    if summary and summary != question:
        if summary.endswith("…") and summary.rfind("。") >= 48:
            summary = summary[: summary.rfind("。") + 1]
        items.append(
            RenderNode(
                "Box",
                {
                    "direction": "column",
                    "gap": 4,
                    "style": {"backgroundColor": "var(--color-surface-page)", "padding": 10, "borderRadius": 8},
                },
                children=(_text(label, strong=True), _text(summary)),
            )
        )
    button = RenderNode(
        "Button",
        {
            "value": {"zh": "查看分析依据", "en": "Open analysis basis"},
            "type": "link",
            "openPanel": PANEL_INSTANCE_KEY,
        },
        events={"ui.click": {"id": CARD_ACTION_OPEN}},
    )
    items.append(_row(_text(stage if stage and stage != status else "问题、知识与查询明细", type="secondary"), button))
    return RenderNode(
        "Box",
        {
            "direction": "column",
            "gap": "sm",
            "align": "stretch",
            "style": {
                "padding": 16,
                "borderRadius": 12,
                "maxWidth": 560,
                "overflowWrap": "anywhere",
                "border": "1px solid var(--color-border-default)",
                "backgroundColor": "var(--color-surface-card)",
            },
        },
        children=tuple(items),
    )


class AnalysisPanel:
    """Render the right-side analysis panel and the reply entry card."""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._pages: dict[str, tuple[WebUIConnectionContext, str, str]] = {}

    async def _page_url(self, ops: EventHandlerOps, *, session_id: str, workspace_id: str) -> str:
        connection = current_connection()
        if connection is None or connection.closed:
            raise ValueError("no active WebUI connection")
        engine_base = _engine_public_base()
        async with self._lock:
            self._pages = {key: page for key, page in self._pages.items() if not page[0].closed}
            previous = self._pages.get(connection.connection_id)
            if previous and previous[1] == engine_base:
                href = await ops.ui.asset_url("index.html", resource_id=previous[2])
            else:
                if not (ASSETS_DIR / "index.html").is_file():
                    raise OSError("analysis panel page assets are not built")
                directory = await ops.ui.create_resource_dir()
                try:
                    async with directory:
                        for source in sorted(ASSETS_DIR.rglob("*")):
                            if not source.is_file():
                                continue
                            target = directory.path / source.relative_to(ASSETS_DIR)
                            target.parent.mkdir(parents=True, exist_ok=True)
                            target.write_bytes(source.read_bytes())
                    href = await ops.ui.asset_url("index.html", resource_id=directory.resource_id)
                except (OSError, ValueError, asyncio.CancelledError):
                    await ops.ui.release_resources(directory.resource_id)
                    raise
                self._pages[connection.connection_id] = (connection, engine_base, directory.resource_id)
                if previous:
                    await ops.ui.release_resources(previous[2])
        query = urllib.parse.urlencode(
            {
                "session_id": session_id,
                "workspace_id": workspace_id,
                "engine": engine_base,
            }
        )
        return f"{href}?{query}"

    async def _render(self, ops: EventHandlerOps, target: RenderTarget, root: RenderNode, **kwargs: Any) -> bool:
        try:
            output = await ops.ui.render(UiRenderInput(target=target, root=root, **kwargs))
        except Exception:
            logger.warning("[dataswarm-analysis-panel] ui.render failed", exc_info=True)
            return False
        return output is not None and output.status is RenderStatus.DELIVERED

    def register(self, registrar: ExtensionRegistrar) -> None:
        registrar.register_event_handler(
            WebUIEvent.READY.value,
            self._make_ready(SLOT_PANEL),
            {"target.slot_id": SLOT_PANEL},
            HandlerLevel.USER,
        )
        for slot in (SLOT_CARD, SLOT_SUMMARY):
            registrar.register_event_handler(
                WebUIEvent.READY.value,
                self._make_ready(slot),
                {"target.slot_id": slot},
                HandlerLevel.USER,
            )
            registrar.register_event_handler(
                WebUIEvent.CLICK.value,
                self.on_open,
                {"target.slot_id": slot, "payload.action_id": CARD_ACTION_OPEN},
                HandlerLevel.USER,
            )

    def _make_ready(self, slot_id: str):
        async def on_ready(event: Event, ops: EventHandlerOps | None, next_handler: EventNext) -> UiActionOutput:
            request = event.event_input
            if not isinstance(request, UiActionInput):
                raise TypeError("ui.ready requires UiActionInput")
            receipt = await next_handler(event)
            if not isinstance(receipt, UiActionOutput):
                raise TypeError("ui.ready must return UiActionOutput")
            if not receipt.accepted:
                return receipt
            if ops is None or ops.package_metadata is None:
                return UiActionOutput(accepted=False, status="context_unavailable")
            package_id = ops.package_metadata.package_id
            if request.target.package_id not in ("", package_id):
                return receipt
            session_id = request.target.session_id or (
                ops.session_context.session_id if ops.session_context is not None else ""
            )
            if not session_id:
                return UiActionOutput(accepted=False, status="session_required")
            workspace_id = _workspace_id(session_id)

            if slot_id == SLOT_PANEL:
                target = RenderTarget(
                    session_id=session_id,
                    slot_id=SLOT_PANEL,
                    package_id=package_id,
                    instance_key=PANEL_INSTANCE_KEY,
                )
                try:
                    src = await self._page_url(ops, session_id=session_id, workspace_id=workspace_id)
                except (OSError, ValueError):
                    root = RenderNode(
                        "Text",
                        {
                            "value": "分析依据页面资源不可用，请检查插件安装和知识引擎地址。",
                            "type": "danger",
                        },
                    )
                    delivered = await self._render(ops, target, root)
                else:
                    root = RenderNode(
                        "Iframe",
                        {
                            "src": src,
                            "title": {"zh": "分析依据", "en": "Analysis Basis"},
                            "minWidth": 320,
                        },
                    )
                    delivered = await self._render(ops, target, root, open_when=OPEN_WHEN)
                if not delivered:
                    return UiActionOutput(accepted=False, status="render_failed", code=CODE_DELIVERY_FAILED)
                return receipt

            instance_key = request.target.instance_key
            if slot_id == SLOT_CARD and not instance_key:
                return receipt
            latest = await asyncio.to_thread(_fetch_latest, session_id, workspace_id)
            if latest is None:
                return receipt
            total = int(latest.get("task_count") or 0)
            done = int(latest.get("completed_tasks") or 0)
            status = _status(latest)
            detail = f"{status} · {done}/{total}" if total else status
            summary_target = RenderTarget(
                session_id=session_id,
                slot_id=SLOT_SUMMARY,
                package_id=package_id,
                instance_key=SUMMARY_INSTANCE_KEY,
            )
            summary_button = RenderNode(
                "Button",
                {"value": f"分析依据 · {detail}", "type": "link", "openPanel": PANEL_INSTANCE_KEY},
                events={"ui.click": {"id": CARD_ACTION_OPEN}},
            )
            if slot_id == SLOT_SUMMARY:
                if not await self._render(ops, summary_target, summary_button):
                    return UiActionOutput(accepted=False, status="render_failed", code=CODE_DELIVERY_FAILED)
                return receipt
            target = RenderTarget(
                session_id=session_id,
                slot_id=SLOT_CARD,
                package_id=package_id,
                instance_key=instance_key,
            )
            if not await self._render(ops, target, _reply_card(latest)):
                return UiActionOutput(accepted=False, status="render_failed", code=CODE_DELIVERY_FAILED)
            # Refresh the header when the reply completes, even if the session started without a trace.
            await self._render(ops, summary_target, summary_button)
            return receipt

        return on_ready

    async def on_open(self, event: Event, ops: EventHandlerOps | None, next_handler: EventNext) -> UiActionOutput:
        request = event.event_input
        if not isinstance(request, UiActionInput):
            raise TypeError("ui.click requires UiActionInput")
        receipt = await next_handler(event)
        if not isinstance(receipt, UiActionOutput):
            raise TypeError("ui.click must return UiActionOutput")
        return receipt


def create_extension() -> AnalysisPanel:
    """Create the backend extension loaded by the package registry."""
    return AnalysisPanel()
