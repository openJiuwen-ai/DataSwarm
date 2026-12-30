# 分析运行时与任务编排

## 元信息

| 项 | 值 |
|---|---|
| 类型 | spec |
| 关联模块 | `dataswarm/knowledge/engine/analysis/{runtime_api,contracts,fetch_service,task_store,planning,planning_stage,effort,lifecycle,worker_grants,recovery,transient,worker_materials,plugin_worker,behavior_policy,execute}.py`、`dataswarm/knowledge/engine/release/context.py`、`dataswarm/knowledge/service/v1/domains/analysis.py`、`dataswarm/extension/{analysis_runtime,analysis_worker}/`、`dataswarm/knowledge/client/{analysis_rail,analysis_task_tool}.py` |
| 最近一次修订日期 | 2026-12-25 |
| 关联 feature | [F_02](../features/F_02_analysis-session-in-knowledge-service.md)、[F_10](../features/F_10_analysis-worker-extension.md)、[F_11](../features/F_11_analysis-host-dialogue.md)、[F_13](../features/F_13_backend-system-extensions.md)、[F_35](../features/F_35_analysis-chain-release-pin.md) |

## 范围 / 边界

本规约管：分析会话的原子动作（`start/context/submit-plan/dispatch/fetch-prepare/fetch-step/fetch-run/read-results/status/finish`）、规划草案的构造与原子提交、任务状态机、预算/租约/attempt 记账、`exploring→closing→delivered` 生命周期、隔离 worker 的有界并发与续跑、父子交接与原生子 Agent 的追加对话。

本规约不管：SQL 编译执行与只读安全（S03）、证据/计算/验收（S04）、召回算法（S07）、报告渲染（S09）。

## 不变量

1. **意图不可修改**：首次 `submit-plan` 成功后 `intent` 固定；后续可省略或重传相同值。
2. 规划先构造 candidate 并校验，短事务内比较 revision 再提交；不能部分写入错误计划或覆盖并发账本。
3. 只有未执行、无结果/轮次/执行标记/活动预留的 `planned` 草案可同 `task_id` 修订；已执行历史不能原位改写以重置预算。
4. 预算真相源是 `BudgetLimits` 与每次状态的 `limits/usage`；`budget_service.reserve_query` 在业务查询提案通过结构检查、进入 SQL 校验/指标编译前原子预占 `query_attempts`，拒绝/失败后的修改重新提交计次，同 attempt 重放不计次。
5. 实际业务 SQL 上限按任务在物理执行前 `consume_sql` 原子检查（含失败重试、probe、join 采样）；`list/describe` 结构读取计 `schema_sql`；共享查询只计实际执行者，缓存命中不增加物理 SQL。
6. 单任务到限置 `exploration_stopped`，只停本任务新增 SQL，允许已有证据读取/计算/完成；其他任务继续。
7. `lifecycle` 维护全局 `exploring→closing→delivered`；closing 统一拒绝父 Agent 新增计划/派发与子 Agent 新增 SQL/探查，允许既有活动任务 inspect/reuse/compute/complete_task。
8. 完成状态与停止原因独立：证据足够可 `completed`，缺必要内容才 `partial`；探索到限不截断整理。
9. 会话执行器默认并发 3；先完成先返回，`pending_task_ids` 表示在途/待收取；closing 收齐当前批次在途结果后再交父 Agent 综合，空等待不占模型轮次。
10. worker 不能花掉父 Agent 保留的模型额度；总预算内有交付预留，不能另领额度。
11. 原生子 Agent 持有对话，插件在宿主组装稳定提示与增量反馈。知识服务只维护业务状态、证据及材料变化摘要。
12. 服务在执行前原子登记 `pending_action` 和稳定的 `attempt_id`。续跑复用已确认的业务结果，结果不明时阻止重放。
13. 写入受 lease 及 worker 执行身份约束；300 秒无进展的租约在 `dispatch/fetch-run` 时回收并轮换，过期返回不能提交产物。
14. 任务因数据地图（语义快照）更新而终止时，流程给出固定的下一步指引：先收取在途任务，再结束当前分析，改用取数技能完成剩余问题。指标撤销类的终止不给出这条指引。
15. **分析固定 Release**：分析实例 `start` 把 `release_id` 写入账本（会话已固定则拷贝会话 pin；未绑定 open 会话按 active 一次性补绑；无会话任务选定 active 一次；工作空间没有任何 Release 时为空，退回 Working Copy 活读）。每个动作（含 worker 步、恢复与报告刷新）都按账本 pin 进入固定版本上下文；Release 失效或不存在的动作在数据面之前拒绝，不静默迁移到新 active；固定版本内语义读取来自 Release 内容，物理快照/画像/维值与数据源启用状态保持活读。

