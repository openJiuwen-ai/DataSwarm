# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""巡检批次列表的单测：状态以 dw_inspection_runs 为准，manifest 只读不写。

回归背景：对话触发的巡检是 Agent bash 工具起的 run_pipeline 子进程，不归 web
服务进程表管；此前「不在进程表即孤儿」的兜底会把在跑的批次 manifest 改写成
failed，等 run_pipeline 收尾写终态 manifest 又变回成功 → 治理界面状态漂移。
"""
from __future__ import annotations

import json

from dataswarm.knowledge.engine.governance import inspection_api
from dataswarm.knowledge.engine.governance import inspection_service as svc


class _FakePopen:
    def __init__(self, return_code: int | None):
        self._return_code = return_code

    def poll(self):
        return self._return_code


def test_inspection_runs_reads_meta_db(monkeypatch):
    """列表源是元数据库（按工作空间过滤），不再扫描 manifest 目录。"""
    seen = {}

    def fake_list_runs(meta_ref, *, workspace_id=None):
        seen["meta_ref"] = meta_ref
        seen["workspace_id"] = workspace_id
        return [{"run_id": "run-1", "status": "running"}]

    monkeypatch.setattr(svc, "list_runs", fake_list_runs)
    runs = inspection_api.list_runs("doris://meta", "default")

    assert runs == [{"run_id": "run-1", "status": "running"}]
    assert seen == {"meta_ref": "doris://meta", "workspace_id": "default"}


def test_running_manifest_is_left_untouched(monkeypatch, tmp_path):
    """回归：在跑的批次 manifest 保持原样（此前被误改写为 failed 即本 bug）。"""
    run_dir = tmp_path / "runs" / "run-chat"
    run_dir.mkdir(parents=True)
    manifest_path = run_dir / "manifest.json"
    original = {"run_id": "run-chat", "status": "running", "workspace_id": "default"}
    manifest_path.write_text(json.dumps(original), encoding="utf-8")

    monkeypatch.setattr(svc, "list_runs",
                        lambda meta_ref, *, workspace_id=None: [dict(original)])
    # 对话触发的巡检不在本进程的进程表里；巡检结果目录指到临时目录
    monkeypatch.setattr(inspection_api, "inspection_root", lambda: tmp_path)
    monkeypatch.setattr(inspection_api, "inspection_processes", {})
    runs = inspection_api.list_runs("doris://meta", "default")

    assert runs[0]["status"] == "running"
    assert json.loads(manifest_path.read_text(encoding="utf-8")) == original


def test_refresh_processes_only_reaps_finished(monkeypatch, tmp_path):
    """进程表只做回收，不再按退出码改状态（状态收敛交给库 + 超时）。"""
    manifest_dir = tmp_path / "runs" / "run-dead"
    manifest_dir.mkdir(parents=True)
    manifest_path = manifest_dir / "manifest.json"
    original = {"run_id": "run-dead", "status": "running"}
    manifest_path.write_text(json.dumps(original), encoding="utf-8")

    monkeypatch.setattr(inspection_api, "inspection_root", lambda: tmp_path)
    monkeypatch.setattr(inspection_api, "inspection_processes", {"run-dead": _FakePopen(2),
                                                                 "run-live": _FakePopen(None)})
    inspection_api.refresh_processes()

    assert list(inspection_api.inspection_processes) == ["run-live"]
    assert json.loads(manifest_path.read_text(encoding="utf-8")) == original
