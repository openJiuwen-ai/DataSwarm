# 分析运行时与任务编排

## 元信息

| 项 | 值 |
|---|---|
| 类型 | spec |
| 关联模块 | `dataswarm/knowledge/engine/analysis/{runtime_api,api,contracts,fetch_service,task_store,planning,planning_stage,effort,lifecycle,worker_batch,recovery,transient,worker_dialogue,behavior_policy,execute}.py`、`jiuwenswarm/agents/harness/common/rails/{analysis_runtime_rail,analysis_task_tool}.py` |
| 最近一次修订日期 | 2026-12-08 |
| 关联 feature | （暂无） |

## 范围 / 边界

本规约管：分析会话的原子动作（`start/context/submit-plan/dispatch/fetch-prepare/fetch-step/fetch-run/read-results/status/finish`）、规划草案的构造与原子提交、任务状态机、预算/租约/attempt 记账、`exploring→closing→delivered` 生命周期、隔离 worker 的有界并发与续跑、父子交接与 worker 持久化追加对话。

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
11. worker 对话持久化追加（`task.worker_dialogue`），历史消息与旧预算快照不改写；稳定 system 契约不随阶段改变。
12. 有效 assistant 回复与稳定 `attempt_id` 原子登记；动作执行前登记 `executing`，已确认完成的 attempt 在续跑时恢复反馈，不重跑 SQL/计算。
13. 写入受 lease 及 worker 执行身份约束；300 秒无进展的租约在 `dispatch/fetch-run` 时回收并轮换，过期返回不能提交产物。
14. 任务因数据地图（语义快照）更新而终止时，流程给出固定的下一步指引：先收取在途任务，再结束当前分析，改用取数技能完成剩余问题。指标撤销类的终止不给出这条指引。

## 接口契约

- 进程边界：本阶段为减少基座 patch，分析编排、worker 批次、预算及报告状态统一归知识服务。基座 rail 只绑定可信会话/空间、注册工具、传递真实模型 usage、追加状态快照及发送文件；通过本机令牌保护的 `/internal/analysis/session` 调用知识服务，不在 AgentServer 创建分析 worker 或直接读写分析元库。服务不可用时明确失败，不回落本地执行。
- 内部会话协议：每次携带 `session_id/workspace_id/analysis_id`，服务端按持久 owner 校验；模型不能提交预算结算和交付确认。任务运行管理器按空间/会话复用，rail 重建不丢在途批次；服务重启后按原账本和租约恢复，不重置预算。

- 会话 rail：`dataswarm/knowledge/client/analysis_rail.py` 的 `AnalysisRuntimeRail`——技能加载后暴露工具，绑定会话/空间和工具窗口，捕获模型 usage、追加状态快照并发送报告；基座同名文件仅导入适配。分析结束后，rail 不再拦截 Agent 自己发起的取数命令和发送文件；分析进行中的限制保持，分析状态查不到时保持拦截。`engine/analysis/session_runtime.py` 接管自动推进及 worker 批次；`service/analysis_session.py` 接管预算准入/结算、归属和交付确认。
- 原生 HTTP：`runtime_api.py` 的 `handle`；`api.py` 路由。原生动作集为 `start/context/submit-plan/dispatch/fetch-prepare/fetch-step/fetch-run/read-results/status/finish`。
- 任务服务：`fetch_service.py` 的 `submit_plan/_plan_candidate/dispatch/prepare/step/_complete/finish`——规划提交、执行准入、结果与最终覆盖共用权威状态。
- 规划：`planning.py` 的 `metric_parameters`、`PlanValidationError`——发布指标参数错误退回草案，不混成 SQL 修复、不先消耗执行轮次。
- 账本：`task_store.py`——SQLite 短 `BEGIN IMMEDIATE` / MySQL 会话行锁；任务与 attempts 内嵌 `state_json`，不是独立 `dw_analysis_tasks` 表。
- 预算：`budget_service.py`——租约与 deadline、原子预留、幂等 attempt、实际 usage 结算；失败记账，未知 usage 保留预估。
- 档位：`effort.py`——quick/standard/deep 的预算 policy（`effort-v5`）与行为版本（`effort-behavior-v1`）在启动时快照，历史分析不改额度。
- 首轮综合门禁：`planning_stage.py` + `review-core`——校验必要任务集合、有效 core 证据与必要缺口；无缺口且核心成果满足后 `planning_stage=supplementary`。
- 执行器：`worker_batch.py` 持有 future 与线程池；`worker_dialogue.py` 持久化追加对话；`recovery.py`/`transient.py` 处理权限/撤销/只读/配置/预算停止与局部反馈。

## 数据结构 / 状态机

- 分析状态：`exploring → closing → delivered`（持久化于 `lifecycle.py`）。
- 任务状态：`planned`（可修订草案）→ 执行中（lease/attempt）→ `completed/partial/interrupted`；`exploration_stopped` 为单任务 SQL 到限标记。
- `BudgetLimits` + 每状态 `limits/usage`：预算真相源；`usage.sql` 全局累计审计但不用于截断所有任务。
- `task.worker_dialogue`：worker 持久化追加对话，保存于分析 `state_json`，无新增 DDL。
- `pending_task_ids`：在途/待收取任务集合。
- `CoreReview(task_ids, answer)`：首轮必要任务返回后的父侧核心回答。

## 已知边界 / 遗留

1. R14 尚未整体实现，目标/视角双结构（`goals/perspectives`）保留；已支持可选入口理由、渐进规划、按需出图、保留推理配置、业务任务交接、子 Agent 自主多次查询与显式完成。
2. 多查询逻辑任务已具备 query→多证据、完成与查询成功分离、部分成功保留；**跨源查询仍未支持**，任务需选定一个源，最终执行请求仍必须显式携带 `source_id`。主 Agent 本地计算尚不自动登记新证据。真实模型自主规划质量仍需实际环境验收。
3. worker 的 SDK 超时受 90 秒及剩余交付预算约束；模型错误分类后，可恢复错误仅在当前任务内**重试一次**；仍失败转 `interrupted` 并释放槽位，可续跑原任务，预算和证据保留。300 秒无进展的租约在 `dispatch/fetch-run` 时回收并轮换；**没有独立常驻看门狗或强制终止远端 SQL 的能力**。
4. agent-core 专用子 Agent provider、任务分表、前端类型自动生成、全部真实模型分支验收，不能仅因原方案提到就算已交付。
5. 当前源码可能包含未提交演进；执行策略看 rail/worker/prepare，运行进程是否加载看部署/日志，分别核验。
6. 数据地图更新后，进行中的任务仍然会被终止，现在只保证 Agent 能按指引继续完成。授权检查仍可能把内部异常统一转成权限错误，真实原因不进日志。详见 [B_02](../bugfix/B_02_analysis-worker-source-id-and-qualified-table-names.md)。

## 与其它 spec 的关系

- 上游：S01 决定是否进入完整分析。
- 下游：S03 执行 SQL；S04 证据/计算/验收；S07 召回供给材料；S09 报告与追踪。
- 横切：S13 约束状态快照与对话追加（只追加末尾、历史不改写）。
