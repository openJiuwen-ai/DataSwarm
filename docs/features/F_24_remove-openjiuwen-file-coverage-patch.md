# 移除 openjiuwen 文件覆盖校验补丁

## 元信息

| 项 | 值 |
|---|---|
| 日期 | 2026-12-26 |
| 范围 | `dataswarm/upstream_patches/openjiuwen.py`、`tests/unit_tests/common/test_file_coverage_patch.py`、基座 patch 中 `server/worker/runtime_backend.py` 的调用、`dataswarm/AGENTS.md` |
| 前序 | [F04](F_04_reduce-base-runtime-patch.md) |

## 背景

此前对 openjiuwen 的 `WriteFileTool.invoke` / `EditFileTool._invoke_unlocked` 打了运行时补丁（`dataswarm/upstream_patches/openjiuwen.py`），修复“自己 `write_file` 过的非空文件再次 `write_file` 覆盖被报 `0 of 0 lines`”的问题；当时已向 agent-core 提 issue（#2948）。该问题并非必现场景，团队评估后不再在产品侧维护这个依赖补丁。

## 决策

- 删除 `dataswarm/upstream_patches/openjiuwen.py` 及对应单测 `tests/unit_tests/common/test_file_coverage_patch.py`。
- 基座 `server/worker/runtime_backend.py` 的启动挂载只保留 `install_runtime_patches()`（命令环境注入、空正文保护、PowerShell 识别、统一 bash 路由）；`patch_openjiuwen_file_coverage()` 的导入与调用移除。
- `dataswarm/AGENTS.md` 的验证入口去掉 `test_file_coverage_patch.py`。
- 上游 agent-core issue #2948 保持开放，由上游决定是否修复；若后续再次遇到可重新引入或直接升级依赖。

## 拒绝的方案

- 继续保留 AST 指纹门控补丁：问题非必现，维护成本与依赖版本升级时的告警成本高于收益。

## 验证

- 全仓检索 `patch_openjiuwen_file_coverage` / `dataswarm.upstream_patches.openjiuwen` / `test_file_coverage_patch` 无残留引用。
- 基座 patch 重新生成后 `dev_workspace.py status` 无差异；`runtime_backend.py` hunk 仅剩 `install_runtime_patches()`。
