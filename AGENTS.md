# DataSwarm Agent 入口

DataSwarm是基于JiuwenSwarm的数据Agent产品。先读本页，再按任务加载对应资料；不要开工就读取全部指南或沿所有链接递归加载。

## 开工必读

- 遵循更高优先级指令；中文交流。先看当前分支、`git status`及附近实现/测试，保留其他在途改动，只修改本任务必要部分。
- **先分清仓库状态**（见下节）：展示态不读设计文档、不进行开发；应用 patch 后才读设计文档、才开发。
- 实现、设计与运行进程生效状态分别核验。历史流程图和过去测试通过不代表当前能力已实现或部署。
- 不提交凭据，不擅自删除/重建数据库或绕过权限。
- **展示态只读**：不要在展示态直接改代码；要改先还原 `build/`，在 `build/` 里改。
- 产品面向通用数据分析；能力与引导须可跨问题、业务和数据集复用，遵循 `build/.claude/rules/ai-coding-principles.md` 的「通用数据 Agent 开发原则」（应用 patch 后）。
- 所有 Agent 构造模型请求都须遵循 `build/.claude/rules/ai-coding-principles.md` 的「模型上下文与前缀缓存原则」（应用 patch 后）。

## 仓库的两个状态

| | 展示态（当前检出） | 应用 patch 后（`build/`） |
|---|---|---|
| 内容 | `dataswarm/patch` + `dataswarm/skills` + 展示文件 | 基线 + patch = 完整项目 |
| `jiuwenswarm/` 全树 | 无 | 有 |
| `.claude/rules` | 无 | 有（`build/.claude/rules/`） |
| 设计文档 | 只读浏览，不据此开发 | 可读、可开发（`build/docs/`） |
| 能否改代码 | 否 | 是（`build/`） |
| 改动是否持久 | 否（展示态会被重建） | 是（提交后保留） |

- **展示态**：当前检出的目录。只有 `dataswarm/patch/dataswarm.patch`（一个文件，装着全部改动）、`dataswarm/skills/` 与 `sync_manifest.yaml` 列出的展示文件，**没有 `jiuwenswarm/` 全树，也没有 `.claude/`**。此状态下不读设计文档、不进行开发；`docs/{specs,features,bugfix,designs}` 只供浏览/评审，spec 里指向的 `jiuwenswarm/...` 源码路径在此不存在。
- **应用 patch 后**：运行 `python scripts/dataswarm/assemble_build.py`，它浅 clone 基线仓（含 `jiuwenswarm/` 全树）+ apply `dataswarm.patch`，输出 `build/` = 完整项目。**只有此时才读设计文档、才开发**（读 `build/docs/`）。

## 代码地图

> 以下路径以**应用 patch 后的 `build/`** 为准；展示态下没有 `jiuwenswarm/`，需先还原 `build/`。

DataSwarm 自研主要落在 `jiuwenswarm/channels/web/dataagent/`（分析/语义/指标/知识/工作空间/编排）与 `jiuwenswarm/agents/harness/common/rails/`（会话 rail）；基座 `jiuwenswarm/{server,gateway,channels,agents/swarm,common,observability,...}` 随基线还原。

| 路径 | 职责 | 关联 spec |
|---|---|---|
| `jiuwenswarm/channels/web/dataagent/analysis/` | 分析运行时、规划、预算、证据、报告、追踪 | S02 / S03 / S04 / S09 / S13 |
| `jiuwenswarm/channels/web/dataagent/ml/` | 数据科学：特征与数据集管理、模型训练与离线评估、自主探索（E-Graph）及探索报告 | S16 |
| `jiuwenswarm/channels/web/dataagent/{semantic,metrics,glossary}/` | 语义层、指标定义/发布、术语 | S05 |
| `jiuwenswarm/channels/web/dataagent/knowledge/` | 知识库与文档入库 | S06 |
| `jiuwenswarm/channels/web/dataagent/{workspace,datasource,connectors,sql}/` | 工作空间、数据源、连接器、SQL | S03 / S08 |
| `jiuwenswarm/channels/web/orchestration/` | DAG 编排、执行器、调度 | S10 |
| `jiuwenswarm/agents/harness/common/{rails,prompt}/` | 会话 rail、入口能力选择 | S01 / S02 / S13 |
| `jiuwenswarm/resources/agent/workspace/skills/` | 产品技能 | S12 |
| `jiuwenswarm/channels/web/frontend/` | 前端特性/store/service | S14 |
| `deploy/schema/ddl/` | 双方言 DDL | S11 |
| `scripts/dataswarm/`、`scripts/dw-ops/` | 构建/发布、schema 运维 | S15 / S11 |

