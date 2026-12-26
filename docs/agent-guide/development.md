# 开发与运行

当前执行 [V6 自研源码与 patch MR 工作流](patch-only-development.md)。源码、技能和文档通过普通 MR；归档仅修改 patch。
开源检出执行 `python scripts/dataswarm/fork/setup_dev.py`，在根目录恢复被忽略的两个基座目录并安装依赖；直接开发当前产品源码。`dev_workspace.py status/snapshot` 检查和保存基座修改，`build/` 仅用于 CI、构建与复现。

读取时机：修改代码、启动服务、执行测试、schema或skill调整。只读方案讨论不必加载命令清单。

## 项目结构

技术栈：
- **后端** Python ≥ 3.11（<3.14），发布包名 `dataswarm`；基座代码在 `jiuwenswarm/`，DataSwarm 自研代码在 `dataswarm/`
- **前端** TypeScript + Vite + React + Tailwind + ECharts + CodeMirror + @xyflow/react
- **元数据库** MySQL（目标态，生产/演示）+ SQLite（本地/单测）双方言；doris 方言已退役（2026-10-24）
- **SQL 解析** sqlglot（只读校验、方言处理、指标编译）

数据流与关键子系统：

- **分析主流程** `dataswarm/knowledge/engine/analysis/`：原问题登记 → 公共语义 → 首次意图与计划原子提交（意图不可修改）→ 渐进规划 → 隔离worker（默认3并行，按依赖及共享预算；一批返回先解释再继续）→ 查询/现有算法/自定义计算 → CSV证据及findings → 报告与追踪。主Agent不构建SQL；可选任务显式继续。预算/租约/attempt由`budget_service/task_store`管理；同SQL读取由`query_coordinator/query_store`共享，公共输出由`data_products`绑定；`algorithm_tools`复用data-insight算法。主管入口为 `dataswarm/extension/analysis_runtime/entry.py`，Rail 实现在 `dataswarm/knowledge/client/analysis_rail.py`。
- **分析强度** `analysis/effort.py`集中配置quick/standard/deep；用户选择经chat.send分析强度保存到会话，新分析快照生效。effort-v5的standard默认1200秒/3任务/每子任务20次实际SQL/64全局模型请求/300万全局token/每任务32动作轮次；quick为600秒/2任务/每任务8次SQL/32全局模型请求/120万token/16动作轮次；deep为1800秒/5任务/每任务32次SQL/100全局模型请求/600万token/48动作轮次。query_attempts继续统计，默认无独立全局提案上限；实际sql在任务内原子限额，全局仅汇总，单任务到限不截断其他任务。完成声明不吃动作额度，历史分析保留原预算范围。目标来源与scope区分必要工作及额外探索，current_answer保存批间解释；修改后验证并发准入、交付预留、探索不阻塞必要覆盖、模型不能覆盖会话档位。
- **全局收尾** `analysis/lifecycle.py`持久化exploring→closing→delivered；closing统一拒绝父Agent重规划/派发与子Agent新增SQL/探查，允许既有活动任务inspect/reuse/compute/complete_task。acceptance为业务完成条件，followup_questions为任务外候选。验证预算停止后成果不丢失、父子都不能重启探索、计算后仍能正常完成及生成报告。
- **并发结果返回** `dataswarm/extension/analysis_worker/batch.py` 持有在途原生子 Agent 句柄，业务任务先完成先返回；会话fetch-run收取结果，不重复启动。finish先令在途任务收尾并收集成果。回归覆盖快慢任务不互相阻塞、3并发、无重复启动及交付不丢结果。
- **通用计算**：data-insight的table_ops组合任意列的聚合、排序、TOPN、累计和表达式，保留六种统计与自定义Python；worker用compute，父Agent用compute-results登记独立computations证据，不重开任务。验证列名变化、空值/零分母、完整分母、步骤顺序、多输出、同attempt重放及失效传播。SQL选适度聚合，避免冗长脆弱查询；方法指引只维护在data-insight/SKILL.md。
- **任务脚本验收** `analysis/task_acceptance.py`在complete_task处理父任务required_outputs与子任务deliverable_bindings，只执行声明式结果性质核验；失败返回partial和needs_parent_decision，不自动补查。父Agent拥有新增探索业务方向的决策权，子任务保持当前问题内的多SQL和算法自主。验收通过不证明解释或字段角色语义正确。
- **首轮综合门禁** `analysis/planning_stage.py`与review-core动作区分核心回答和补充探索。验证必要任务已返回、有效引用和具体缺口，current_answer不能代替回执；探索规划/可选派发都检查回执。fills_gap只补回执中的必要缺口，补齐须重新综合；closing仍禁止继续规划。
- **Schema 真相源** `deploy/schema/ddl/`：每张表两份 DDL（`.ddl.sqlite.sql` + `.ddl.mysql.sql`），启动经 `ensure_system_schema` 幂等建表
- **巡检/修复**：巡检同步执行（禁止 background）；结果落库服务端层 `dataswarm/knowledge/engine/governance/inspection_service.py` → findings/runs/fixes 落 `dw_inspection_*` 表
- **前端**：`frontend/src/` 下 `features/`（chatTimeline 会话、governance 治理、datasource/metricsV2/semanticBrowser 数据资产）、`components/`（ArtifactsPanel/CronPanel/ConfigPanel）、`stores/`（chatStore/toolResultLifecycle）、`services/`（streamDeltaBatcher）。会话分析依据面板见 `dataswarm/adapters/jiuwenswarm/analysis_panel/`。
- **元数据库**：MySQL（目标态）+ SQLite（本地/单测），`metadata_db_ref` 连接串从 config 读不写死；Doris 仅作业务库连接器（元库 doris 方言已退役）。演示数据源 Olist

