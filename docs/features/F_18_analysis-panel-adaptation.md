# 分析依据迁入 jiuwenswarm 展示适配模块

## 元信息

| 项 | 值 |
|---|---|
| 日期 | 2026-12-24 |
| 范围 | `dataswarm/adapters/jiuwenswarm/analysis_panel/`、引擎分析事件流、基座补丁清理 |
| 测试基线 | `test_analysis_panel_extension.py`、`test_analysis_notify.py`、`test_iframe_pages_extension.py`、`test_frontend_pages.py` 通过；面板前端 `tsc --noEmit` 与 `vite build` 通过 |
| 关联规约 | [S14](../specs/S_14_frontend-analysis-workbench.md)、[S08](../specs/S_08_workspace-and-multi-source.md) |

## 背景

分析依据工作台原先直接改基座前端（App/ChatPanel/ToolPanel/ExpandedPanel 与 `features/analysisWorkbench`），通过 `chat.analysis_updated` WebSocket 事件更新，产物联动宿主页签。基座升级、评审和界面边界都被展示代码占住。

知识引擎的定位是独立知识与本体能力，jiuwenswarm 专属展示适配需要单独目录；上游现已提供 `ui.render` 槽位、右侧插件页签、`Iframe` 根与 `open_when`，可以承接这类展示。

## 决策

- 新增定制模块 `dataswarm/adapters/jiuwenswarm/analysis_panel/`，目录独立，允许引用引擎内部模块；引擎核心不反向依赖该模块。
- 右侧面板由插件通过 `conversation.panel.right` 推 `Iframe` 根节点（`src` 带 `session_id`、`workspace_id`、`engine`），页面资源通过插件资源目录按连接发布；`open_when` 使用 `tool.call:analysis_task` / `tool.done:analysis_task`。
- 会话入口卡通过 `conversation.session.content.after` 推轻量组件树，展示当前分析的问题理解、概念、进度条、子任务状态、SQL 数量和阶段判断或报告摘要。卡片最多展示 3 个子任务，并区分报告已生成和已发送的状态；按钮 `openPanel` 指向同一包的面板实例，`ui.click` 由插件受理。沿用宿主原生的请求 ID，不为缺少请求 ID 的历史回复补挂卡片。
- 收起状态下宿主右栏没有独立的插件插槽。插件使用 `conversation.header.actions` 在右上方显示分析状态与任务计数，点击进入同一面板。普通对话不显示分析摘要。
- 对超过本次分析时限且没有任何进展的空登记，入口与面板优先选取同会话最近有效记录，历史选择器保留空登记并明确提示。任务进度与 SQL 数量来自选中分析，各个任务分别展示其记录。
- 面板页面迁入模块 `frontend/`，独立 Vite 工程，构建产物写入 `plugin/assets/`；数据通过 `GET /v1/workspaces/{workspace_id}/analyses?session_id=...` 和引擎 SSE 获取。
- 引擎新增通用 SSE 端点 `GET /v1/workspaces/{workspace_id}/analyses:events?session_id=...`（2026-12-26 随上游 `/v1` 迁移）：先推 `sync`（当前分析 revision），再在 `notify.publish` 合并投递时向匹配 `(workspace_id, session_id)` 的订阅者推 `invalidate`；每订阅者有界队列，满了丢最旧，慢客户端不阻塞提交。
- 退役 `chat.analysis_updated` 网关转发：删除 `jiuwenswarm/gateway/channel_manager/web/analysis_http.py` 与 `dataswarm_gateway` 中的分析路由挂载，`notify.publish` 改为进程内 SSE 分发。
- 移除独立分析追踪页及其侧栏入口和路由。用户在对话中查看分析依据，保留引擎追踪接口。
- 工具卡按宿主通用样式原样展示，不做过滤；`MessageList`/`ToolCallDisplay`/`ToolGroupDisplay` 的过滤引用随基座补丁移除。
- `dataswarm/extension_runtime.py` 增加 `dataswarm/adapters/jiuwenswarm/*/plugin/manifest.json` 的发现与首次部署。

## 拒绝的方案

- **用 `Panel` 组件树重写右侧工作台**：白名单组件没有依赖图、表格、SQL 高亮，且有 512 节点 / 256 KiB 帧限制，只能做摘要卡。
- **继续用 WebSocket `chat.analysis_updated` 驱动面板**：需要保留基座网关转发与分析专属事件；面板页面改用事件流，宿主只剩通用槽位与插件机制。
- **面板页面放进引擎托管的业务 SPA**：会把 jiuwenswarm 专属页面塞进通用引擎前端；先走插件资源目录，沙箱与跨域问题再评估同源备选。
- **继续保留工具卡过滤与入口卡原位**：产品确认接受入口卡挂到 AI 回复后、工具卡原样展示，相应补丁一并删除。
- **要求每次新分析自动打开并指定宽度**：接受宿主 `open_when` 每会话首次自动打开的规则和默认宽度，不新增插件宽度 API。

## 验证

- 引擎：`test_analysis_notify.py` 覆盖事件合并、订阅过滤、有界队列、退订唤醒、SSE 帧格式与路由输出。
- 插件：`test_analysis_panel_extension.py` 覆盖 manifest 槽位、引擎地址、工作空间解析、面板 `Iframe` 与 `open_when`、资源目录按连接复用、入口卡渲染与 `ui.click` 受理、V2 包安装。
- 前端构建使用 `tsc --noEmit` 和 `vite build`。业务前端只构建 6 个业务页。
- 部署：`extension_runtime` 首次部署集合包含 `dataswarm.analysis.panel`。

## 已知遗留

- 真实浏览器中的自动打开、断线重连、iframe 沙箱下 EventSource/CORS、面板宽度与主题一致性需在隔离实例验收。
- 分析强度选择器独立维护，本次清理保留其行为。
- 右侧收起区由宿主内置模块渲染。标题栏摘要在进入会话和收到最终回复时更新，面板打开后由 SSE 推动内容刷新。