## 接口契约

- 知识服务持有任务、证据、全局预算与报告。`dataswarm-start` 从 `dataswarm/extension/analysis_worker/` 首次预置取数插件，尊重已有版本和后续卸载。缺少插件时可保存有效计划，返回 `analysis_worker_unavailable`，保留任务和证据。恢复插件后用 `dispatch` 派发计划或用 `fetch-run` 续跑中断任务。公开 HTTP 的 `fetch-run` 不发起推理。安装并启用 `dataswarm.analysis.worker` 后，系统插件在主管 `analysis_task` 事件内注册和启动原生 SubAgent，分别等待，按最先完成的一组交回结果。任务派发与领取额度在同一事务内完成，服务不再为同一租约启动本地 worker。AgentServer 只通过本机令牌保护的 `/v1/workspaces/{workspace_id}/analysis-sessions/{session_id}:<动作>` 与 `/v1/workspaces/{workspace_id}/analyses/{analysis_id}:<动作>` 提交业务动作和结算，服务不可用时明确失败。
- 插件任务在派发时分配调用次数和 token 额度，未结算的额度从可用余额中扣除，实际用量在 `worker-results` 确认时计入。子 Agent 在本地逐次检查额度和截止时间，缺失用量保留估算，最后一次调用只允许完成或声明无法执行。取数插件 1.2.0 使用主管提供的 `worker_scope` 绑定当前事件，随包携带取数动作 schema。主管仍沿用原模型票据。插件批次仅支持同一会话运行期间收取，进程中断恢复不在此模式的保证范围内。
- 内部会话协议：每次携带 `session_id/workspace_id/analysis_id`，服务端按持久 owner 校验；模型不能提交预算结算和交付确认。插件批次句柄仅在当前会话运行期间有效。服务重启沿用原账本和租约，不重置预算。宿主 `begin` 创建/读取产品会话并按工作空间 active Release 绑定；shell 环境补丁按会话绑定向子进程注入 `DATASWARM_RELEASE_ID`（见 S19/F_35）。

