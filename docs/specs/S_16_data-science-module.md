# 数据科学模块（ml）边界与契约

## 元信息

| 项 | 值 |
|---|---|
| 类型 | spec |
| 关联模块 | `jiuwenswarm/channels/web/dataagent/ml/`、`jiuwenswarm/resources/agent/workspace/skills/{_ds_common,ds-*,ml-knowledge}`、`deploy/schema/ddl/dw_ml_*`、前端 `features/ds` |
| 最近一次修订日期 | 2026-12-23 |
| 关联设计 | [数据科学模块整体设计](../designs/data-science-module.md) |
| 关联 feature | [F_01_data-science-module.md](../features/F_01_data-science-module.md) |

## 范围 / 边界

本规约管数据准备、训练、离线评估、自主探索和报告的跨层边界：对外入口、资产引用、探索状态、报告事实与副作用，以及技能和产物的运行位置。分包与扩展指南见 [ml README](../../jiuwenswarm/channels/web/dataagent/ml/README.md)。通用取数安全、元库方言、产品技能通用规约分别由 S03、S11、S12 维护。

## 不变量

1. **职责分离**：Agent 提供假设、方案与解读；服务校验、执行、裁决、持久化，模型叙述不能替代台账事实。已落台账的资产和执行记录通过版本、ID 或产物引用追溯，不要求所有入口经过同一条线性流水线。
2. **显式确认**：探索草稿经确认后才可推进；装配、变换、特征同步和受保护的删除操作由服务检查确认参数。是否需要确认按动作契约判定，不把所有写操作概括为两阶段协议。
3. **存储**：25 张 `dw_ml_*` 元数据表由 `deploy/schema/ddl/` 维护，SQLite 和 MySQL 双方言。整表读取使用 `limit=None`，不设隐藏行数硬顶；目录源 `DROP TABLE IF EXISTS <未登记表>` 为无操作（S03）。
4. **运行位置**：`JIUWENSWARM_DATA_DIR` 优先，默认 `~/.dataswarm`。服务端通过 `get_user_workspace_dir()` 取工作区；技能使用 `_ds_common/scripts/ds_paths.py`，不硬编码 `~/.jiuwenswarm`。特征、数据集、训练、探索等产物在数据根的 `ml/` 下；`train_backend.yaml` 和 `opencode_explore.yaml` 首次启动幂等复制到数据根的 `config/`，不覆盖已有文件。
5. **技能**：`_ds_common`、16 个 `ds-*`（含 `ds-report`）及 `ml-knowledge` 纳入默认安装与同步。进模型上下文的脚本输出记 `stdout_trace` 体量，打点写 stderr，不进入正文。

## 接口契约

- **HTTP**：`/api/dataagent/ml/*` 经 `dataagent/api.py` 转到 `ml/controller.py`，支持 GET / POST / DELETE。资源包含样本检查、特征集、数据集、数据准备运行、算法包、训练任务与运行、模型、离线评估、流水线和探索会话。
- **CLI / Web / 技能**：`dwcli ml <action>` 的 `ROUTES["ml"]` 合并手写路由和 `ml/contract_routes.json`（冲突报错，JSON 随包分发）。已纳管的探索接口从 `ml/contract.py` 生成 CLI、技能及前端契约，非探索动作不能假定都由此生成。管理面由 `App.tsx` 的 `data-prep` 入口挂载 `features/ds/DsApp`；技能通过共享服务契约操作，不按角色另设数据真相源。

## 数据结构 / 状态机

| 边界 | 契约 |
|---|---|
| 数据准备与训练资产 | 特征定义和特征集版本、准备运行与数据集版本；训练 job / instance / run 分开记录任务、执行与结果，模型和离线评估通过已声明的资产引用关联。具体字段以 DDL 和公开契约为准。 |
| 探索会话 | 会话持有目标、预算、冠军与计数。`draft` 经确认进入 `running`；结束状态包括 `finished`、`stopped`、`failed`。是否可续跑由状态、停止原因和设置共同决定，不能仅凭状态枚举推断。 |
| 轮次与试验 | 异步轮次记录 `queued` / `running` / `finished` / `failed`；试验独立记录执行证据、血缘及 `verdict`。外部执行的占位和结算瞬态不是已完成试验。对外枚举与内部瞬态见 `ml/core/types.py`，结算与恢复见 `ml/services/round.py`。 |
| E-Graph | `round_plan` 用于轮计划，`arm_ledger` 是方向账本，`parent_plan` 承载父节点约束。Agent 选候选方向和提案，服务校验父节点与裁决；被采纳与刷新全局冠军并非同义。 |

## 探索报告契约

- `ml/report/facts.py` 从会话和试验台账导出事实；`ml/report/runner.py` 经子进程调用 `ds-report/scripts/ds_report.py`，不导入技能目录。事实包和归因字段见 `ds-report/schemas/`。HTML 和 Markdown 的归因共享事实，缺少指纹匹配的缓存时使用确定性规则。
- 指标迭代曲线、增益瀑布、E-Graph 的 `lane.path` 与 Markdown 最优演进路径使用一致的有序主链。带血缘时沿冠军父链回溯；扁平旧会话兼容逐轮最优采纳点，保留冠军。服务导出与技能本地推导应保持同口径，不由浏览器另选节点。
- `GET /api/dataagent/ml/explore-studies/{id}/report-data`（`dwcli ml explore-report-data --id <id>`）仅导出事实，不写报告或推进切片。`GET .../{id}/report?format=html` 返回 HTML 预览，不落盘也不推进切片。
- 默认 `GET .../{id}/report`（`dwcli ml explore-report --id <id>`）生成 Markdown/HTML、返回路径和正文并更新 `report_path`，**不推进 `report_generated_at`**。生成分支显式传 `advance_scope=true` 才推进切片；`format=html` 优先匹配预览分支。这两个查询参数是 HTTP 接口参数，不是当前 CLI 选项。增量为零不清空全会话统计与归因。

## 与其它 spec 的关系

- S03：源数据访问和 DuckDB 读取语义。S11：元库 schema。S12：产品技能通用规范。S15：构建与归档。
- S10：共享编排与调度。S13：适用的模型上下文与前缀缓存约束。S14：Web 分析工作台的相邻边界。
- S09 管数仓分析报告；本规约管自主探索报告。两条链路不互相替代。
