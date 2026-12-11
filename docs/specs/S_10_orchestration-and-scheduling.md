# 编排与调度

> **状态：已废止（2026-12-03）。** 数据开发（任务、工作流、编排、调度、执行器、血缘）已经从产品中删除，本规约描述的能力不再存在，正文保留作为历史记录。
>
> 仍然保留的两部分：元库访问层（原来的 `db.py`）和启动接线（原来的 `bootstrap.py`）；原来由调度器顺带驱动的三个定时任务，现在由 `jobs.py` 驱动。

## 元信息

| 项 | 值 |
|---|---|
| 类型 | spec |
| 关联模块 | `dataswarm/knowledge/engine/common/{workflow_engine,node_graph,bootstrap,db,api,artifact,scheduler,seed_etl_tasks}.py`、`executors/{base,sql_executor,python_executor,stream_load_executor}.py` |
| 最近一次修订日期 | 2026-12-03 |
| 关联 feature | （暂无） |

## 范围 / 边界

本规约管：分层 DAG 工作流的定义/编排/执行、执行器（SQL/Python/Stream Load）、任务与实例的持久化状态、周期调度、ETL 种子任务、血缘与产物登记。

本规约不管：分析会话的隔离 worker（S02）、SQL 只读与授权（S03）、元库 schema 治理（S11）。

## 不变量

1. 编排核心是分层 DAG：`workflow_engine.py` 编排 → `executors/`（SQL/Python/Stream Load）执行 → `db.py` 管理 `dw_tasks/dw_task_runs/dw_task_instances/dw_workflows/dw_workflow_nodes` → `scheduler.py` 周期调度。
2. 启动顺序固定，勿颠倒：`bootstrap` → `ensure_system_schema(META_DB_REF)` → `recover_orphans()` → 起 `scheduler`。
3. `recover_orphans()` 在调度启动前回收遗留任务实例，避免重启后重复执行或悬挂。
4. 执行器统一实现 `executors/base.py` 契约；SQL 执行器走 S03 的只读/授权边界，Python 执行器走受控执行环境。
5. 节点依赖由 `node_graph.py` 表达；`lineage/` 记录血缘；`artifact.py` 登记产物。
6. `seed_etl_tasks.py` / `seed_orchestration_demo.py` 只用于初始化/演示数据，不是运行时必经路径。

## 接口契约

- `workflow_engine.py`：工作流定义解析、分层 DAG 编排、节点派发与状态推进。
- `executors/base.py`：执行器统一契约；`sql_executor.py` / `python_executor.py` / `stream_load_executor.py` 分别承接 SQL、Python、流式载入。
- `db.py`：`dw_tasks`（任务定义）、`dw_task_runs`（运行）、`dw_task_instances`（实例）、`dw_workflows`（工作流）、`dw_workflow_nodes`（节点）的持久化与状态管理。
- `scheduler.py`：周期调度；也承接 S08 的向量/图副作用任务按工作空间调度、失败持久重试。
- `api.py`：编排 HTTP/RPC 入口。
- `bootstrap.py`：编排初始化。
- `artifact.py` / `lineage/` / `node_graph.py`：产物登记、血缘、节点图。

## 数据结构 / 状态机

- 工作流：`dw_workflows`（定义）→ `dw_workflow_nodes`（节点与依赖）。
- 任务：`dw_tasks`（定义）→ `dw_task_runs`（一次运行）→ `dw_task_instances`（节点实例）。
- 实例状态：待调度 → 运行中 → 成功/失败/跳过；`recover_orphans()` 回收重启遗留实例。
- 调度：周期任务由 `scheduler.py` 触发，产生新的 `dw_task_runs`。

## 与其它 spec 的关系

- 上游：S11 定义 `dw_*` 表与双方言 DDL。
- 下游：S03 SQL 执行器的只读/授权；S02 复用调度能力承接副作用任务。
- 关联：S08 副作用任务由 `scheduler.py` 调度。
