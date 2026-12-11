# 数据入口与能力选择

## 元信息

| 项 | 值 |
|---|---|
| 类型 | spec |
| 关联模块 | `jiuwenswarm/agents/harness/common/prompt/data_entry.py`、`jiuwenswarm/agents/harness/common/rails/data_entry_contracts.py`、`jiuwenswarm/common/mode_matrix.py` |
| 最近一次修订日期 | 2026-12-07 |
| 关联 feature | （暂无） |

## 范围 / 边界

本规约管：用户请求进入产品时如何选择能力（纯指标/取数、明确计算、已有结论排版、完整分析），入口声明（`EntryDecision`）的形态与校验，以及"纯数据请求不自动升级为完整分析"这一能力选择原则。

本规约不管：完整分析的内部规划、预算、SQL 执行（见 S02/S03），专业技能内部的业务方法（见 S12），前端展示（见 S14）。

## 不变量

1. 入口分类是**能力选择建议**，不作硬路由；实际授权与输入能力仍在各能力边界检查。
2. 纯指标/取数、明确计算、已有结论排版分别有专业技能承接；新的业务解释、诊断、综合评估才进入完整分析。
3. 纯数据请求**不自动升级**为完整分析；主 Agent 从可见能力中选择。
4. `start` 仅登记 `question_raw`；`entry_decision` 为可选入口理由，不是必填项。
5. 公共语义后首次 `submit-plan` 提交 `intent` 与首版计划，两者原子保存；成功后**意图不可修改**（重传相同值可省略/接受，修改明确拒绝）。
6. 用户硬条件与原始问题必须保留并传入下游，不因能力选择而丢失。

## 接口契约

- `data_entry.py` 的 `data_entry_section`：主 Agent 的全局能力选择提示，声明可见能力与选择原则，不硬编码业务库名或具体数据集。
- `data_entry_contracts.py`：
  - `EntryDecision`：入口决策的结构（选了哪种能力、理由），作为可选元信息挂到分析请求上。
  - `validate_analysis_entry`：启动声明检查，只做结构/权限边界校验，不替模型做业务判断。
- `common/mode_matrix.py`：模式矩阵，约束各入口模式下能力的可见与可用关系。
- 会话 rail（`analysis_runtime_rail.py`）在技能加载后暴露工具；接入点是 `interface_deep.py` 与 `interface_code.py`。DataSwarm 不使用基座的团队模式，团队成员不装配分析 rail（2026-12-07 起）。

## 数据结构 / 状态机

- `question_raw`：`start` 时保存的用户原话，是后续所有回执/收尾的问题锚点。
- `intent`：首次规划时与计划原子提交；历史已保存 `intent` 的分析继续读取，新分析允许先为空。
- `entry_decision`：可选，记录入口选择理由，供追踪与诊断，不作为执行授权。

## 与其它 spec 的关系

- 下游：S02 消费入口结果并启动分析运行时。
- 能力实现：S12 定义各专业技能的契约与 SKILL.md 纪律。
- 上下文：S13 约束入口提示与状态快照的追加方式（稳定前缀不随阶段改写）。
