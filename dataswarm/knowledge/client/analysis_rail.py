# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Chat SDK adapter with optional Extensions V2 delegation and service-owned accounting."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import hashlib
import json
import logging
import uuid
from pathlib import Path
from typing import Any, Callable

from openjiuwen.core.foundation.tool import ToolCard, ToolExposure
from openjiuwen.harness.rails.base import DeepAgentRail

from .data_entry import ENTRY_NAME, data_entry_section
from .analysis_task_tool import AnalysisTaskFunction
from ..engine.analysis.entry import EntryRejected, validate_analysis_entry
from .analysis_client import AnalysisClient
from ..engine.common.json_arguments import repair_json_arguments
from jiuwenswarm.server.runtime.session.session_metadata import get_session_metadata

logger = logging.getLogger(__name__)


def model_reservation(text: str, max_output_tokens: int, request_id: str) -> dict:
    """Send only a conservative token count and a digest to the analysis ledger."""
    encoded = text.encode("utf-8")
    try:
        import tiktoken

        count = len(tiktoken.get_encoding("cl100k_base").encode(text, disallowed_special=()))
        estimate = int(count * 1.5)
    except (ImportError, ValueError, OSError):
        estimate = len(encoded)
    return {"request_id": request_id, "input_tokens": estimate, "max_output_tokens": max_output_tokens,
            "input_digest": hashlib.sha256(encoded).hexdigest()}


