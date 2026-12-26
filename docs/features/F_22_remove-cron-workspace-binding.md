# 移除定时任务的数据工作空间归属

## 元信息

| 项 | 值 |
|---|---|
| 日期 | 2026-12-26 |
| 范围 | `dataswarm/extension/cron_workspace/`、`dataswarm/upstream_patches/cron_workspace.py`、基座 patch 中 cron 工作空间绑定与前端任务页绑定、测试与文档 |
| 前序 | [F17](F_17_workspace-plugins.md) |

## 背景

[F17](F_17_workspace-plugins.md) 为定时任务增加了“任务 → 数据工作空间”归属：任务页创建任务后由网关插件记录绑定，会话内创建任务快照当前会话空间，执行会话按 `cron_id` 取回绑定；未绑定任务按引擎默认空间执行。该能力依赖宿主 patch（cron 工具、会话创建、任务页前端）和一个网关插件、一个运行时补丁。

DataSwarm 当前没有业务功能依赖定时任务的工作空间归属，定时任务保留为宿主通用能力即可，不再维护这套归属链路。

## 决策

- 删除网关插件 `dataswarm/extension/cron_workspace/` 与 `dataswarm/upstream_patches/cron_workspace.py`；`install_runtime_patches()` 不再安装默认工作空间补丁。产品构建静态清单与扩展包枚举测试同步移除。
- 从基座 patch 移除：
  - `runtime/cron/workspace_binding.py` 文件（新增 105 行）；
  - `agents/harness/common/tools/cron/cron_runtime.py`、`cron_tools.py` 的 `workspace_id` 透传、创建/删除任务时的绑定调用；
  - `channels/web/frontend/src/components/CronPanel/index.tsx` 创建任务后调用 `dataswarm.cron.bind_workspace` 的代码；
  - `server/runtime/agent_adapter/interface_deep.py` 中 `workspace_id` 快照键；
  - `runtime/session_provisioner.py` 的 `_resolve_create_workspace_id` 去掉 `cron_id → 绑定空间` 分支，只使用请求显式传入的 `workspace_id`（普通会话归属逻辑不变）。
- 定时任务本身（任务页、cron 工具、执行会话）保留；执行会话的 `workspace_id` 为空，按未归属会话处理，在默认空间展示/执行。
- 更新 [S16](../specs/S_16_iframe-integration-contract.md) 第 8、9 条：不再约定定时任务归属工作空间。

## 拒绝的方案

- 保留绑定但隐藏任务页入口：patch 与运行时依赖仍在，后续跟进基座仍要合并。
- 把 cron 归属改由系统插件实现：宿主 cron 工具与会话创建仍需要 patch 写入/读取 `workspace_id`，复杂度不降反升。

## 验证

- 删除 `tests/unit_tests/dataagent/test_cron_workspace_extension.py`；`test_session_workspace_isolation.py` 移除定时任务绑定/执行会话归属相关用例，保留会话元数据透出、列表过滤、分叉继承等断言。
- `test_analysis_worker_extension.py` 的剩余插件断言更新为只含 `dataswarm.branding`。
- 基座前端 `npx tsc --noEmit`；基座 patch 重新生成后 `dev_workspace.py status` 无差异。
