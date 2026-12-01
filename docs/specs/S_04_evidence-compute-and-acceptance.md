# 证据、计算与验收

## 元信息

| 项 | 值 |
|---|---|
| 类型 | spec |
| 关联模块 | `jiuwenswarm/channels/web/dataagent/analysis/{evidence,data_products,algorithm_tools,compute_helpers,compute_runner,parent_compute,task_acceptance,result_tools,result_reader,task_citations}.py`、`jiuwenswarm/resources/agent/workspace/skills/data-insight` |
| 最近一次修订日期 | 2026-12-01 |
| 关联 feature | （暂无） |

## 范围 / 边界

本规约管：证据登记与归属、公共数据产物的生产/消费绑定、`data-insight` 计算与自定义 Python、`required_outputs`/`deliverable_bindings` 声明式验收、跨任务复用与血缘、输入失效传播。

本规约不管：SQL 执行与只读（S03）、任务编排与预算（S02）、报告文案（S09）、召回（S07）。

## 不变量

1. **查询成功 ≠ 任务完成**：`_complete` 保存每次查询的独立 CSV、`evidence_id` 与 `task.results`，返回 `query_succeeded` 并继续运行；`_complete_task` 校验本任务证据引用后才记录 `completion`。
2. 一个任务可保存多份 `results`；`result` 仅为末次产物摘要；部分成功保留，未完整完成不能满足依赖。
3. 每份证据带 hash、质量、来源、语义/指标版本；截断与 `unknown` 须保留，不能把执行成功等同业务正确。
4. `data_products`：`submit-plan` 声明产物，`TaskBrief.required_inputs` 指定产物版本，服务生成普通 `depends_on`；`complete_task.output_bindings` 绑定指定证据且生产任务**完整完成**后才允许派发消费者。
5. 公共生产者 `partial`、缺输出、或合同要求完整但结果截断时**不释放**消费者；产物契约是业务要求，不自动证明口径正确。
6. `task_acceptance` 只做声明式结果性质核验（`nonempty/coverage/unique/ordered/sum_equals`），不执行模型生成验收脚本；验收失败保留证据和结论，`completion=partial`、`needs_parent_decision=true` 后结束 worker；主管决定是否追加任务，禁止自动补查重验循环。
7. 复用：`complete_task` 经 `task_citations` 验证同源跨任务引用，自动登记稳定复用 ID、原文件路径及 `input_hashes` 血缘；未知/其他分析/其他源/撤销/hash 不符的证据仍拒绝；源失效后复用证据也失效。
8. 计算读取**完整哈希校验 CSV**，一次登记多份表格证据；`compute_helpers` 为可选函数，不限制算法；输入失效沿引用传播。
9. `compute_runner` 使用最小环境、隔离 Python 启动和 audit 能力约束：仅输入/临时目录读写及库加载，禁止 Python 网络/子进程/动态原生调用；这是 Python 层约束，**不是操作系统安全沙箱**，不宣称能隔离恶意原生扩展。
10. 父 Agent 任意本地文件仍**不自动注册**为证据；主 Agent 本地计算不自动登记新证据。
11. `parent_compute` 通过 `compute-results` 处理父 Agent 已有同源证据，独立持久化 computations，不创建/重开取数任务或伪造 lease。
12. 模型面 `model_record` 自适应预览有界（≤20 行且 JSON ≤4000 字符完整返回；否则最多前 10 行并逐行检查；首行超限则无样例行）；`preview_only`/`preview_truncation` 说明原因；显式 `inspect_result` 按行分页（默认 20、上限 5000，一批最多 16 份），只读现有文件，不查业务库、不登记新产物。

## 接口契约

- `evidence.py`：统一可用性、发布版本与失效处理。快照 ID 变化时读取仍已发布的原快照核对兼容性：仅画像补充、行数/时间与推断采样置信度变化可沿用；源、结构、关系、规则或已有画像值变化仍失效；原版本已撤销不可沿用；不改写证据版本。`stale` 保留历史但不计覆盖/引用。
- `data_products.py`：公共产物声明、依赖生成、输出绑定与消费者释放。
- `task_acceptance.py`：`required_outputs`/`deliverable_bindings` 的声明式验收。
- `result_tools.py`：同分析、同源结果目录与 `inspect_result`/`reuse_result`/`compute`；兄弟结果可按需发现。
- `result_reader.py`：`read-results`/`inspect_result` 的分页读取（`next_offset`/`has_more`/`row_limit` 原因）。
- `algorithm_tools.py`：加载已安装 `data-insight` 实现；worker 稳定前缀仅放 `computation-catalog.md` 的能力与输入目录；`FetchAction.describe_compute` 按名获取算子契约（读取所选文件全文，不从混合手册截章节）。读取说明不消耗 SQL/查询尝试/任务动作轮次。
- `compute_runner.py` / `compute_helpers.py` / `parent_compute.py`：隔离计算、可选 helper、父侧计算登记。
- `skills/data-insight/scripts/table_ops.py`：任意列的 cast/filter/select/aggregate/sort/limit/cumulative/derive 及 join/melt/pivot/shift，可一次组合多步并 emit 多份表；CLI 与 worker 复用实现。对任一声明截断输入要求显式 `input_scope=subset`。

## 数据结构 / 状态机

- 证据：`{evidence_id, hash, quality, source, semantic/metric version, data_scope, truncated, limitations}`。
- 产物绑定：`output_bindings`（逻辑产物 → 角色/证据/结果列）+ `input_bindings`。
- 验收结果：`acceptance_result` + `deliverable_bindings`（持久化供追踪）；失败产出 `completion=partial`、`needs_parent_decision=true`。
- 计算证据：computations（独立持久化）+ `input_hashes` 血缘。

## 与其它 spec 的关系

- 上游：S02 任务编排；S03 提供受控只读结果。
- 下游：S09 报告引用证据；S07 召回影响证据覆盖。
- 能力实现：S12 定义 `data-insight` 的 SKILL.md 与算子说明纪律。