引擎启动顺序（`dataswarm/knowledge/service/bootstrap.py`）：读取引擎配置 → 校验工作空间配置 → 逐个工作空间建表并清理已退役的表 → 启动后台定时循环（`dataswarm/knowledge/engine/jobs.py`）。

## 开发命令

在当前任务选择的贡献分支、仓库根目录执行 `python scripts/dataswarm/fork/setup_dev.py`。
它只准备依赖和基座，不配置 remote、切分支、提交或推送。可直接 `uv run pytest`
运行相关测试；Python 做增量 lint/类型检查。运行入口为 `uv run dataswarm-start`，
数据目录、实例和端口以本机配置为准。独立引擎的启停命令见 scripts/dev/start-knowledge-engine.sh。

同步代码时核对本次目标及在途修改，按所选分支策略 merge/rebase，不固定 pull 来源。
归档、基线升级和发布见 [双路径开发](patch-only-development.md)；恢复与打包入口不依赖开发分支名称。

### 前端
- 安装：`cd jiuwenswarm/channels/web/frontend && npm install`
- 开发：`npm run dev`（Vite dev server）
- 构建（**改前端后必须 build 才生效，浏览器看 dist**）：`npm run build`（= `tsc && vite build`）
- Lint：`npm run lint`（eslint，`--max-warnings 0`）
- 单元测试（按模块）：`npm run test:code-turn-diff-binding` / `test:governance-session-store` / …（见 package.json 的 `test:*` 脚本）

## 按需规则

- 编码规范（Python + 前端）：`.claude/rules/code-standards.md`
- AI 编码行为准则：`.claude/rules/ai-coding-principles.md`
- Git 工作流：`.claude/rules/git-workflow.md`
- 数仓工程约定（Doris 陷阱 / schema 双方言 / skill 双目录）：`.claude/rules/dw-engineering.md`

[返回开工入口](../../AGENTS.md)。命令执行前核对当前分支、配置、授权与工作区；不把本指南里的命令当作自动执行授权。

分析运行时约定：等待worker由执行器处理，空等待不占父模型轮次；最近工具反馈保留完成状态、pending集合和业务总结。预算收尾按实际目标与有效结论确定完成度，不自动降partial；最终completion优先于历史findings。required_outputs支持unique.fields复合键；绑定错误只修complete_task，不新增查询，证据与业务性质失败仍保留。产品预算policy为effort-v5，新分析生效，历史快照不变。

分析预算只控制探索：到限进入closing，禁止新增任务与SQL；已有证据整理和正常报告复用外层对话超时，不另设报告额度，实际usage继续记录。预算停止不能自动改为文字拼接报告；整理失败要明确报告未生成并保留证据。

评测默认通过 WS/HTTP 接口运行，审计归档报告与数据证据；不使用 Browser Skill 或浏览器自动化。仅在用户明确要求页面验证时单独执行浏览器检查。