- 会话 rail：`dataswarm/knowledge/client/analysis_rail.py` 的 `AnalysisRuntimeRail`——技能加载后暴露工具，绑定会话/空间和工具窗口，捕获模型 usage、追加状态快照并发送报告；插件调用公开的 DeepAgent Rail 接口，不再依赖基座转发文件。分析结束后，rail 不再拦截 Agent 自己发起的取数命令和发送文件；分析进行中的限制保持，分析状态查不到时保持拦截。`engine/analysis/session_runtime.py` 处理计划和授权派发，插件维护批次；`service/analysis_session.py` 接管预算准入/结算、归属和交付确认；对外接口为 `/v1/workspaces/{workspace_id}/analyses` 与 `/v1/workspaces/{workspace_id}/analysis-sessions/{session_id}:<动作>`（见 S17）。
- 原生 HTTP：`service/v1/domains/analysis.py` 的 `/v1` 路由对接既有动作集，原生动作集为 `start/context/submit-plan/dispatch/fetch-prepare/fetch-step/fetch-run/read-results/status/finish`。
- 任务服务：`fetch_service.py` 的 `submit_plan/_plan_candidate/dispatch/prepare/step/_complete/finish`——规划提交、执行准入、结果与最终覆盖共用权威状态。
- 规划：`planning.py` 的 `metric_parameters`、`PlanValidationError`——发布指标参数错误退回草案，不混成 SQL 修复、不先消耗执行轮次。
- 账本：`task_store.py`——SQLite 短 `BEGIN IMMEDIATE` / MySQL 会话行锁；任务与 attempts 内嵌 `state_json`，不是独立 `dw_analysis_tasks` 表。
- 预算：`budget_service.py`——租约与 deadline、原子预留、幂等 attempt、实际 usage 结算；失败记账，未知 usage 保留预估。
- 档位：`effort.py`——quick/standard/deep 的预算 policy（`effort-v5`）与行为版本（`effort-behavior-v1`）在启动时快照，历史分析不改额度。
- 首轮综合门禁：`planning_stage.py` + `review-core`——校验必要任务集合、有效 core 证据与必要缺口；无缺口且核心成果满足后 `planning_stage=supplementary`。
- `dataswarm/extension/analysis_worker/batch.py` 持有原生子任务句柄，`worker_context.py` 负责首包和增量反馈。服务的 `plugin_worker.py` 负责业务动作和授权校验，`worker_materials.py` 计算材料差异。

## 数据结构 / 状态机

- 分析状态：`exploring → closing → delivered`（持久化于 `lifecycle.py`）；状态内 `release_id` 为创建时固定的语义版本编号（空串表示未固定，走 Working Copy 活读）。
- 任务状态：`planned`（可修订草案）→ 执行中（lease/attempt）→ `completed/partial/interrupted`；`exploration_stopped` 为单任务 SQL 到限标记。
- `BudgetLimits` + 每状态 `limits/usage`：预算真相源；`usage.sql` 全局累计审计但不用于截断所有任务。
- `task.pending_action` 记录待确认动作。任务额度记录中的 `cursor` 仅保存投影摘要，结算后释放。旧分析可读取遗留的待确认动作，不再写入角色消息。
- `pending_task_ids`：在途/待收取任务集合。
- `CoreReview(task_ids, answer)`：首轮必要任务返回后的父侧核心回答。

## 已知边界 / 遗留

1. R14 尚未整体实现，目标/视角双结构（`goals/perspectives`）保留；已支持可选入口理由、渐进规划、按需出图、保留推理配置、业务任务交接、子 Agent 自主多次查询与显式完成。
2. 多查询逻辑任务已具备 query→多证据、完成与查询成功分离、部分成功保留；任务可逐次访问不同授权源，业务 SQL 动作必须显式携带 `source_id`。主 Agent 本地计算尚不自动登记新证据。真实模型自主规划质量仍需实际环境验收。
3. 原生子 Agent 由宿主管理模型调用。未完成任务在未耗尽额度时可转为 `interrupted`，保留证据与累计用量。执行者失联时按租约回收，未知用量按已发额度结算。无独立常驻看门狗或强制终止远端 SQL 的能力。
4. agent-core 专用子 Agent provider、任务分表、前端类型自动生成、全部真实模型分支验收，不能仅因原方案提到就算已交付。
5. 当前源码可能包含未提交演进；执行策略看 rail/worker/prepare，运行进程是否加载看部署/日志，分别核验。
6. 数据地图更新后，进行中的任务仍然会被终止，现在只保证 Agent 能按指引继续完成。授权检查仍可能把内部异常统一转成权限错误，真实原因不进日志。详见 [B_02](../bugfix/B_02_analysis-worker-source-id-and-qualified-table-names.md)。

## 与其它 spec 的关系

- 上游：S01 决定是否进入完整分析。
- 下游：S03 执行 SQL；S04 证据/计算/验收；S07 召回供给材料；S09 报告与追踪。
- 横切：S13 约束状态快照与对话追加（只追加末尾、历史不改写）。