## 按任务批量读取

先选匹配行，批量读取该行所列文件；复合任务合并相关行并去重。再根据具体改动定位源码，不做全仓资料扫描。**展示态下只有 `docs/{specs,features,bugfix,designs}` 与 sync 清单文件；`.claude/rules`、`docs/agent-guide/`、`docs/AGENTS.md`、`tests/`、`jiuwenswarm/` 需先还原 `build/`（路径前加 `build/`）。**

| 当前任务 | 这一批读取 |
|---|---|
| 数据入口、分析、召回、取数、证据、报告或追踪 | [设计规约](docs/specs/)；按 spec 的「关联模块」定位代码及对应测试（`build/`） |
| 修改代码、运行或测试 | `build/docs/agent-guide/development.md`、`build/.claude/rules/code-standards.md`、`build/.claude/rules/ai-coding-principles.md` |
| 修改前端 | 上一行，加目标目录就近的`AGENTS.md`；改后lint和构建，测试按模块选择 |
| 修改schema、连接器或产品skill | `build/docs/agent-guide/development.md`、`build/.claude/rules/dw-engineering.md`；schema以实际SQLite/MySQL为准，skill改后同步实际运行目录 |
| 数据科学（ml 后端、数据科学工作台、ds-* 技能、探索报告） | `build/docs/specs/S_16_data-science-module.md`、`build/jiuwenswarm/channels/web/dataagent/ml/AGENTS.md` |
| commit、push、MR、归档或发布 | `build/docs/agent-guide/repository-and-delivery.md`、`build/.claude/rules/branch-model.md`；提交前先提示策略摘要、选择性暂存并验证 |
| 修改设计、写文档或归档特性/缺陷 | [设计规约](docs/specs/)、相关 `docs/specs/S_*` 与 `docs/features/F_*`；改设计前先读 spec/feature 校准方案 |
| 仅讨论方案或写文档 | 只读相关实现导航和专题资料，不加载构建/发布操作清单 |

## 查证入口

- Python依赖/入口：`pyproject.toml`；前端命令：`jiuwenswarm/channels/web/frontend/package.json`（`build/`）。
- 元库schema：`deploy/schema/ddl/`；验证：`tests/unit_tests/`及前端`tests/`（`build/`），优先相关用例。
- 本机分析讨论总入口见本机探索资料目录，拟重构目标与现行源码不可混用。
- **设计先行**：改任何设计前先读相关 `docs/specs/S_*`（契约/不变量）与 `docs/features/F_*`（为什么、拒绝了什么）；提交前按 `build/docs/AGENTS.md` 同步 spec/feature。详细规则维护在对应指南，勿重新堆回本页；本轮不涉及的资料不加载。

## 提交约束

- `feat` 改动拆三个连续提交：① 特性代码 `feat(<scope>)` → ② 测试 `test(<scope>)` → ③ 文档 `docs(<scope>)`，连续紧邻；`fix`/`refactor`/`perf`/`test` 合并为单提交。
- **展示态不提交代码/文档**；开发在应用 patch 后的 `build/` 里进行。
- 归档与双向同步的强制约束见 `build/docs/AGENTS.md`；提交/推送/归档按用户授权执行，不因读取本页自动执行。

## 重要提醒

- 本仓里唯一「真干活」的脚本是 `scripts/dataswarm/assemble_build.py`（用它还原 `build/`）；其余展示文件是副本。
- 展示态的 `docs/` 只供浏览；开发以 `build/docs/` 为准。
