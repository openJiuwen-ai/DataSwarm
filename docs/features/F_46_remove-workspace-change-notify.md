# 移除未使用的工作空间变更通知链路

## 元信息

| 项 | 值 |
|---|---|
| 日期 | 2026-12-28 |
| 范围 | `jiuwenswarm/gateway/channel_manager/web/{internal_http,struct_change_http}.py`、`jiuwenswarm/extensions/dataswarm_gateway/`、`dataswarm/knowledge/service/{gateway_notify,gateway_client}.py`、`dataswarm/knowledge/service/v1/{domains/workspaces,retired}.py`、测试与文档 |
| 测试基线 | 135 项相关 Python 单测、14 项 Gateway 客户端单测、15 项前端 engineApi 单测通过；Ruff 通过；基座 patch 48 个文件（+1427/-147） |
| 前序 | [F_09](F_09_base-follows-jiuwenswarm-develop.md)、[F_28](F_28_plugin-sourced-workspace-selection.md)、[F_30](F_30_iframe-plugin-workspace-state-persistence.md) |
| 关联规约 | [S_08](../specs/S_08_workspace-and-multi-source.md)、[S_17](../specs/S_17_edke-v1-api.md) |

## 背景

原实现通过 `POST /v1/workspaces` 与 `POST /v1/workspaces/{workspace_id}:select` 的可选 `session_id`，
由引擎经 Gateway `/internal/struct-change/notify` 向宿主会话推送 `chat.struct_change`。宿主前端
不再监听该事件，`iframe_pages` 工作空间切换器改由本地 `FooterState` 与插件 `ops.state` 维护当前空间，
产品 SPA 也不调用 `:select` 或传 `session_id`；该链路已无产品调用方和消费者，仅剩 API 字段、路由与测试。

## 决策

- 删除基座 `internal_http.py`、`struct_change_http.py` 与 `dataswarm_gateway` 扩展的 HTTP 路由挂载包装，扩展只保留 `path.select_file` 方法注册。
- 删除 `dataswarm/knowledge/service/gateway_notify.py`；`gateway_base_url()` 迁入仍在使用它的 `gateway_client.py`。
- 删除 `/v1/workspaces/{workspace_id}:select` 接口，以及创建接口的 `session_id` 入参和 `notify_forwarded` 出参；旧地址 `POST /api/dataagent/workspaces/{workspace_id}/select` 在 `retired.py` 登记退役。
- `internal_auth.get_struct_change_token()` 保留：分析、场景等其他内部 HTTP 调用仍在使用该实例令牌与请求头。
- 同步更新 S_08、S_17、OpenAPI/旧地址映射、相关测试和 F_09 说明。

## 拒绝的方案

- **保留 `:select` 只去掉推送**：该接口没有任何引擎侧状态写入，去掉通知后仅剩存在性检查，保留会留下名不副实的公共接口。
- **继续由宿主前端监听 `chat.struct_change`**：工作空间选择已由插件 `ops.state` 恢复、宿主由插件树同步，监听只会带来重复状态源。
- **删掉整个 `dataswarm_gateway` 扩展**：`path.select_file` 的文件类型过滤仍被数据源表单使用，等上游本机文件选择能力落地后再整体移除。

## 验证

- 删除 `test_workspace_change_notify.py`、`test_struct_change_notify.py`；更新 `test_edke_v1_workspaces.py`、`test_engine_process.py`、`test_dataswarm_gateway_extension.py`、`test_guard_removed.py`、`engineApi.test.mjs`。
- 重新导出 S_17 OpenAPI 与旧地址映射（172 条映射、13 条退役）；`edke_contract.py --check` 通过。
- 基座 patch（新基线 `develop-7afd54261`）从 50 个文件 / +1598 行降到 48 个文件 / +1427 行（patch 文件 2826 → 2636 行）：删除 `internal_http.py`、`struct_change_http.py` 和 `dataswarm_gateway/extension.py` 的路由挂载部分；同步去掉已被上游实现的 `InputArea.tsx` contenteditable 清空重复补丁。

## 已知遗留

- `dataswarm_gateway` 扩展仍保留 `path.select_file`；上游提供本机文件选择过滤后一并删除。
