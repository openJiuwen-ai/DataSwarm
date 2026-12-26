# 分析依据面板（jiuwenswarm 展示适配）

面向 jiuwenswarm 的分析依据展示适配模块，目录独立，可引用引擎内部模块；引擎核心不反向依赖本模块。功能决策与拒绝方案见 [F_18](../../../docs/features/F_18_analysis-panel-adaptation.md)，展示规约见 [S_14](../../../docs/specs/S_14_frontend-analysis-workbench.md)。

## 组成

| 路径 | 职责 |
|---|---|
| `plugin/manifest.json` | V2 系统插件声明：`conversation.panel.right`、`conversation.header.actions` 和 `conversation.session.content.after` 三个槽位贡献 |
| `plugin/entry.py` | `ui.ready` 渲染右侧 `Iframe`（带 `session_id`、`workspace_id`、`engine`，`open_when` 用 `analysis_task` 工具信号）和入口卡；受理 `ui.click` 打开面板；页面资源按连接发布为 V2 资源目录 |
| `plugin/assets/` | 面板页面构建产物，由 `frontend/` 构建生成，随插件包部署 |
| `frontend/` | 独立 Vite/React 页面：分析依据工作台、GET + SSE 客户端；`src/analysis/` 由原基座分析工作台迁入并改为独立运行 |
| `scripts/build.py` | 调用前端构建写入 `plugin/assets/` |

## 运行边界

- 插件只通过引擎公开 HTTP/SSE 读取分析状态；不操作分析元库，不保存分析状态。
- 面板页面 `GET /v1/workspaces/{workspace_id}/analyses?session_id=...` 取只读投影（响应为 `/v1` 信封），订阅 `GET /v1/workspaces/{workspace_id}/analyses:events?session_id=...` 的 `sync` / `invalidate` 事件，按 revision 去重、单请求在途刷新。
- 入口卡挂在 AI 最终回复后，展示问题、概念、任务进度、SQL 条数和阶段判断或报告摘要。对话右上角保留简短进度入口。两者使用同一会话的记录，默认跳过超时且没有进展的空登记（见 S14）。产物在页面内预览，不联动宿主产物页签；工具卡按宿主通用样式原样展示。
- 部署由 `dataswarm/extension_runtime.py` 扫描 `dataswarm/adapters/jiuwenswarm/*/plugin/manifest.json` 首次写入。

## 验证

- `tests/unit_tests/dataagent/test_analysis_panel_extension.py`
- `tests/unit_tests/dataagent/test_analysis_notify.py`（引擎事件流与 SSE）
- 前端：`cd frontend && npm run build`（`tsc --noEmit && vite build`）