class AnalysisRuntimeRail(DeepAgentRail):
    """Own analysis identity; model usage cannot be settled by a generated tool argument."""

    priority = 90

    def __init__(self, session_id: str, *, routing_owner: bool = False,
                 visible_skills_provider: Callable[[], set[str]] | None = None,
                 entry_renderer: Callable = data_entry_section):
        super().__init__()
        self.session_id = session_id
        self.analysis_id = ""
        self._initial_usage = {"model_calls": 0, "model_tokens": 0}
        self._analysis_skill_loaded = False
        self._routing_owner = routing_owner
        self._entry_renderer = entry_renderer
        self._visible_skills_provider = visible_skills_provider
        self._entry_source_text = ""
        self._entry_prompt_skills: frozenset[str] | None = None
        self._unfinished_responses = 0
        self._emitted_answer = ""
        self._stream_session = None
        self._analysis_tools: list[Any] | None = None
        self._client = AnalysisClient()
        self._subagents = None
        self.previous_role: Any = None
        self.installed_role: Any = None

    def has_pending_workers(self) -> bool:
        """A running native batch must keep its owning rail until the receipts have arrived."""
        return bool(self._subagents and self._subagents.pending)

    @staticmethod
    def worker_scope(ops: Any, batch_type: type) -> Any:
        """Bind the V2 worker to this tool invocation without passing capability objects to the model."""
        from .subagent_batch import bind_worker_ops

        return bind_worker_ops(ops, batch_type, structured_jobs=True)

    async def before_invoke(self, ctx: Any) -> None:
        query = ctx.inputs.get("query") if isinstance(ctx.inputs, dict) else getattr(ctx.inputs, "query", None)
        await self.begin_turn(query)

    async def begin_turn(self, query: str | None) -> None:
        """Restore the active analysis when the host mounts the rail after before_invoke."""
        self._initial_usage = {"model_calls": 0, "model_tokens": 0}
        self._analysis_skill_loaded = False
        self._entry_source_text = ""
        self._unfinished_responses = 0
        if isinstance(query, str):
            self._entry_source_text = query
        if self.analysis_id or (get_session_metadata(self.session_id) or {}).get("workspace_id"):
            # fork 出的会话把来源会话编号一并带给引擎：绑定建立时继承来源的语义版本
            metadata = get_session_metadata(self.session_id) or {}
            response = await self._call("begin", forked_from=str(metadata.get("forked_from") or ""))
            self.analysis_id = response.get("analysis_id", "")

    async def _call(self, operation: str, **arguments: Any) -> dict:
        metadata = get_session_metadata(self.session_id) or {}
        response = await asyncio.to_thread(self._client.call, operation, session_id=self.session_id,
            workspace_id=str(metadata.get("workspace_id") or ""), analysis_id=self.analysis_id,
            analysis_effort=metadata.get("analysis_effort", "standard"), **arguments)
        self.analysis_id = response.get("analysis_id", self.analysis_id)
        return response

    def init(self, agent: Any) -> None:
        self._agent = agent
        from dataswarm.knowledge.engine.analysis.tool_schema import payload_schema as build_payload_schema

        payload_schema = build_payload_schema()
        card = ToolCard(
            id="analysis_task", name="analysis_task",
            description="分析主流程唯一执行入口：意图登记、公共召回、规划、取数、有限修复和证据汇总。read-results按read_requests批量读取已有结果文件，支持选列和分页，不执行SQL。",
            input_params={"type": "object", "properties": {
                "action": {"type": "string", "enum": ["start", "context", "submit-plan", "dispatch", "review-core",
                    "fetch-prepare", "fetch-step", "fetch-run", "compute-results", "read-results", "status", "finish"]},
                "payload": payload_schema, "task_id": {"type": "string"}}, "required": ["action", "payload"]},
            parallel_safe=False,
            properties={"resilience": {"timeout_s": None}},
        )
        # Registered directly, but hidden from model windows until instructions
        # are loaded. Changing DEFERRED -> DIRECT emits a misleading "removed"
        # catalog delta in ProgressiveToolRail even though the tool is available.
        card.exposure = ToolExposure.DIRECT
        card.set_exposure_declared(True)
        self._analysis_card = card
        self._tool_info = card.tool_info()
        agent.ability_manager.add_ability(card, AnalysisTaskFunction(card=card, func=self.invoke))

    def uninit(self, agent: Any) -> None:
        builder = getattr(agent, "system_prompt_builder", None)
        if builder is not None:
            builder.remove_section(ENTRY_NAME)
            builder.remove_section("data.entry_pending")
        remove = getattr(agent.ability_manager, "remove_ability", None)
        if callable(remove) and agent.ability_manager.get("analysis_task") is self._analysis_card:
            remove("analysis_task")
        if builder is not None:
            builder.remove_section("data.analysis_scope")
        self._entry_prompt_skills = None
        self._agent = None

    def _visible_skills(self) -> set[str]:
        return set(self._visible_skills_provider()) if self._visible_skills_provider is not None else set()

    def _sync_entry_prompt(self) -> None:
        builder = getattr(getattr(self, "_agent", None), "system_prompt_builder", None)
        if builder is None or not callable(getattr(builder, "remove_section", None)):
            return
        visible = frozenset(self._visible_skills()) if self._routing_owner else frozenset()
        if visible == self._entry_prompt_skills:
            return
        self._entry_prompt_skills = visible
        section = self._entry_renderer(set(visible)) if self._routing_owner else None
        if section is None:
            builder.remove_section(ENTRY_NAME)
        else:
            builder.add_section(section)

    async def invoke(self, action: str, payload: dict, task_id: str | None = None) -> dict:
        # Admission must happen before workspace resolution or any lifecycle write.
        if task_id:
            if action not in {"fetch-prepare", "fetch-step", "fetch-run"} or payload.get("task_id", task_id) != task_id:
                return {"ok": False, "error": "ValueError", "detail": "task_id仅用于取数且必须与payload.task_id一致"}
            payload = {**payload, "task_id": task_id}
        try:
            if action == "start":
                if not self._analysis_skill_loaded:
                    raise EntryRejected("ENTRY_CAPABILITY_UNSUPPORTED", "先成功加载 dw-analysis 技能再启动分析")
                if self._visible_skills_provider is not None and "dw-analysis" not in self._visible_skills():
                    raise EntryRejected("ENTRY_CAPABILITY_UNSUPPORTED", "当前无权使用 dw-analysis")
                if self.analysis_id:
                    raise EntryRejected("ENTRY_ALREADY_RUNNING", "继续当前分析，不要重新 start 重置预算")
                validate_analysis_entry(payload.get("entry_decision"), payload.get("question_raw"),
                                        source_text=self._entry_source_text)
            elif "entry_decision" in payload:
                raise EntryRejected("ENTRY_DECISION_INVALID", "entry_decision 仅用于 start")
        except EntryRejected as exc:
            return {"ok": False, "reason": exc.reason, "detail": str(exc)}

        try:
            from .subagent_batch import current_ops

            ops, batch_type = current_ops(self.session_id) or (None, None)
            batch = self._subagents
            if batch and batch.pending and action in {"fetch-run", "finish", "read-results", "compute-results"}:
                if not ops:
                    return {"ok": False, "reason": "analysis_worker_unavailable",
                            "next_action": "恢复当前会话的取数插件后再收取在途任务。"}
                if action in {"read-results", "compute-results"}:
                    if (await self._call("view"))["state"].get("phase") == "closing":
                        results = await batch.collect(ops, self._call, self._model_output_budget(), drain=True)
                        return {**results, "status": "worker_results_collected", "deferred_action": action,
                                "next_action": "子任务收尾结果已收齐，先综合返回结论；仍需数据时再读取已有结果。"}
                elif action == "fetch-run":
                    return await batch.collect(ops, self._call, self._model_output_budget())
                else:
                    await self._call("worker-closing")
                    await batch.collect(ops, self._call, self._model_output_budget(), drain=True)
            response = await self._call("invoke", action=action, payload=payload,
                **({"plugin": True} if ops else {}),
                initial_usage=self._initial_usage, skill_loaded=self._analysis_skill_loaded,
                skill_available=self._visible_skills_provider is None or "dw-analysis" in self._visible_skills(),
                source_text=self._entry_source_text)
            if (payload.get("current_answer") or action == "review-core") and self._stream_session is not None:
                await self._emit_current_answer(self._stream_session)
            receipt = response["receipt"]
            if ops and batch_type and response.get("jobs"):
                if batch is None:
                    batch = self._subagents = batch_type()
                await batch.start(ops, response["jobs"], self._call, self._model_output_budget())
                receipt.update(await batch.collect(ops, self._call, self._model_output_budget()))
            return receipt
        except asyncio.CancelledError:
            if self._subagents:
                try:
                    await self._subagents.cancel(self._call)
                except (ValueError, RuntimeError, OSError):
                    logger.exception("Failed to settle cancelled analysis workers")
            raise
        except (ValueError, RuntimeError, OSError) as exc:
            return {"ok": False, "reason": "knowledge_service_unavailable", "detail": str(exc),
                    "next_action": "保留当前分析和证据，知识服务恢复后续跑；不要重新start或绕过服务查询。"}

    async def _analysis_ended(self) -> bool:
        """当前分析是否已经结束。

        分析进行中，取数和报告交付必须走 analysis_task；分析结束后，Agent 可以自行取数、
        交付自己的文件。状态查不到时按未结束处理，保持限制。
        """
        try:
            state = (await self._call("view")).get("state") or {}
        except (ValueError, RuntimeError, OSError):
            return False
        return bool(state) and state.get("status") != "running"

    async def before_tool_call(self, ctx: Any) -> None:
        self._stream_session = getattr(ctx, "session", None)
        if not self.analysis_id:
            return
        inputs = ctx.inputs
        name = getattr(inputs, "tool_name", "")
        arguments = getattr(inputs, "tool_args", None) or {}
        if isinstance(arguments, str):
            # 本 rail 先于 StreamEventRail 执行；参数 JSON 格式错误在此修复并写回，只记 warning。
            repaired, parse_error = repair_json_arguments(arguments)
            if repaired is not None:
                logger.warning("[AnalysisRuntimeRail] repaired malformed tool arguments JSON; tool=%s error=%s",
                               name, parse_error)
                arguments = inputs.tool_args = repaired
                tool_call = getattr(inputs, "tool_call", None)
                if tool_call is not None:
                    tool_call.arguments = repaired
            try:
                arguments = json.loads(arguments)
            except ValueError:
                return  # 无法修复：交给框架按原文报错
        if name == "tool_call" and isinstance(arguments, dict):
            name = arguments.get("name", name)
            arguments = arguments.get("arguments", {})
            if isinstance(arguments, str):
                try:
                    arguments = json.loads(arguments)
                except ValueError:
                    return
        if name == "send_file_to_user":
            if await self._analysis_ended():
                return
            try:
                report = (await self._call("delivery-check"))["report"]
                if report.get("validation") != "passed":
                    raise ValueError("先用analysis_task finish提交report_spec并通过校验，再发送报告；不得另写文件绕过未完成任务")
                paths = arguments.get("abs_file_path_list", [])
                paths = [paths] if isinstance(paths, str) else paths
                expected = {Path(report[key]).resolve() for key in ("html_path", "md_path") if report.get(key)}
                if not paths or any(Path(path).resolve() not in expected for path in paths):
                    raise ValueError("仅可发送本次已校验报告的HTML或Markdown文件")
            except (ValueError, RuntimeError, OSError) as exc:
                ctx.extra["_skip_tool"] = True
                inputs.tool_result = str(exc)
                from openjiuwen.core.foundation.llm import ToolMessage

                inputs.tool_msg = ToolMessage(content=str(exc), tool_call_id=getattr(
                    getattr(inputs, "tool_call", None), "id", ""))
            return
        if name not in {"bash", "code", "execute_sql", "query", "run_sql"}:
            return
        serialized = json.dumps(arguments, ensure_ascii=False).lower()
        if not any(marker in serialized for marker in ("dwcli", "analysis_flow.py", "execute_sql", "db_connector",
                                                       "metric_query.py", "pymysql", "sqlite3.connect")):
            return
        if await self._analysis_ended():
            return
        from openjiuwen.core.foundation.llm import ToolMessage

        denial = "分析取数请使用 analysis_task；直接查询和旧脚本入口不能绕开预算与校验。"
        ctx.extra["_skip_tool"] = True
        inputs.tool_result = denial
        call = getattr(inputs, "tool_call", None)
        inputs.tool_msg = ToolMessage(content=denial, tool_call_id=getattr(call, "id", ""))

    async def before_model_call(self, ctx: Any) -> None:
        self._sync_entry_prompt()
        builder = getattr(getattr(self, "_agent", None), "system_prompt_builder", None)
        if builder is not None and callable(getattr(builder, "add_section", None)):
            from openjiuwen.harness.prompts import PromptSection

            builder.add_section(PromptSection(name="data.analysis_scope", content={
                "cn": "分析先回答原始问题。core是没有它就不能正确回答的必要事实、口径和解释，不等于所有相关诊断。"
                      "标准化问题、conditions和goals不能扩写用户未要求的对照与细分；自行选用的基准记为方法选择或假设。"
                      "首批只取足够形成答案的证据，先说明当前结论，再决定是否值得查驱动。"
                      "多个维度拆解、异常扫描、额外时期趋势属于进一步探索，除非用户明确要求或已有证据指出具体必要疑点。"
                      "这些方向用scope=exploration；requirement_basis说明下一步如何改变判断，不能仅写‘分析需要全面’。"
                      "不要把进一步探索塞进一个core任务的expected_output规避分阶段。"
                      "任务交接写需要形成的判断和可交付答案，不预设判断方向；同口径本期/基准是同一业务问题，不按步骤拆。"
                      "数据完整性、关联唯一性等只在有具体疑点时补证，不能把所有潜在风险都建成必答任务。"
                      "新增探索方向只能由主管决定；子任务不扩题。任务写必要判断、acceptance及required_outputs，"
                      "脚本验收只声明业务结果性质，逻辑角色由子任务绑定实际列，不指定物理表列。"
                      "子任务验收失败或发现新方向返回后，先综合已有成果再决定是否补充探索，不能自动补查。"
                      "首轮只回答最直接的用户问题。全部core任务返回后review-core保存综合答案与必要缺口，"
                      "回执允许后才新增exploration任务；current_answer不能代替首轮综合。"
                      "已有证据充分即finish，深度不靠图表或查询数量。",
                "en": "Answer the original question first. Core work is necessary facts, definitions and explanation, not every related diagnostic. "
                      "Do not expand user conditions through standardization. Record chosen baselines as methodological choices. "
                      "Acquire sufficient core evidence and explain it before investigating drivers. Additional breakdowns, anomaly scans and "
                      "time ranges are exploration unless explicitly requested or needed to resolve a concrete evidence-backed doubt. "
                      "Use scope=exploration and explain how further evidence could change the answer. Do not hide extra diagnostics inside a core task."
            }, priority=32))
        available = self._visible_skills_provider is None or "dw-analysis" in self._visible_skills()
        if not available and not self.analysis_id:
            self._analysis_skill_loaded = False
        # Follow-ups may quote a relevant previous user condition. Never use tool
        # or assistant output as evidence that the user requested analysis.
        from openjiuwen.core.foundation.llm import UserMessage

        source_messages = getattr(ctx.inputs, "messages", None) or []
        sources = [str(m.content) for m in source_messages if isinstance(m, UserMessage)
                   and not any((getattr(m, "metadata", None) or {}).get(key)
                               for key in ("analysis_transient", "analysis_snapshot"))]
        self._entry_source_text = "\n".join(dict.fromkeys([self._entry_source_text, *sources]))
        if not self._analysis_skill_loaded and not self.analysis_id:
            inputs = ctx.inputs
            inputs.tools = [t for t in (getattr(inputs, "tools", None) or []) if getattr(t, "name", "") != "analysis_task"]
            context = getattr(inputs, "model_context", None)
            mutators = getattr(context, "_window_mutators", None)
            if isinstance(mutators, list):
                mutators[:] = [m for m in mutators if not getattr(m, "_analysis_tools", False)]

                async def hide_analysis_tool(_context, window):
                    window.tools = [t for t in window.tools if getattr(t, "name", "") != "analysis_task"]
                    return window

                setattr(hide_analysis_tool, "_analysis_tools", True)
                mutators.append(hide_analysis_tool)
            return
        if not self.analysis_id:
            # Freeze at the same final window boundary before and after start.
            # The intermediate ctx.inputs.tools can differ from the provider's
            # final window after other rails have assembled it.
            self._configure_analysis_request(ctx)
            return
        self._configure_analysis_request(ctx)
        view = await self._call("view")
        state = view["state"]
        if (state.get("report") or {}).get("delivery_status") == "sent":
            report = state["report"]
            ctx.request_force_finish({"output": self._delivery_text(report),
                                      "analysis": report})
            return
        if (state.get("report") or {}).get("validation") == "passed":
            report = dict(state["report"])
            await self._send_budget_artifact(ctx, report)
            if report.get("delivery_status") == "sent":
                ctx.request_force_finish({"output": self._delivery_text(report),
                                          "analysis": report})
                return
        inputs = ctx.inputs
        context = getattr(inputs, "model_context", None)
        if context is not None and hasattr(context, "get_messages"):
            messages = context.get_messages()
            snapshot = view["snapshot"]
            if self._needs_report_completion(state):
                snapshot["next_action"] = (
                    "当前仅保存了分析摘要，尚未生成报告。使用本analysis_id和已有证据，"
                    "调用finish提交report_spec或report_spec_path补生成报告；无需重新取数或start。")
            # Only a resumed context with no tool receipts needs a one-time
            # recovery view. Ordinary turns reuse immutable business receipts.
            from openjiuwen.core.foundation.llm import ToolMessage

            prior_snapshots = [message for message in messages
                               if (getattr(message, "metadata", None) or {}).get("analysis_snapshot")
                               == self.analysis_id]
            if not prior_snapshots and not any(isinstance(message, ToolMessage) for message in messages):
                snapshot["recovery"] = view["recovery"]
            policy_version = state.get("behavior_policy_version", "")
            if policy_version and not any('"behavior_policy"' in str(message.content)
                    and policy_version in str(message.content) for message in messages):
                snapshot["behavior_policy"] = view["behavior_policy"]
            await self._append_analysis_snapshot(ctx, snapshot)
        tools = getattr(inputs, "tools", None) or []
        inputs.tools = [self._tool_info if getattr(t, "name", "") == "analysis_task" else t for t in tools]
        request_id = ctx.extra.setdefault("analysis_model_request_id", uuid.uuid4().hex)
        reserved = await self._reserve_model(inputs, request_id)
        if reserved.get("closing_snapshot"):
            await self._append_analysis_snapshot(ctx, reserved["closing_snapshot"])
            reserved = await self._reserve_model(inputs, request_id, delivery=True)
        ctx.extra["analysis_model_ticket"] = reserved["ticket"]

    async def _reserve_model(self, inputs: Any, request_id: str, *, delivery: bool = False) -> dict:
        """Measure the host request again if closing appended a control snapshot."""
        text = json.dumps({"messages": getattr(inputs, "messages", None) or [], "tools": inputs.tools},
                          ensure_ascii=False, default=lambda obj: obj.model_dump() if hasattr(obj, "model_dump") else str(obj))
        builder = getattr(self._agent, "system_prompt_builder", None)
        if builder is not None:
            text += "\n" + builder.build()
        return await self._call("reserve-model", **model_reservation(text, self._model_output_budget(), request_id),
                                delivery=delivery)

    async def _append_analysis_snapshot(self, ctx: Any, snapshot: dict) -> None:
        """Append changed control state; ordinary counter/time changes do not emit messages."""
        from openjiuwen.core.foundation.llm import UserMessage

        context = getattr(ctx.inputs, "model_context", None)
        messages = (context.get_messages() if context is not None and hasattr(context, "get_messages")
                    else list(getattr(ctx.inputs, "messages", None) or []))
        # Recovery payload and policy rules are one-time supplements, not state changes.
        control = {key: value for key, value in snapshot.items()
                   if key not in {"resources", "recovery", "behavior_policy"}}
        control["close_optional_exploration"] = snapshot.get("resources", {}).get("close_optional_exploration")
        signature = hashlib.sha256(json.dumps(control, ensure_ascii=False, sort_keys=True,
                                              default=str).encode("utf-8")).hexdigest()
        previous = [message for message in messages
                    if (getattr(message, "metadata", None) or {}).get("analysis_snapshot") == self.analysis_id]
        if previous and previous[-1].metadata.get("analysis_control") == signature:
            ctx.inputs.messages = list(messages)
            return
        sequence = max((message.metadata.get("analysis_sequence", 0) for message in previous), default=0) + 1
        message = UserMessage(
            content="当前分析执行状态：" + json.dumps({**snapshot, "sequence": sequence,
                "observed_at": datetime.now(timezone.utc).isoformat()}, ensure_ascii=False, default=str),
            metadata={"analysis_snapshot": self.analysis_id, "analysis_control": signature,
                      "analysis_sequence": sequence})
        if context is not None and callable(getattr(context, "add_messages", None)):
            await context.add_messages(message)
            ctx.inputs.messages = list(context.get_messages())
        else:
            # Lightweight adapters without a persistent ModelContext retain the
            # append in their message list; production uses add_messages above.
            messages.append(message)
            ctx.inputs.messages = list(messages)

    def _phase_tool_info(self, state: dict | None = None):
        """Expose only parameters of the current stage; service validation remains unchanged."""
        from copy import deepcopy

        info = self._tool_info.model_copy(deep=True)
        parameters = deepcopy(info.parameters)
        if not self.analysis_id:
            actions, fields = ["start"], {"question_raw", "entry_decision"}
        elif state is not None and state.get("phase") == "closing":
            actions, fields = ["fetch-run", "finish", "status"], {
                "analysis_id", "task_id", "summary", "report_spec", "report_spec_path"}
        elif state is not None and "context" in state and state["context"] is None:
            actions, fields = ["context", "status"], {"analysis_id", "attempt_id", "source_ids"}
        elif state is not None and not state["tasks"]:
            actions, fields = ["submit-plan", "status"], {"analysis_id", "intent", "tasks", "assumptions", "summary", "perspectives"}
        elif state is not None and any(t["status"] in {"running", "repairing", "interrupted"} for t in state["tasks"].values()):
            # Every leased task executes in the isolated worker; the parent
            # model never builds SQL in its own context.
            actions, fields = ["fetch-run", "dispatch", "submit-plan", "finish", "status"], {"analysis_id", "task_id", "tasks", "assumptions", "summary", "perspectives", "report_spec", "report_spec_path"}
        elif state is not None and any(t.get("needs_revision") for t in state["tasks"].values()):
            actions, fields = ["submit-plan", "finish", "status"], {"analysis_id", "tasks", "assumptions", "summary", "perspectives", "report_spec", "report_spec_path"}
        elif state is not None and any(t["status"] == "planned" for t in state["tasks"].values()):
            actions, fields = ["dispatch", "submit-plan", "finish", "status"], {"analysis_id", "tasks", "assumptions", "summary", "perspectives", "report_spec", "report_spec_path"}
        elif state is not None:
            actions, fields = ["submit-plan", "finish"], {"analysis_id", "tasks", "assumptions", "summary", "report_spec", "report_spec_path", "perspectives"}
        else:
            actions = ["fetch-step", "fetch-run", "dispatch", "fetch-prepare", "submit-plan", "finish", "status"]
            fields = {"analysis_id", "attempt_id", "task_id", "lease", "proposal", "tasks", "assumptions",
                      "summary", "report_spec", "report_spec_path", "perspectives", "compile"}
        if self.analysis_id and (state or {}).get("pending_workers"):
            if "fetch-run" not in actions:
                actions.append("fetch-run")
            fields.add("task_id")
        if "submit-plan" in actions:
            fields.add("data_products")
            fields.add("current_answer")
        if state is not None and state.get("phase") != "closing" and state.get("tasks"):
            actions.append("review-core")
            fields.add("core_review")
        if "dispatch" in actions:
            fields.add("include_optional")
            fields.add("current_answer")
        if state is not None and state.get("status") == "running" and state.get("tasks"):
            actions.append("compute-results")
            fields.update({"attempt_id", "proposal"})
        if self.analysis_id and state is not None and (state.get("tasks") or state.get("phase") == "closing"):
            actions.append("read-results")
            fields.add("read_requests")
        properties = parameters["properties"]
        properties.pop("task_id", None)  # execution compatibility only; model uses payload.task_id
        properties["action"]["enum"] = actions
        payload = properties["payload"]
        payload["properties"] = {k: v for k,v in payload["properties"].items() if k in fields}
        if self.analysis_id:
            payload["properties"].pop("lease", None)
        payload["additionalProperties"] = False
        payload["required"] = (["question_raw"] if not self.analysis_id
                               else ["attempt_id"] if actions in (["context", "status"], ["fetch-prepare"], ["fetch-step"]) else [])
        if actions == ["fetch-step"]:
            payload["oneOf"] = [
                {"required": ["proposal"], "not": {"required": ["compile"]}},
                {"required": ["compile"], "properties": {"compile": {"const": True}},
                 "not": {"required": ["proposal"]}}]
        action_fields = {
            "start": {"question_raw", "entry_decision"}, "context": {"analysis_id", "attempt_id", "source_ids"},
            "submit-plan": {"analysis_id", "intent", "tasks", "assumptions", "summary", "perspectives", "data_products", "current_answer"},
            "dispatch": {"analysis_id", "include_optional", "current_answer"}, "status": {"analysis_id"},
            "review-core": {"analysis_id", "core_review"},
            "compute-results": {"analysis_id", "attempt_id", "proposal"},
            "read-results": {"analysis_id", "read_requests"},
            "fetch-run": {"analysis_id", "task_id"},
            "finish": {"analysis_id", "summary", "report_spec", "report_spec_path"},
        }
        parameters["allOf"] = [
            {"if": {"properties": {"action": {"const": action}}},
             "then": {"properties": {"payload": {"type": "object", "properties": {
                 key: value for key, value in payload["properties"].items() if key in action_fields[action]},
                 **({"required": ["attempt_id", "proposal"]} if action == "compute-results" else {}),
                 "additionalProperties": False}}}}
            for action in actions if action in action_fields]
        info.description += (
            " submit-plan提交业务任务；dispatch仅传analysis_id，服务选择就绪任务；"
            "fetch-run仅续跑活动任务，task_id可省略；finish只传报告与summary，不传tasks/perspectives。")
        info.parameters = parameters
        return info

    def _configure_analysis_request(self, ctx: Any) -> None:
        """Keep one tool schema from skill activation through report delivery."""
        if self._analysis_tools is not None:
            ctx.inputs.tools = list(self._analysis_tools)
        elif hasattr(self, "_tool_info"):
            # Callers without a final-window mutator still need the capability.
            # Do not freeze this intermediate list: other rails may finish
            # assembling the provider window afterwards.
            tools = list(getattr(ctx.inputs, "tools", None) or [])
            tools = [self._tool_info if getattr(tool, "name", "") == "analysis_task" else tool for tool in tools]
            if not any(getattr(tool, "name", "") == "analysis_task" for tool in tools):
                tools.append(self._tool_info)
            ctx.inputs.tools = tools
        context = getattr(ctx.inputs, "model_context", None)
        mutators = getattr(context, "_window_mutators", None)
        if isinstance(mutators, list):
            mutators[:] = [m for m in mutators if not getattr(m, "_analysis_tools", False)]

            async def analysis_tools(_context, window):
                self._freeze_window_tools(window)
                return window

            setattr(analysis_tools, "_analysis_tools", True)
            mutators.append(analysis_tools)

    def _freeze_window_tools(self, window: Any) -> None:
        """Capture the actual final tool window once, never an intermediate list."""
        if self._analysis_tools is None:
            tools = list(window.tools)
            if hasattr(self, "_tool_info"):
                tools = [self._tool_info if getattr(t, "name", "") == "analysis_task" else t for t in tools]
                if not any(getattr(t, "name", "") == "analysis_task" for t in tools):
                    tools.append(self._tool_info)
            self._analysis_tools = [t.model_copy(deep=True) if hasattr(t, "model_copy") else t for t in tools]
        window.tools = list(self._analysis_tools)

    def _model_output_budget(self) -> int:
        """Follow the selected model request configuration without an analysis clamp."""
        react = getattr(self._agent, "_react_agent", None)
        configs = [getattr(getattr(react, "_config", None), "model_config_obj", None),
                   getattr(getattr(getattr(self._agent, "deep_config", None), "model", None), "model_config", None)]
        for config in configs:
            value = getattr(config, "max_tokens", None)
            if isinstance(value, int) and value > 0:
                return value
        from openjiuwen.core.foundation.llm import ModelRequestConfig

        return ModelRequestConfig().max_tokens or 8192

    async def after_model_call(self, ctx: Any) -> None:
        ctx.extra.pop("analysis_model_request_id", None)
        ticket = ctx.extra.pop("analysis_model_ticket", None)
        response = getattr(ctx.inputs, "response", None)
        usage = getattr(response, "usage_metadata", None)
        if usage is not None and hasattr(usage, "model_dump"):
            usage = usage.model_dump()
        actual = None
        if isinstance(usage, dict):
            actual = usage.get("total_tokens")
            if not actual and "input_tokens" in usage and "output_tokens" in usage:
                actual = usage["input_tokens"] + usage["output_tokens"]
            if not actual:
                actual = None
        if not ticket:
            if not self.analysis_id:
                self._initial_usage["model_calls"] += 1
                if actual is None:
                    messages = getattr(ctx.inputs, "messages", [])
                    tools = getattr(ctx.inputs, "tools", [])
                    actual = len(json.dumps([messages, tools], default=str).encode("utf-8")) + self._model_output_budget()
                self._initial_usage["model_tokens"] += actual
            return
        response = await self._call("settle-model", ticket=ticket, actual_tokens=actual)
        state = response["state"]
        calls = getattr(getattr(ctx.inputs, "response", None), "tool_calls", None) or []
        if calls:
            self._unfinished_responses = 0
        if not calls and (state["status"] == "running" or self._needs_report_completion(state)):
            self._unfinished_responses += 1
            continuation = getattr(ctx, "request_model_continue", None)
            if self._unfinished_responses <= 2 and callable(continuation):
                continuation()
                return
            report = (await self._call("budget-report", reason="model_returned_no_deliverable"))["report"]
            ctx.request_force_finish({"output": report["summary"], "analysis": report})

    @staticmethod
    def _needs_report_completion(state: dict) -> bool:
        """A terminal evidence summary still needs the normal report render step."""
        report = state.get("report") or {}
        return (state["status"] in {"completed", "partial"}
                and report.get("delivery_status") == "not_sent"
                and not report.get("generation_error")
                and report.get("validation") not in {"passed", "invalidated"}
                and not report.get("html_path"))

    @staticmethod
    def _delivery_text(report: dict) -> str:
        summary = str(report.get("answer_summary") or report.get("summary") or "").strip()
        non_authoritative = [r for r in report.get("evidence", []) if r.get("authoritative") is False]
        disclosure = ""
        if any(r.get("kind") not in {"computation", "reuse"} for r in non_authoritative):
            disclosure = "\n\n包含探索口径，未经已发布指标的确定性语义验证；定义与局限见报告。"
        elif non_authoritative:
            disclosure = "\n\n报告包含基于已有证据的计算或复用结果，这些结果不等同于已发布指标；口径与局限见报告。"
        return (summary + "\n\n" if summary else "") + "分析报告已生成、校验并发送（HTML 和 Markdown）。" + disclosure

    async def _send_budget_artifact(self, ctx: Any, report: dict) -> None:
        if not report.get("html_path") or report.get("delivery_status") == "sent":
            return
        try:
            await self._call("delivery-check")
        except (ValueError, RuntimeError, OSError):
            report.pop("html_path", None)
            report.pop("md_path", None)
            report["delivery_status"] = "invalidated"
            return
        from openjiuwen.core.foundation.llm.schema.tool_call import ToolCall

        paths = [report[k] for k in ("html_path", "md_path") if report.get(k)]
        call = ToolCall(id="analysis-budget-delivery", type="function", name="send_file_to_user",
                        arguments=json.dumps({"abs_file_path_list": paths}))
        results = await self._agent.ability_manager.execute(ctx=ctx, tool_call=call, session=ctx.session,
                                                          parallel_tool_calls=False)
        import re

        sent = re.search(r"成功发送\s*(\d+)\s*个文件", str(results[0][0])) if results else None
        if sent and int(sent.group(1)) >= len(paths):
            await self._call("delivery-complete", paths=paths)
            report["delivery_status"] = "sent"

    async def after_tool_call(self, ctx: Any) -> None:
        inputs = ctx.inputs
        arguments = getattr(inputs, "tool_args", None) or {}
        if isinstance(arguments, str):
            try:
                arguments = json.loads(arguments)
            except ValueError:
                arguments = {}
        name = getattr(inputs, "tool_name", "")
        if name == "tool_call" and isinstance(arguments, dict):
            name, arguments = arguments.get("name", name), arguments.get("arguments", {})
            if isinstance(arguments, str):
                try:
                    arguments = json.loads(arguments)
                except ValueError:
                    arguments = {}
        result = getattr(inputs, "tool_result", None)
        if result is not None and hasattr(result, "model_dump"):
            result = result.model_dump()
        if isinstance(result, str):
            try:
                decoded = json.loads(result)
                if isinstance(decoded, dict):
                    result = decoded
            except ValueError:
                pass
        text = result if isinstance(result, str) else json.dumps(result, ensure_ascii=False, default=str)
        success = result is not None and not getattr(result, "is_error", False)
        if isinstance(result, dict):
            success = (success and result.get("ok") is not False and result.get("success") is not False
                       and not result.get("error") and not result.get("isError") and result.get("code", 0) == 0)
        elif isinstance(result, str):
            success = success and bool(result.strip()) and not result.lstrip().lower().startswith(("error", "错误", "failed", "success=false"))
        visible = name in {"skill_tool", "read_file"} and (
            self._visible_skills_provider is None or "dw-analysis" in self._visible_skills())
        if visible and success and isinstance(arguments, dict):
            if (name == "skill_tool" and arguments.get("skill_name") == "dw-analysis"
                    and arguments.get("relative_file_path", "SKILL.md") == "SKILL.md"
                    and "skill_content" in text):
                self._analysis_skill_loaded = True
            elif name == "read_file":
                from jiuwenswarm.common.paths import get_agent_skills_dir

                supplied = arguments.get("file_path") or arguments.get("path")
                if supplied and Path(str(supplied)).resolve() == (Path(get_agent_skills_dir()) / "dw-analysis" / "SKILL.md").resolve():
                    self._analysis_skill_loaded = True
        if not self.analysis_id:
            return
        if name == "analysis_task" and success and isinstance(arguments, dict) and (
                arguments.get("payload") or {}).get("current_answer"):
            await self._emit_current_answer(ctx.session)
        if getattr(inputs, "tool_name", "") != "send_file_to_user":
            return
        result = str(getattr(inputs, "tool_result", ""))
        if "成功发送" not in result:
            return
        arguments = getattr(inputs, "tool_args", None) or {}
        await self._call("delivery-result", arguments=arguments, result=result)

    async def _emit_current_answer(self, session: Any) -> None:
        """Stream a service-validated business answer without accessing its ledger."""
        from openjiuwen.core.session.stream import OutputSchema

        answer = (await self._call("current-answer")).get("summary", "")
        if not answer or answer == self._emitted_answer:
            return
        await session.write_stream(OutputSchema(type="llm_output", index=0, payload={"content": answer + "\n\n"}))
        self._emitted_answer = answer
