# 分析运行时（analysis/）

DataSwarm 完整分析的后端编排核心。规约见 `docs/specs/S_02`（编排）、`S_03`（取数）、`S_04`（证据/计算/验收）、`S_09`（报告/追踪）、`S_13`（上下文）。

## 模块构成

| 关注点 | 入口 |
|---|---|
| 会话执行与模型记账 | `session_runtime.py` 处理会话业务动作与插件派发；`../../service/analysis_session.py` 校验会话归属及处理预算、交付回调 |
| 主管插件 | `../../../extension/analysis_runtime/entry.py` 注册和释放会话 Rail，`prompts.py` 提供入口与身份提示 |
| 会话工具适配 | `../../client/analysis_rail.py` 注册工具、追加快照、捕获实际 usage 和发送文件；通过内部 HTTP 调用执行，不直接访问账本 |
| 原生动作 | `runtime_api.py` `handle`：按动作名执行账本动作；HTTP 路由和参数声明在 `../../service/v1/domains/analysis.py`（`/analyses…` 每个动作一个接口；宿主专属的 `analysis-sessions/{session_id}:action` 经 `../../service/analysis_session.py` 的 `handle`，只接受实例令牌） |
| 任务生命周期 | `fetch_service.py` `submit_plan/_plan_candidate/dispatch/prepare/step/_complete/finish` |
| 规划草案/参数前检 | `planning.py`、`planning_stage.py`、`effort.py` |
| 事务账本 | `task_store.py`（SQLite 短 `BEGIN IMMEDIATE` / MySQL 行锁；任务与 attempts 内嵌 `state_json`） |
| 预算/租约 | `budget_service.py`、`sql_accounting`（中立钩子） |
| 生命周期 | `lifecycle.py` `exploring→closing→delivered` |
| worker | `worker.py`、`plugin_worker.py`、`worker_materials.py`、`worker_grants.py`、`recovery.py`、`transient.py`、`behavior_policy.py` |
| 证据/计算 | `evidence.py`、`data_products.py`、`task_acceptance.py`、`result_tools.py`、`result_reader.py`、`compute_*.py`、`parent_compute.py`、`algorithm_tools.py` |
| 召回 | `recall.py`、`recall_scoring.py`、`rerank.py`、`context_pack.py`、`graph_expand.py`、`field_context.py`、`full_context.py`、`service.py` |
| Release 固定版本 | 账本状态 `release_id` 在 `fetch_service.start` 选定：只取会话的绑定（未绑定或没有会话时留空、按 Working Copy 活读，不回退 active；实例开启 `DATASWARM_REQUIRE_RELEASE` 时未绑定的启动被拒，见 [F44](../../../../docs/features/F_44_clear-active-and-unbound-live-consumption.md)）；`runtime_api.handle`、`session_runtime.py`、`service/analysis_session.py::handle` 在动作边界进入 `engine/release/context.py` 的固定上下文，元数据入口透明读 Release 内容（F_35）；固定版本图扩展不读 Working Copy 图，指标向量缓存作用域含 release_id（F_40） |
| 本体资料消费 | `graph_expand` 经 `semantic/workbench.entity_seeds` 扩展当前映射的表列；`service` 和 `fetch_service._public_context` 追加有界语义资料，`model_materials` 保留。视图不影响召回，手动关系不生成 join（S05/S07） |
| 报告/追踪 | `report_contract.py`、`report_numbers.py`、`report_validation.py`、`report_recovery.py`、`trace_view.py`、`views.py`、`notify.py` |

## 调用链

```
start → context（公共召回）
  → submit-plan（草案校验 + 原子提交；意图不可改）
  → dispatch（按依赖与并发上限发放 lease，默认并发 3）
  → 隔离 worker（系统插件持有原生子任务句柄；先完成先返回）
  → 指标编译 / LLM SQL → execute（guard → 协调 → 只读执行）
  → _complete（保存 CSV/evidence/results，query_succeeded）
  → complete_task（验收 + completion；查询成功≠任务完成）
  → finish（证据/报告门禁 → 渲染/发送）
```

## 本地铁律

1. **意图不可修改**；规划草案短事务比较 revision 后提交，不部分写入错误计划。
2. 只有未执行 `planned` 草案可同 `task_id` 修订；已执行历史不能原位改写重置预算。
3. 预算真相源是 `BudgetLimits` + 每状态 `limits/usage`；`reserve_query` 在编译/校验前原子预占 `query_attempts`。
4. 实际业务 SQL 按任务 `consume_sql` 原子限额（含失败/探查/采样）；单任务到限只停本任务，不截断整理。
5. closing 拒绝父 Agent 新增计划/派发、子 Agent 新增 SQL/探查；允许既有任务 inspect/reuse/compute/complete_task。
6. worker 不能花父 Agent 保留的模型额度；总预算内有交付预留。
7. 查询成功 ≠ 任务完成；多份 `results`；证据带 hash/质量/来源/版本；截断与 `unknown` 保留。
8. 计算读取完整 hash 校验 CSV；`compute_runner` 是 Python 层约束，**不是 OS 沙箱**；父 Agent 本地文件不自动注册证据。
9. 变化信息只追加末尾；状态快照带序号/观测时间，旧快照原位保留；历史发送后不改写（S13）。
10. 插件负责分析推理和对话，知识服务按租约执行动作、管理证据和预算。`worker_grants.py` 在事务内分配额度，`plugin_worker.py` 记录待确认动作，结果未知禁止重跑。无插件时不在服务端调用模型。模型票据和交付确认只接受实例令牌保护的 `/v1/workspaces/{workspace_id}/analysis-sessions/{session_id}:*` 会话操作，不接受模型可调用的 `/analyses…` 接口。

## 改哪里，验证哪里

| 改动 | 主要验证位置 |
|---|---|
| 入口能力选择、工具装配/暴露 | `tests/unit_tests/agentserver/test_data_entry_routing.py`、`tests/agents/swarm/test_swarm_assembly.py` |
| 规划草案、编译前检、幂等/租约、worker 隔离与并发 | `tests/unit_tests/dataagent/test_analysis_task_execution.py`、`test_analysis_query_sharing.py`、`test_analysis_review_findings.py` |
| 计算与流程边界、报告证据 | `test_analysis_runtime_regressions.py`、`test_analysis_task_execution.py`、`test_report_contract.py` |
| SQL 只读 AST/连接器 | `test_readonly_query_ast.py`、`tests/unit/channel/test_duckdb_warehouse.py` |
| 召回与知识/字段资料 | `tests/unit_tests/web/test_analysis_recall.py`、`test_analysis_shortcut.py`、`test_analysis_knowledge_flow.py`、`test_analysis_release_pin.py` |
| 报告与交付 | `tests/unit_tests/agentserver/test_dw_report_skill.py`、`tests/unit_tests/dataagent/test_report_contract.py` |
| 只读追踪 | 分析面板插件见 [适配指南](../../../adapters/jiuwenswarm/analysis_panel/AGENTS.md)，事件流见 `tests/unit_tests/dataagent/test_analysis_notify.py`；保留追踪脱敏和只读测试 |

验证使用隔离元库/业务 fixture，默认不调真实模型或 embedding；真实模型验收需实际环境、run ID 与证据。不要把历史"通过多少项"当作当前源码已验证。

## 文档同步

改调用链、默认预算、任务状态/证据格式、召回复用、worker 执行方式、报告交付或测试入口时，同步修订 `docs/specs/S_02`（及连带的 S03/S04/S09/S13）。`feat` 三连提交见 `docs/AGENTS.md`。
