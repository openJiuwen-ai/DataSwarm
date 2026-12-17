# DataSwarm Agent 入口

DataSwarm是基于JiuwenSwarm的数据Agent产品。先读本页，再按任务加载对应资料；不要开工就读取全部指南或沿所有链接递归加载。

## 开工必读

- 遵循更高优先级指令；中文交流。先看当前分支、`git status`及附近实现/测试，保留其他在途改动，只修改本任务必要部分。
- 改某个目录下的代码之前，主动读取相关上级和就近的 `AGENTS.md`；按当前任务逐层加载，不扫描全部子目录指南。`jiuwenswarm/`、`jiuwenbox/`、基座 TUI 及第三方配套目录不自动生成、复制或交付产品 `AGENTS.md`。
- 实现、设计与运行进程生效状态分别核验。历史流程图和过去测试通过不代表当前能力已实现或部署。
- 不提交凭据，不擅自删除/重建数据库或绕过权限。
- 探索性资料放本机探索资料目录（不入库），每个主题独立子目录；稳定实现导航留仓库，变更边界后同步维护。
- 开发前核对当前分支、跟踪关系和 `git remote -v`，按任务选择贡献分支与 MR 目标；不因本指南切换分支、添加远端或推断推送目的地。自研代码、技能、文档和其他文件走普通 MR；仅基座 patch 走配置的归档生成分支。开源仓文档可能领先内部工作树，修改前对照目标，禁止整份覆盖。提交/推送/发布按用户授权执行。
- 产品面向通用数据分析；能力与引导须可跨问题、业务和数据集复用，遵循[通用数据 Agent 开发原则](.claude/rules/ai-coding-principles.md#通用数据-agent-开发原则)。
- 所有 Agent 构造模型请求都须遵循[模型上下文与前缀缓存原则](.claude/rules/ai-coding-principles.md#所有-agent-的模型上下文与前缀缓存原则)。

## 代码地图

DataSwarm 自研主要落在 `dataswarm/knowledge/`（数据接入/分析/语义/指标/知识/工作空间/治理，以及引擎进程）与 `dataswarm/extension/`（主管装配、取数及设置插件）；基座 `jiuwenswarm/{server,gateway,channels,agents/swarm,common,observability,...}` 随基线还原。

`dataswarm/` 包的启动引导、依赖补丁与知识引擎导航见 [dataswarm/AGENTS.md](dataswarm/AGENTS.md)。

| 路径 | 职责 | 关联 spec |
|---|---|---|
| `dataswarm/knowledge/engine/analysis/` | 分析运行时、规划、预算、证据、报告、追踪 | S02 / S03 / S04 / S09 / S13 |
| `dataswarm/knowledge/engine/{semantic,metrics,glossary}/` | 语义层、指标定义/发布、术语 | S05 |
| `dataswarm/knowledge/engine/knowledge/` | 知识库与文档入库 | S06 |
| `dataswarm/knowledge/engine/{workspace,datasource,sql}/`、`engine/access/connectors/` | 工作空间、数据源、SQL、连接器 | S03 / S08 |
| `dataswarm/knowledge/engine/common/`、`engine/access/`、`engine/jobs.py` | 元库访问层、建表脚本；接入模块（连接、方言、SQL 读写）；后台定时循环 | S11 |
| `dataswarm/knowledge/service/` | 数据知识引擎的进程：入口、请求分发、启动流程 | S08 |
| `dataswarm/extension/`、`dataswarm/knowledge/client/` | V2 主管与取数插件、会话适配、图谱及向量设置入口 | S01 / S02 / S07 / S08 / S13 |
| `dataswarm/skills/`、`dataswarm/skill_runtime.py` | 产品技能及启动自动部署 | S12 |
| `jiuwenswarm/channels/web/frontend/` | 前端特性/store/service | S14 |
| `deploy/schema/ddl/` | 双方言 DDL | S11 |
| `scripts/dataswarm/`、`scripts/dw-ops/` | 归档/构建/发布、schema 运维 | S15 / S11 |

## 按任务批量读取

先选匹配行，批量读取该行所列文件；复合任务合并相关行并去重。再根据具体改动定位源码，不做全仓资料扫描。产品源码、测试和文档直接在开源分支维护；日常开发用 `setup_dev.py` 在根目录恢复被忽略的 `jiuwenswarm/` 和 `jiuwenbox/`；`build/` 仅用于 CI、构建与复现。

| 当前任务 | 这一批读取 |
|---|---|
| 数据入口、分析、召回、取数、证据、报告或追踪 | [设计规约](docs/specs/)、[文档体系入口](docs/AGENTS.md)；按 spec 的「关联模块」定位代码及对应测试 |
| 修改代码、运行或测试 | 目标目录就近的`AGENTS.md`、[开发与运行](docs/agent-guide/development.md)、[编码规范](.claude/rules/code-standards.md)、[精准修改原则](.claude/rules/ai-coding-principles.md) |
| 修改前端 | 上一行，加目标目录就近的`AGENTS.md`；改后lint和构建，测试按模块选择 |
| 修改schema、连接器或产品skill | [开发与运行](docs/agent-guide/development.md)、[数仓工程约定](.claude/rules/dw-engineering.md)；schema以实际SQLite/MySQL为准，skill改后同步实际运行目录 |
| commit、push、MR、归档或发布 | [仓库与交付](docs/agent-guide/repository-and-delivery.md)、[分支模型](.claude/rules/branch-model.md)；提交前先提示策略摘要、选择性暂存并验证 |
| 修改设计、写文档或归档特性/缺陷 | [文档体系入口](docs/AGENTS.md)、相关 `docs/specs/S_*` 与 `docs/features/F_*`；改设计前先读 spec/feature 校准方案 |
| 仅讨论方案或写文档 | 只读相关实现导航和专题资料，不加载构建/发布操作清单 |

## 查证入口

- Python依赖/入口：`pyproject.toml`；前端命令：`jiuwenswarm/channels/web/frontend/package.json`（开源检出先执行 `scripts/dataswarm/fork/setup_dev.py` 同目录恢复基座）。
- 元库schema：`deploy/schema/ddl/`；验证：`tests/unit_tests/`及恢复后前端`tests/`，优先相关用例。
- 本机分析讨论总入口见本机探索资料目录，拟重构目标与现行源码不可混用。
- 改任何设计前先读相关 `docs/specs/S_*`（契约/不变量）与 `docs/features/F_*`（为什么、拒绝了什么）；提交前按 [文档体系](docs/AGENTS.md) 同步 spec/feature。详细规则维护在对应指南，勿重新堆回本页；本轮不涉及的资料不加载。
- 提交或交付前按 [目录指南维护](docs/agent-guide/agents-maintenance.md) 按需创建或更新相关目录的 `AGENTS.md`；探索过程中不反复更新。

## 提交约束

- `feat` 改动拆三个连续提交：① 特性代码 `feat(<scope>)` → ② 测试 `test(<scope>)` → ③ 文档 `docs(<scope>)`，连续紧邻；`fix`/`refactor`/`perf`/`test` 合并为单提交。
- 归档与双向同步的强制约束见 [docs/AGENTS.md](docs/AGENTS.md)；提交/推送/归档按用户授权执行，不因读取本页自动执行。
