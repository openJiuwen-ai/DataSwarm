# DataSwarm 推荐选题

> **目标**：介绍推荐贡献的特性方向，并说明从选题、起步、开发到提交补丁的做法。
> 通用的贡献流程与验证命令见仓库根目录的
> [CONTRIBUTING.md](../CONTRIBUTING.md)
>
> DataSwarm 当前聚焦**数据接入**与**数据分析**两条主线，整体结构仍在演进。
> 本文里的接口与文件路径以当前发布版为准，动手前请以还原出的代码为据。
>
> **英文版：** [English Version](DataSwarmRecommendedTopics.md)

---

## 目录

- [1. 先认识几个概念](#1-先认识几个概念)
- [2. 贡献流程一览](#2-贡献流程一览)
- [3. 起步拿到可开发的代码](#3-起步拿到可开发的代码)
- [4. 选题原则](#4-选题原则)
- [5. 通用开发约定](#5-通用开发约定)
- [6. 推荐选题](#6-推荐选题)
- [7. 评审看什么](#7-评审看什么)

---

## 1. 先认识几个概念


| 概念     | 含义                                                                                   |
| -------- | -------------------------------------------------------------------------------------- |
| 工作空间 | 数据源、知识、指标、会话的隔离单元；调用接口时要带工作空间标识                         |
| 数据服务 | 进程内的 HTTP 接口集合，前缀 `/api/dataagent`，默认地址 `http://127.0.0.1:16173`       |
| dwcli    | DataSwarm 的命令行工具，技能通过它访问数据服务                                         |
| db-ref   | 数据源的连接引用，由类型适配器根据连接参数生成，下游按它找到数据源                     |
| 技能     | Agent 可以加载的一项能力：一个目录，里面有 `SKILL.md` 和脚本                           |
| 画像     | 字段的统计特征（空值率、唯一值数、常见取值、数值分布）与采样范围，接入数据源时自动采集 |
| 指标     | 已发布口径的业务度量定义                                                               |
| 术语     | 业务名词的统一定义与别名                                                               |
| 证据     | 分析过程中落盘的查询结果，带哈希与来源信息                                             |

---

## 2. 贡献流程一览

```text
确定方向，在 issue 中说明方案
                ↓
还原项目，做还原态快照提交
                ↓
新建分支开发
                ↓
本地验证
                ↓
导出增量补丁
                ↓
在 issue 中附上补丁
                ↓
维护者评审
```

两件事最容易出错，后文会反复提到：

1. **先做还原态快照提交，再开始改代码**。否则导出的补丁会包含整份 DataSwarm 补丁。
2. **取数只走 dwcli**。技能脚本通过 dwcli 访问数据服务。

---

## 3. 起步拿到可开发的代码

### 3.1 还原项目

本仓库以归档形态发布，需要先还原出完整项目。做法见
[CONTRIBUTING.md](../CONTRIBUTING.md)的「还原可运行项目」：

```bash
python scripts/dataswarm/assemble_build.py      # 得到 build/ 目录
```

`build/` 是一个 git 仓库：基座 tag 的浅克隆，工作区里已经应用了 DataSwarm 补丁。

### 3.2 做还原态快照提交

进入 `build/`，**在安装任何依赖之前**先提交一次：

```bash
cd build
git add -A -f
git commit -m "chore: DataSwarm 还原态快照"
git switch -c feature/<你的选题>
```

- `-f` 不能省：补丁带入的部分文件会被忽略规则挡住，不加 `-f` 进不了快照。
  `-f` 只用在这一步，这时 `build/` 里只有还原出的文件。之后提交自己的改动时按常规方式
  `git add`，不再加 `-f`，被忽略规则挡住的本地文件就不会进入提交。
- 先提交再装依赖，快照里才不会混进依赖目录。
- 之后 `git diff` 和 `git format-patch` 都以这次提交为基准，只包含你自己的改动。

### 3.3 安装依赖并启动

在 `build/` 内安装后端与前端依赖：

```bash
uv sync
cd jiuwenswarm/channels/web/frontend
npm install
cd ../../../..
```

下载慢或失败时怎么办、怎样配置模型，见 [README](../README.zh.md)的「快速开始」。
配置完成后，在 `build/` 内启动：

```bash
./scripts/dev/restart-dev.sh
```

工作台地址是 `http://127.0.0.1:16173`。

### 3.4 一个提醒

开发期间先别重跑 `assemble_build.py`。它会先把 `build/` 重置回基座并清理所有
未跟踪文件，未提交的改动会丢失。必须重跑时，先把改动提交到自己的分支。

---

## 4. 选题原则

推荐选题都遵循三个共同点，清单之外的想法也可以照这三点衡量：

- 通过现有接口读取已发布的数据资产（指标、术语、画像、血缘、分析产物）就能起步
- 产物是供人确认的候选，或者是完全独立的新模块
- 即使失败也可以整体移除，不影响已有功能

DataSwarm 基于基座 JiuwenSwarm 增量开发，`dataswarm/patch/dataswarm.patch` 列出了
DataSwarm 相对基座改动的全部文件。动手前读一读这份清单，能快速知道 DataSwarm 改了哪些文件。

---

## 5. 通用开发约定

### 5.1 取数只走 dwcli

技能脚本通过 dwcli 访问数据服务。这是现有约定，写在 `jiuwenswarm/cli/dwcli.py` 的文件头。

```bash
python -m jiuwenswarm.cli.dwcli <组> <动作> [参数]
```

- 标准输出是 JSON。退出码：0 成功，1 业务失败，2 连接或参数错误。
- 路径参数和查询参数都写成 `--<名称>`，名称里的下划线换成连字符。
- 整体 JSON 请求体用 `--json-file <文件>`，`-` 表示从标准输入读。
- 多工作空间时带 `--workspace-id <id>`，或设置环境变量 `JIUWENSWARM_WORKSPACE_ID`。
- 全部可用命令见 `python -m jiuwenswarm.cli.dwcli --help`，路由清单在
  `jiuwenswarm/cli/dwcli.py` 的 `ROUTES`。

常用的只读命令：

```bash
python -m jiuwenswarm.cli.dwcli databases tables --db <库名>
python -m jiuwenswarm.cli.dwcli semantic field-context --json-file request.json
python -m jiuwenswarm.cli.dwcli metric-v2 recall --q "销售额"
python -m jiuwenswarm.cli.dwcli metric-v2 get --key <metric_key>
python -m jiuwenswarm.cli.dwcli glossary resolve --q "GMV"
python -m jiuwenswarm.cli.dwcli analysis session --id <analysis_id>
python -m jiuwenswarm.cli.dwcli lineage table-get --db <库名>
```

在脚本里建议直接用公共库 `_dw_common/scripts/dw_client.py`：

- `dwcli(*args)` 返回解析后的 JSON，业务失败时抛异常，连接类瞬时错误自动重试两次。
- 另有现成的只读函数：`tables`、`schema`、`semantic_field_context`、`metric_recall`、
  `glossary_resolve`、`semantic_vector_recall` 等。
- 其中的 `execute` 是写操作，只读取数用不到它。

三点注意：

- **dwcli 没登记的接口**。数据服务的接口多于 dwcli 登记的路由。需要时在 `ROUTES` 里
  以新增条目的方式登记，随补丁一起提交。服务端也缺这个接口时，先在 issue 里说明。
- **有副作用的读接口**。`datasource read` 的查询类操作会消耗 SQL 预算；`sql run` 会写一条
  查询日志；`metric-v2 query` 默认会真的执行，只要 SQL 时在请求体里带 `compile_only: true`。
  优先使用现成的元数据。
- **分析运行期间**，会话里直接调用 dwcli 或数据库客户端会被拦下。这是有意的保护，
  等分析结束后再运行。

### 5.2 新增技能

动手前先读一个现有技能的写法，例如 `dw-metrics`、`kb-search`、`data-insight`。

1. **目录**：`jiuwenswarm/resources/agent/workspace/skills/<目录名>/`。目录名就是技能名。
2. **`SKILL.md`**：文件头至少有 `name`（与目录名一致）和 `description`。正文只写
   触发词、命令、参数和行为指令。写通用方法，而不是单个案例的补丁；命令、参数、
   输出字段先核实再写。
3. **`scripts/`** 放脚本，**`references/`** 放按需加载的参数说明。脚本的标准输出是 JSON，
   退出码 0 表示成功。
4. **引入公共库**：从脚本位置向上找到同级的 `_dw_common`，并把标准输出重设为 UTF-8：

   ```python
   import sys
   from pathlib import Path

   _DW_COMMON_DIR = (Path(__file__).resolve().parent.parent.parent
                     / "_dw_common" / "scripts")
   if str(_DW_COMMON_DIR) not in sys.path:
       sys.path.insert(0, str(_DW_COMMON_DIR))

   import dw_client  # noqa: E402
   import dw_paths  # noqa: E402

   for _stream in (sys.stdout, sys.stderr):
       _stream.reconfigure(encoding="utf-8")
   ```
5. **让它生效**：服务启动时会把内置技能同步到运行目录。目录名以 `dw-` 开头的技能会进入
   默认安装清单，重启服务后就能在对话里使用；改了技能内容同样要重启服务。
   手动同步用 `python scripts/dw-ops/_sync_runtime.py`，在项目根目录执行；它只同步
   清单里的技能，新技能要先把名字加进清单。

### 5.3 产物与界面

- **供人确认的结果和报告**：生成为独立的 HTML 或 Markdown 文件，放在
  `dw_paths.artifact_root() / "<特性名>"/` 下。独立页面的样子可以看仓库自带的
  `examples/report/sales-analysis-report.html`。
- **特性自己的数据**：放独立文件或独立的 SQLite 库即可，无需新增元数据库的系统表。
- **主应用界面**：新增一个页面要改动前端 `App.tsx` 等多处。建议先用独立页面，
  验证有价值后再讨论如何集成。

### 5.4 调用模型

- 统一用 `_dw_common/scripts/llm_client.py` 的 `call_llm_sync(system_prompt, user_prompt)`，
  模型配置由它统一读取，来自数据目录下的 `config/config.yaml`。
- 调用失败、超时或未配置模型时返回空字符串，不抛异常。调用方要判空。
- 需要模型输出 JSON 时，用同目录的 `llm_json.py` 做解析与修复。
- 提示词里只放统计特征和脱敏后的样本，业务数据和敏感值的原样内容留在本地。

### 5.5 输出与提示词

- 进入模型对话的输出只放消费所需的字段，审计信息写文件。
- 提示词保持稳定内容在前、变化内容追加在后，已发送的历史保持原样。

### 5.6 测试与质量

- 验证命令按 [CONTRIBUTING.md](../CONTRIBUTING.md)执行。
- 单元测试放 `tests/unit_tests/` 下的对应目录。技能脚本的测试写法可以看
  `tests/unit_tests/skills/`：按路径加载脚本，把 dwcli 调用替换成假实现。
- Python 公共函数带类型注解和说明；文件读写显式指定 UTF-8 编码。
- 涉及元数据库的新 SQL 保持方言无关，SQLite 与 MySQL 都要能跑。
- 测试数据用虚构数据。

### 5.7 提交补丁

一个选题对应一个分支、一个 issue。开发完成后导出增量：

```bash
git format-patch <还原态快照提交的哈希> -o ../patches
# 或者
git diff <还原态快照提交的哈希> > ../feature.patch
```

- 补丁只包含你自己的改动。提交前用 `git status` 确认新文件都已加入。
- 提交说明用中文 Conventional Commits，格式见 [CONTRIBUTING.md](../CONTRIBUTING.md)。
- issue 里写清选题、方案、验证方式和结果，并附上补丁。
- 注明你基于的开源仓提交：在仓库检出目录执行 `git rev-parse HEAD`，把结果贴进 issue，
  便于维护者对应版本。

---

## 6. 推荐选题

以下五个是推荐选题，包括但不限于这些。它们分布在数据接入、数据治理、数据开发、数据分析
四个领域，彼此独立。动手前先在 issue 里说明方案。

### 选题一：扩展可接入的数据源（数据接入）

**要解决的问题**

数据接入是 DataSwarm 的第一条主线。类型目录里除了已经可用的数据源，还有一批标着「规划中」：
目录里看得到、暂时选不了——Oracle、RESTful API、Webhook、ERP、CRM、OA、Kafka、RabbitMQ、
RocketMQ、Hive、Spark。把其中一种做成真正可用的，是最直接的一类贡献；
清单之外的新类型也可以提。

**要验证的问题**：扫描类的数据源（消息、接口）物化到 DuckDB 之后，现有的问数与分析能力
能直接覆盖多少。

**现状：接入层怎么组织**

- **类型适配器**在 `jiuwenswarm/channels/web/dataagent/datasource/registry.py`。
  每种数据源一个 `SourceTypeAdapter` 子类，用 `@register_source_type` 注册。它声明类型标识、
  分类、表单字段和运行所需的 Python 模块，并实现三件事：参数校验 `validate`、
  生成 db-ref `build_ref`、连通测试 `test_connection`。
- **表单是动态的**。字段用 `SourceField` 声明，前端按类型目录渲染，新增类型只改后端。
  字段标签按 `dataSource.form.<字段名>Label` 查中英文翻译，两份语言文件都要有
  （`jiuwenswarm/channels/web/frontend/src/i18n/locales/` 下的 `en.json` 与 `zh.json`）。
- **引擎**在 `jiuwenswarm/channels/web/dataagent/connectors/`。真正连数据、读结构的是连接器。
  `Connector` 基类提供连通性、目录、结构三个端口；能执行 SQL、能扫描、只有元数据这三种能力，
  分别由实现 `SqlQueryable`、`TabularScannable`、`MetadataOnly` 协议来声明。目前已注册的引擎有
  `sqlalchemy`、`duckdb`、`sampled`、`staged`、`schema_only`。
- **统一读取与采集**。接入后的数据经 `datasource/access.py` 的同一入口读取；元数据与字段画像由
  `semantic/adapters/connector.py` 的 `ConnectorMetadataAdapter` 采集，连接器实现了标准契约
  就能复用。

**做什么**

1. 选定一种类型，优先从规划中的清单里选
2. 适配器：新增 `SourceTypeAdapter` 子类并注册，声明分类、表单字段和校验规则。
   凭据字段用 `secret=True` 标注，回显时会被替换为空串；开放的类型在 `capabilities` 里
   声明 `semantic_collection`
3. 引擎二选一：有 SQLAlchemy 方言的关系型数据源直接用现有的 `sqlalchemy` 引擎，只写适配器；
   现有引擎都不适用时，在 `connectors/` 下新增连接器并用 `@register_engine` 注册
4. 扫描类的数据源实现 `TabularScannable`：扫描结果由上层物化到 DuckDB，
   之后的聚合与关联照常用 SQL
5. 走通完整流程：新建数据源、测试连接、查看库表与结构、预览数据、采集元数据、在对话里问数

**结果放哪**：适配器与连接器放在上述两个目录，随补丁提交。
新类型会出现在工作台「新增数据源」的类型选择里。

**完成标准**

- 现有的契约测试全部通过，主要是
  `tests/unit_tests/dataagent/test_source_type_conformance.py` 和
  `tests/unit_tests/web/test_datasource_field_i18n.py`。
  新增一种开放的类型时，把类型标识加进一致性测试里的预期清单
- 新类型有自己的单元测试，覆盖参数校验、db-ref 生成和凭据脱敏。
  写法可以看 `tests/unit_tests/dataagent/` 下现有的连接器与数据源测试
- 完整流程在一份数据上走通，并在 issue 里记录所用环境
- 分类使用现有的六类之一：`relational`、`nosql`、`file`、`api`、`message`、`other`

**起步提示**：先读一个现有的适配器（例如 `ParquetAdapter`、`SqlServerAdapter`）和一个现有的
连接器，再动手。类型目录可以用 `python -m jiuwenswarm.cli.dwcli datasource types` 查看。

### 选题二：敏感字段发现与分级建议（数据治理）

**要解决的问题**

数据接入时会自动采集字段画像，已判定为敏感的字段不采集取值。但哪些字段算敏感，
目前只靠五类关键字规则（凭据、电话、邮箱、证件、地址）匹配列名和注释。规则没覆盖的
类型不会被标记，取值会照常采集并进入分析，例如银行卡号、税号、订单号、生日、经纬度。

**要验证的问题**：规则和模型怎么分工，才能在成本可控的前提下把漏报压下去。

**现状**

- 规则位置：`jiuwenswarm/channels/web/dataagent/semantic/adapters/mysql.py`
  里的 `_SENSITIVE_RULES` 与 `_sensitivity`
- 结果写入画像表的 `is_sensitive` 与 `sensitivity_class`
  （`deploy/schema/ddl/dw_semantic_profile.ddl.sqlite.sql`）
- 没有人工标记，也没有可配置的规则

**做什么**

1. 规则层：覆盖更多敏感类型，规则可配置
2. 模型层：对规则拿不准的字段，把取值的形态模式、画像统计、列名、注释交给模型判断
3. 分级建议：给出分级（例如公开、内部、敏感、机密）和理由
4. 与现有标记对照：标对的、漏掉的、误报的各有多少
5. 人工确认清单：一份独立页面，逐条查看依据并确认

**可用的入口**：`dwcli databases tables`（表目录）、`dwcli semantic field-context`
（字段画像）；或公共库的 `dw_client.tables`、`dw_client.semantic_field_context`。

**结果放哪**：写进特性自己的存储，由人工确认后生效。

**完成标准**

- 在一份自己标注的字段集上，给出召回、准确率、误报率的实测数字
- 每条结论都能追溯到依据
- 有审计记录能证明送给模型的内容不含原始敏感值
- 人工确认的流程可以走通

**起步提示**：现有规则已判定敏感的字段，取值已被屏蔽；这个选题要找的正是规则漏掉的
那些。用虚构数据造一张带各类敏感字段的测试表。

### 选题三：画像漂移监测（数据治理）

**要解决的问题**

每次采集都会生成新的快照，字段画像按快照保留，历史一个不丢。但目前没有任何功能比较
前后两次采集的画像值，已有的跨快照比较只看表结构变化。数据悄悄变了——空值率跳升、
取值分布偏移、冒出新取值——没有人会发现。

**要验证的问题**：阈值怎么定才既不漏报又不吵；怎样区分真正的漂移与采样范围不同。

**现状**

- 画像表 `dw_semantic_profile`：按「快照 + 字段」存一行，记录 `null_ratio`、
  `distinct_count`、`top_k_json`、`numeric_json`，以及采样范围 `sample_rows`、
  `population_scope`、`complete`
- 重新采集：在工作台操作，或调用 `POST /api/dataagent/semantic/runs`
- 表结构变化的事件已经存在
  （`jiuwenswarm/channels/web/dataagent/semantic/fingerprint.py`），但不包含画像值

**做什么**

1. 比较相邻快照，或者与某个基线快照比较画像值
2. 阈值策略：对比固定阈值与按字段自适应阈值的效果
3. 影响面：发生变化的表被哪些指标使用（`dwcli metric-v2 get` 返回的绑定信息）
4. 独立页面：按数据源列出变化、幅度、可能的影响

**需要先说明的设计**：dwcli 目前没有登记采集运行列表（`GET /semantic/runs`），
而现有的读接口一次只读一个快照。读取历史快照大概率要新增一个只读接口并登记路由，
动手前先在 issue 里给出方案。

**结果放哪**：比较结果和说明写进特性自己的存储；是否处理由人决定。

**完成标准**

- 改动测试数据后重新采集，注入的已知变化能被检出
- 没有变化时误报少
- 采样范围不同（例如一次完整采集、一次只采了部分行）不被误判为变化
- 页面能让人一眼看出哪张表、哪个字段、变了多少、影响谁

**起步提示**：至少要有两次采集才能比较。表结构没变时，两次采集之间数据的变化
就体现在画像值上。

### 选题四：SQL 血缘补全与变更影响分析（数据开发）

**要解决的问题**

血缘表和查询接口都已经有了，但血缘边目前只来自任务里两种固定写法的 SQL
（插入式写入和建表即查询），而且用正则解析，遇到 CTE、UNION、子查询解析不了就跳过。
分析过程中执行过的 SQL 不登记血缘。结果是：改一张表之前，没人说得清会影响哪些
指标和分析结论。

**要验证的问题**：用成熟的 SQL 解析库，表级和字段级血缘能做到多高的覆盖率。

**现状**

- 血缘表 `table_lineage` 与 `column_lineage`，DDL 在 `deploy/schema/ddl/`
- 查询：`dwcli lineage table-get --db <库名>`、
  `dwcli lineage column-get --db <库名> --table <表名>`。库名用不带连接信息的裸库名
- 写入：`dwcli lineage table-save`、`dwcli lineage column-save`。写进去就是正式血缘，
  没有「待确认」状态
- 现有解析器：`jiuwenswarm/channels/web/orchestration/lineage/parser.py`
- 项目依赖里已经有 SQL 解析库 sqlglot，现有解析器没有用它

**做什么**

1. 独立的解析模块：用 sqlglot 解析 SQL，得到表级和字段级血缘，按方言适配
2. 扩大来源：分析产物里执行过的 SQL
   （`dwcli analysis session --id <analysis_id>` 返回的任务记录）
3. 对照：现有解析器能处理的简单 SQL，结果应当一致；复杂 SQL 是增量
4. 变更影响分析：改一张表或一个字段，会影响哪些指标绑定
   （`dwcli metric-v2 get`）、哪些分析证据
5. 独立页面展示血缘与影响面

**结果放哪**：第一阶段做只读评估，结果写进特性自己的存储；是否写入正式血缘表，
评审时再定。

**完成标准**

- 在一份带标准答案的 SQL 集上，报告表级与字段级血缘的准确率
- 现有解析器能处理的 SQL，结果一致
- 在一条已知的依赖链上，影响分析的结果正确

**起步提示**：先用仓库自带的示例数据（`examples/data/`）跑通一次分析，
再从分析产物里取 SQL。

### 选题五：证据约束的报告叙事层（数据分析）

**要解决的问题**

每次分析会交付一份 HTML 和 Markdown 报告，报告里的数字和图表都绑定到证据。
但报告只有一个版本：没有面向不同读者的摘要，也不会主动挑出最值得说的几条结论。

**要验证的问题**：怎么让文字既好读，又不偏离数据。

**现状**

- 产物目录是 `<数据目录>/artifact/analysis/<analysis_id>/`，里面有 `report.html`、
  `report.md`、`report_input.json`、`report_spec.json`、`analysis.json`；
  各任务的结果 CSV 在以任务 ID 命名的子目录里
- 数据目录取环境变量 `JIUWENSWARM_DATA_DIR`，默认是 `~/.dataswarm`
- 读取分析记录用 `dwcli analysis session --id <analysis_id>`；分页读取证据用
  `dwcli analysis runtime` 的 `read-results` 动作
- 数字校验在 `jiuwenswarm/channels/web/dataagent/analysis/report_numbers.py`

**做什么**

1. 输入只取已交付报告的结构化内容与证据文件
2. 挑出最值得说的几条结论，并给出入选理由
3. 做出面向管理层、业务负责人、分析师的三个版本
4. 第一阶段只产出 Markdown 与 HTML

**完成标准**

- 生成的每一个数字都能回溯到证据，没有依据的数字为零
- 三个版本之间，关键结论不丢失、不矛盾
- 请几位读者评审可读性，并记录反馈

**起步提示**：分析会话里只能发送通过校验的 `report.html` 和 `report.md`，
幻灯片等其他格式先不做。文字里的数字沿用报告现有的数字校验机制。

---

## 7. 评审看什么

1. **可用**：在干净环境里按说明能跑通
2. **验证**：有对应的测试，有实测数字
3. **文档**：`SKILL.md` 只写行为指令；新增的接口有参数说明
4. **补丁**：只包含本次改动，不含依赖目录、缓存文件和凭据
5. **数据**：没有硬编码的密码或令牌；测试数据是虚构的
