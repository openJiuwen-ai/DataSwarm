# 报告、追踪与展示

## 元信息

| 项 | 值 |
|---|---|
| 类型 | spec |
| 关联模块 | `dataswarm/knowledge/engine/analysis/{report_contract,report_validation,report_recovery,report_numbers,perspectives,trace_view,views,notify}.py`、`fetch_service.py`、`skills/dw-report/scripts/*`、`dataswarm/adapters/jiuwenswarm/analysis_panel/` |
| 最近一次修订日期 | 2026-12-30 |
| 关联 feature | [F18](../features/F_18_analysis-panel-adaptation.md) |

## 范围 / 边界

本规约管：报告契约（证据引用、图表证据绑定、数字核验、视角覆盖）、报告恢复与部分交付、正常/预算收尾的渲染与版本检查、只读追踪（引擎 `trace_view` 与会话分析依据面板）、会话级分析通知。

本规约不管：任务编排与预算 policy（S02）、证据/计算（S04）、前端整体架构与动效（S14）。

## 不变量

1. 正常分析报告**至少有一张基于有效证据的实际图表**；仅剩服务批准的待核验草稿时可无图。
2. `report_contract.py` 负责证据引用与图表证据绑定；多份 CSV 的图用章节顶层 `data_evidence_ref`，列和粒度需对应。
3. `report_numbers.py` 核验正文 `numeric_facts` 的 CSV 行列、显式合计、加减乘除和展示舍入，渲染时填充占位符；KPI 取值必须唯一定位。共享 `report_gate` 在服务 prepare 与渲染前执行，普通数值/绑定缺口沿用两轮修订与待核验部分交付，**hash 与归属错误不降级**。不新增模型审阅，不认证自由文本含义或业务口径选择。
4. `report_validation.py` / `perspectives.py`：证据有效性、币种和因果声明保留硬检查；视角编号只作覆盖追踪，缺失不阻断或自动认定业务未回答。
5. 未单独分配取数任务的综合视角可由报告章节显式引用已有有效证据回答，无需重复查库；已分配任务的视角仍要求关联任务证据。
6. 报告引用恢复由 `report_recovery.py` 持久化：缺关联先返回具体错误，允许**两轮修订**，第三次仍有缺口则保留已验证条目、将未解决条目转为逐节待核验草稿，`status=partial`。待核验项 hash 保存在服务恢复记录，**模型自填标记不能豁免证据检查**；图表/KPI 及正文正式结论不借用猜造引用。
7. 报告正常交付只调用**一次** `render`（原生会话由 `finish` 触发），脚本内完成输入、证据/数字、HTML 及 Markdown 非空检查并回传 validation；服务不另启动 verify 子进程，仍保留产物存在性与发布版本检查。
8. `fetch_service.finish/render_report/check_delivery_versions/budget_report`：正常及预算收尾统一证据规则，渲染前后和发送前查版本；**失效路径不发送旧报告**。
9. 预算到限不再调用 `partial_report.py` 拼接 findings 生成报告；`budget_report` 仅返回停止探索检查点，模型连续未生成可交付内容时保存证据与明确失败状态，**不发送文字拼接报告**。
10. `dw-report/scripts/{resolver,provenance,report_context,verify}.py` 及 render 模块：同次 HTML+MD；计算产物沿 `input_evidence_refs` 在 HTML 的 SQL 入口展示每条独立来源 SQL，**不重新执行 SQL**，图表仍读取指定 CSV；归属/hash/引用/结构/文件检查保留；离线归档复验不能冒充在线发布版本检查。
11. `trace_view.py` 提供会话分析的只读投影，插件面板展示实际材料、查询、检查、口径和发送状态；**展示失败不影响业务**。交付文案区分非权威探索查询和证据计算/复用，不把派生值声明为已发布指标。当前非分页游标事件流，前端 TS 仍手写。
12. 展示**只读**；页面不为补资料重新取数、召回、检查或运行模型。
13. 会话通知：`task_store` 成功提交并关闭事务连接后，由 `analysis/notify.py` 合并短时间通知，按工作空间和会话分发给知识引擎进程内的 SSE 订阅者；`useAnalysisWorkbench` 收到后合并刷新，只允许一个请求在途，连接正常时无周期轮询，断线每 6.5 秒兜底。

## 接口契约

- `analysis/report_contract.py`：证据引用与图表证据绑定。
- `analysis/report_numbers.py`：`numeric_facts` 核验与占位符填充。
- `analysis/report_validation.py` / `perspectives.py`：证据有效性/币种/因果硬检查与视角覆盖。
- `analysis/report_recovery.py`：引用恢复（两轮修订 + 待核验草稿）。
- `analysis/fetch_service.py`：`finish/render_report/check_delivery_versions/budget_report`。
- `analysis/trace_view.py` / `views.py`：只读追踪投影。
- `analysis/notify.py`：会话级分析更新通知。
- `service/analysis_session.py`：报告版本校验和可信发送确认；客户端 SDK 只实际发送文件及回传结果，分析账本由知识服务更新，不能由普通模型 payload 声称已发送。
- `skills/dw-report/scripts/*`：渲染、来源 SQL 展示、复验。

## 数据结构 / 状态机

- 报告状态：正常 `delivered` / `partial`（待核验草稿）/ 失败（保留证据）。
- 报告结构：`sections/summary/insights/actions` 用 `goal_ids` 关联综合与建议目标；`report_spec` 保存后刷新重建复用原 spec 但重新排除失效证据。
- 恢复记录：待核验项 hash、修订次数（末尾运行状态 + `report.recovery` 可追踪）。
- 插件订阅 `GET /v1/workspaces/{workspace_id}/analyses:events?session_id=...`。首次连接与重连收到 `sync`，后续 `invalidate` 携带工作空间、会话、分析 ID 和版本。插件通过 `GET /v1/workspaces/{workspace_id}/analyses?session_id=...` 读取详情。

## 与其它 spec 的关系

- 上游：S02 finish 触发渲染；S04 提供证据与计算引用。
- 下游：S14 前端展示只读追踪与工作台。
- 能力实现：S12 定义 `dw-report` 的 SKILL.md 契约。
