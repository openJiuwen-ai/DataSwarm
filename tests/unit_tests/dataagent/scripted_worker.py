# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Script model replies outside the service while exercising real grants, actions and projection."""
from __future__ import annotations

from dataswarm.extension.analysis_worker.worker_context import plugin_feedback, plugin_job
from dataswarm.knowledge.engine.analysis import plugin_worker, task_store, worker_grants
from dataswarm.knowledge.engine.analysis.contracts import FetchAction


def build_default_provider():
    raise AssertionError("The test must provide scripted host replies")


def run(body):
    """Drive the service protocol with a deterministic test model, without an AgentServer."""
    aid = body["analysis_id"]
    grants = []
    receipt = worker_grants.resume(body, grants)
    if not grants:
        return receipt
    grant, = grants
    job = plugin_job(plugin_worker.prepare(aid, grant))
    usage = {"id": job["id"], "calls": 0, "tokens": 0}
    if not job.get("done"):
        provider = build_default_provider()
        provider.stable_prefix = job["prompt"]
        messages = [{"role": "system", "content": job["prompt"]}, {"role": "user", "content": job["query"]}]

        def count(_prompt):
            usage["calls"] += 1
            assert usage["calls"] <= job["calls"]

        provider.before_request = count
        for _ in range(job["calls"]):
            def save(history):
                assert history[:len(messages)] == messages
                messages[:] = history

            proposal = provider.generate_typed_messages(messages, FetchAction, max_retries=2, on_messages=save)
            info = getattr(provider, "last_completion", None)
            if info:
                usage["tokens"] += (info.input_tokens or 0) + (info.output_tokens or 0)
            result = plugin_feedback(plugin_worker.step(aid, job["id"], proposal.model_dump()))
            if result["done"]:
                break
            messages.extend({"role": "user", "content": text} for text in result["feedback"])
        completions = getattr(provider, "completions", [])
        if completions:
            usage["tokens"] = sum((i.input_tokens or 0) + (i.output_tokens or 0) for i in completions)
    with task_store.mutate(aid) as state:
        return worker_grants.settle(state, usage)
