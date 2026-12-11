# 产品技能（dataswarm/skills/）

DataSwarm 产品技能的开发目录。规约见 `docs/specs/S_12`。

## 目录职责

- **开发目录**：`dataswarm/skills/`（本目录），通过普通 MR 直接合入本次贡献明确选择的开源目标分支。
- **运行目录**：`$JIUWENSWARM_DATA_DIR/agent/workspace/skills/`（默认 `~/.dataswarm`，env 未设回退同值）。路径解析统一走 `_dw_common/scripts/dw_paths.py`。
- **启动自动同步运行目录，含 `_dw_common/`**：`dataswarm.skill_runtime.ensure_product_skills` 在实例目录确定后执行；知识引擎也从 Python 启动入口调用。重启生效；显式调试可运行 `python -m dataswarm.skill_runtime`。受管文件更新/删除，用户数据和禁用状态保留；`catalog.json` 中 hidden 技能不默认安装。

## 主要技能

| 技能 | 职责 |
|---|---|
| `dw-analysis` | 完整分析的业务流程与判断；`references/{runtime,fetch-actions,intent-routing,insight-path}.md` 分层引用 |
| `dw-report` | 报告契约与渲染（`scripts/{resolver,provenance,report_context,verify}.py`） |
| `dw-metrics` | 指标定义/发布 |
| `nl2sql` | 取数与表召回 |
| `data-insight` | 通用计算与算子（`scripts/table_ops.py`、`references/<算子>.md`） |
| `dw-db-connector`、`dw-datasource-onboarding` | 连接器/数据源接入 |
| `_dw_common` | 共享库（路径解析、公共逻辑） |

## 本地铁律

1. `SKILL.md` 只写参数/命令/触发词等**行为指令**，不写解析链科普、硬编码库名或跨步骤教导（会反教模型）。
2. 静态提示保持稳定，动态状态追加末尾；**工具 schema 及服务门禁不随文案收敛改变**（S13）。
3. `dw-analysis/SKILL.md` 只留业务流程与判断；主 Agent 契约在 `references/runtime.md`，底层取数/复用/计算在 `references/fetch-actions.md`，三档行为规则唯一来源是引擎包里的 `dataswarm/knowledge/engine/analysis/references/effort-v1.md`，由服务端随 start、context 回包下发。
4. 算子解读分别维护在 `data-insight/references/<算子名>.md`；`metric-types.md` 按需说明依赖粒度与可加性。
5. skill 脚本在 runtime 下 `_PROJECT_ROOT` 失效，`_dw_common` 须就近解析；Doris 查空列表也要走 fallback。
6. **技能文档纪律**：禁止案例专名、评测内部术语、run 复盘叙述。判别法：去掉评测语境后这句话还成立吗？
7. **修复优先级**：能修代码（别名/校验/判定逻辑）不加提示词；确需新增提示词规则，加完走正常回归验证，否则回滚。
8. **行为声明对着实际存在的东西写**：命令、参数、输出字段先核实再用。

## 改哪里，验证哪里

- `dw-analysis` / 分析流程：`tests/unit_tests/agentserver/test_dw_report_skill.py`、`tests/unit_tests/dataagent/test_report_contract.py` 及 S02 回归。
- 技能脚本/公共库：就近 `tests/` 或技能自带测试；改后同步运行目录再验证。
- `data-insight`：`table_ops` 相关回归（见 S04）。

## 文档同步

改技能契约、触发词、参数或引用材料结构时同步修订 `docs/specs/S_12`；`feat` 三连提交见 `docs/AGENTS.md`。
