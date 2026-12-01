# 前端分析工作台

## 元信息

| 项 | 值 |
|---|---|
| 类型 | spec |
| 关联模块 | `jiuwenswarm/channels/web/frontend/src/{features,components,stores,services}`、`frontend/AGENTS.md` |
| 最近一次修订日期 | 2026-12-01 |
| 关联 feature | （暂无） |

## 范围 / 边界

本规约管：分析工作台/追踪/语义浏览器的展示状态与刷新、只读追踪渲染、对话过程卡与右侧工作区、前端与后端的 API 绑定、浏览器兼容与主题/SVG 约束。

本规约不管：报告内容与证据规则（S09）、后端通知（S09）、分析编排（S02）。

## 不变量

1. **展示只读**：页面不为补资料重新取数、召回、检查或运行模型。
2. 分析状态由 App **单次读取并共享**给过程卡和右侧页签，不各自重复请求。
3. `useAnalysisWorkbench` 收到 `chat.analysis_updated` 后合并刷新，**只允许一个请求在途**；连接正常时无周期轮询，断线每 6.5 秒兜底，重连/聚焦补读，失败保留旧数据并重试。
4. 工作台随业务阶段自动打开；手动选标签后暂停跟随，关闭后同一分析不反复弹出。
5. 工作依据并入 `ToolPanel/ExpandedPanel` 的同一右侧工作区，与任务、产物页签切换，默认对话/工作区各占 50%，可拖拽及全屏；收起态保留工作依据入口，ChatPanel 内不再嵌套第二个面板。
6. `WorkflowProgress/WorkflowOverview` 位于对应提问的对话过程卡中，独立一行"执行过程"默认收起，执行中用转圈图标及实际活动任务/阶段预览；完成后停止转圈，点击整行回看横向自适应依赖图。子任务标题、状态、详情链接独立保留；交付全文在右侧详情。任务边来自 `depends_on`；**不把 SQL 成功当任务完成**，不编造未记录的报告依赖。
7. 新增工作台交互**固定使用产品动效**，不跟随系统减少动态效果设置；历史内容不重播，不修改执行状态或引入模型调用。
8. `ProgressiveText` 将新文字按长度在 0.48–2.2 秒内分批呈现；折叠详情打开时才挂载正文；预留完整布局避免滚动跳变。
9. 自动跟随进度只在理解、知识、任务之间切换，查询执行和恢复留在任务页，SQL 由用户主动打开。
10. 对话与详情在底部阅读时平滑跟随新增内容，向上滚动、触摸或拖动滚动条时停止跟随；切换会话按原位置恢复。
11. `useFollowTab` 每页至少停留 3 秒，计时按进入页签时间，不随数据回包重置；手动选页签立即响应并暂停跟随。
12. 任务结果预览由 `ResultPreview` 保留表格完整布局；进入会话时已有表格直接显示。
13. 语义浏览器 `features/semanticBrowser/` 入口 `/dataagent/semantic-browser`，提供关系地图、知识资料、字段取值和数据画像；默认不连接 Neo4j、不执行模型或业务 SQL；按当前空间启用源和发布快照过滤，敏感字段不返回取值或画像内容。
14. 前端工程约束（`frontend/AGENTS.md`）：Chrome/Chromium 107 为最低基线；遵循 `.prettierrc.cjs`；业务组件禁止硬编码颜色，使用语义主题 token（CSS `var(--color-*)` / Tailwind 语义类）；静态单色 SVG 用 `currentColor` 并经 SVGR 引入。
15. 状态管理跟 `stores/` 既定模式（`chatStore`、`toolResultLifecycle` 等），不引入新状态库；可视化复用 ECharts / @xyflow/react / CodeMirror，样式 Tailwind 优先。

## 接口契约

- `features/`：`chatTimeline`（会话）、`analysisWorkbench`（工作台）、`analysisTrace`（分析追踪）、`semanticBrowser`（语义浏览）、`dataAsset`/`datasource`/`metricsV2`（数据资产）、`governance`（治理）等。
- `components/`：`ArtifactsPanel`、`CronPanel`、`ToolPanel`/`ExpandedPanel` 等。
- `stores/`：`chatStore`、`agentCatalogStore`、`connectorStore`、`cronStore`、`datasourceWorkspaceStore`、`goalStore`、`harnessStore` 等。
- `services/`：`streamDeltaBatcher`、`webClient`、`sessionEventGate` 等。
- 通知事件：`chat.analysis_updated`（会话/空间/分析 ID/版本）→ `useAnalysisWorkbench`。

## 数据结构 / 状态机

- 工作台状态：跟随中 / 手动选中 / 关闭；刷新单请求在途 + 断线兜底。
- 过程卡：默认收起 → 执行中预览 → 完成停止转圈 → 点击回看依赖图。
- 结果预览：表格布局保留 + 错开入场；历史快照不重播。

## 与其它 spec 的关系

- 上游：S09 提供 `trace_view` 投影与通知事件；S02 提供分析状态。
- 关联：S13 约束前端不重放/不改写历史；S12 约束技能提示不投影到前端。
