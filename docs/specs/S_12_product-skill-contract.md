# 产品技能契约

## 元信息

| 项 | 值 |
|---|---|
| 类型 | spec |
| 关联模块 | `jiuwenswarm/resources/agent/workspace/skills/{dw-analysis,dw-report,dw-metrics,nl2sql,kb-manage,kb-search,data-insight,_dw_common}`、`_dw_common/scripts/dw_paths.py` |
| 最近一次修订日期 | 2026-12-01 |
| 关联 feature | （暂无） |

## 范围 / 边界

本规约管：产品技能的目录与运行目录契约、SKILL.md 的职责边界、双目录同步、`_dw_common` 共享库、技能文档纪律（通用方法论而非用例补丁）。

本规约不管：编码 Agent 的仓库工作规则（见根 `AGENTS.md` / `.claude/rules`）、技能内部的业务算法（见 S04/S07）。

## 不变量

1. **开发目录**：`jiuwenswarm/resources/agent/workspace/skills/`；**运行目录**：`$JIUWENSWARM_DATA_DIR/agent/workspace/skills/`（`dataswarm` 入口默认 `~/.dataswarm`，env 未设回退 `~/.dataswarm`）。路径解析统一走 `_dw_common/scripts/dw_paths.py`。
2. **改完必须同步运行目录，含 `_dw_common/` 共享库**，漏同步会继续跑旧版公共逻辑；不能假设源码自动热加载。
3. `SKILL.md` 只写参数 / 命令 / 触发词等**行为指令**，不写解析链科普、硬编码库名或跨步骤教导（会反教模型）。
4. `dw-analysis/SKILL.md` 维护业务流程与判断；`references/runtime.md` 提供主 Agent 契约；`references/fetch-actions.md` 按需提供底层取数、复用和计算动作；`references/effort-v1.md` 是三档行为规则的唯一来源（`behavior_policy.py` 读取随包版本资源）；`intent-routing.md`、`insight-path.md` 各司其职。
5. `analysis_runtime_rail` 保留 `data.analysis_scope` 系统提示，持续强调核心范围、分阶段探索、必要验证及停止原则，**不以技能去重为由移除**。
6. `data_entry` 保留能力发现与入口选择；worker 保留隔离执行所需边界并从 `completion_contract` 及版本化 `behavior_policy` 获取停止标准。
7. NL2SQL 主文件维护选择与质量原则；`query-workflow` 集中命令、输出和恢复协议。
8. 静态提示保持稳定，动态状态追加末尾；**工具 schema 及服务门禁不随文案收敛改变**。
9. 算子结果解读分别维护在 `data-insight/references/<算子名>.md`；`metric-types.md` 按需说明依赖粒度、可加性及周期聚合；`analyzer.py` 的 guidance/reading 与之保持一致。
10. skill 脚本在 runtime 下 `_PROJECT_ROOT` 失效，`_dw_common` 须就近解析；Doris 查空列表也要走 fallback，不只捕获异常。
11. 技能文档纪律：**禁止**案例专名（评测用例 id、演示库名）、评测内部术语（真值/断言/judge/result_checks）、run 复盘叙述（"实测浪费 N 轮"、百分比收益、某次事故）。判别法：去掉评测语境后这句话还成立吗？成立才留。
12. 量纲/键格式等评测侧形态约定留在评测资产，不进产品 skill。
13. **修复优先级**：能修代码（别名/校验/判定逻辑）不加提示词；确需新增提示词规则，加完走正常回归验证行为确有改善，否则回滚。
14. **行为声明对着实际存在的东西写**：命令、参数、输出字段先核实再用，禁止想当然写不存在的字段。

## 接口契约

- 各 `SKILL.md`：触发词、参数、命令、输出契约。
- `_dw_common/scripts/dw_paths.py`：技能脚本路径解析统一入口。
- `dw-analysis/references/{runtime,fetch-actions,effort-v1,intent-routing,insight-path}.md`：分层引用材料。
- `data-insight/references/<算子名>.md`：算子输入/参数/输出解读/示例。
- `dw-report/scripts/*`：报告渲染与来源 SQL 展示（见 S09）。

## 数据结构 / 状态机

- 技能生命周期：开发目录修改 → 同步运行目录 → 重启/重载生效。
- 引用材料：按需加载，不从混合手册截章节；`describe` 只读取所选文件全文。

## 与其它 spec 的关系

- 上游：S01 入口选择、S02 分析运行时装配技能。
- 下游：S04 `data-insight` 计算；S07 `nl2sql`/`kb-search` 召回；S09 `dw-report` 渲染。
- 治理：S15 的 patch 必须携带技能目录；S11 定义技能运行目录的数据落库。
