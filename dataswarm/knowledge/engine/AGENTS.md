# 数据知识引擎的业务代码（dataswarm/knowledge/engine/）

DataSwarm 数据知识引擎的业务部分：数据接入、分析运行时、语义/指标/术语/知识、召回、工作空间、治理。进程部分（入口、请求分发、启动流程）在同级目录 `../service/`。细节跳转到就近的 `AGENTS.md` 与 `docs/specs/`。

这个包与基座的 `jiuwenswarm` 同级，是 DataSwarm 自己的代码。基座不修改它，它也不引用基座的任何代码：数据目录自己定位（`common/paths.py`），模型配置读自己的配置文件（`common/config.py`），向量嵌入用自己的客户端。它与基座只通过两样东西衔接：共用的数据目录，以及进程之间的 HTTP 调用。`tests/unit_tests/knowledge_engine/test_guard_layout.py` 守住这条边界。

## 定位

知识引擎要做独立的知识与本体能力：数据接入、语义、指标、术语、本体、知识、工作空间以及分析运行时都是面向任意接入方的通用能力，不绑定某个宿主或展示形态。针对特定宿主（如 jiuwenswarm）的展示适配与会话适配放在独立定制模块，不进入引擎核心代码；定制模块在目录和职责上独立，可以引用引擎内部模块，引擎核心不反向依赖定制模块。

## 子域地图

| 子域 | 职责 | 关联 spec |
|---|---|---|
| `analysis/` | 分析运行时、规划/预算/证据/报告/追踪 | S02 / S03 / S04 / S09 / S13 |
| `semantic/` | 语义快照、关联、变更传播、发布资格 | S05 / S08 |
| `release/` | 语义 Release 模型：语义制品、安装、Binding/refs/重试、发布/导入导出和 active 指针 | S18 |
| `tasks/` | 通用异步任务与制品：导入上传/finalize、导出 artifact、租约 fencing、过期与孤儿回收 | S18 |
| `sessions/` | 产品会话绑定：`session_id → workspace + release` 的固定、补绑与墓碑 | S19 |
| `metrics/` | 指标定义、导入、发布、版本、编译 | S05 |
| `glossary/` | 术语表与有效关联 | S05 |
| `knowledge/` | 文档上传/清洗/抽取/发布 | S06 |
| `workspace/` | 工作空间元数据与归属 | S08 |
| `datasource/` | 数据源登记、解析、只读访问；`context.py` 提供独立 CLI 使用的公共空间/源描述 | S03 / S08 |
| `sql/`、`databases/` | SQL 查询与预检、库表浏览 | S03 |
| `access/` | 接入模块：连接器、连接串处理、方言、业务数据读取、数据库连接层。打开业务库连接的代码只在这里 | S03 |
| `storage/` | 存储适配端口与本地实现：内容寻址对象存储，供 Release 内容对象与企业共享存储替换 | S18 |
| `common/` | 公共模块：元库访问层、建表脚本、工作空间上下文、时间工具。见 `common/AGENTS.md` | S08 / S11 |
| `dashboard/` | 看板 | S11 |
| `governance/` | 治理（巡检） | — |
| `jobs.py` | 后台定时循环：每日画像采集、删源后的索引清理、术语库对账、异步任务 worker 与制品/孤儿回收 | S08 / S18 |

表里各个子目录的细节写在该目录下的 `AGENTS.md` 里，改动之前先读对应的那一份。HTTP 接口不在 `engine/` 里：全部是 `/v1` 接口，路由、请求/响应声明和错误翻译在 `../service/v1/domains/<域>.py`，这个目录只放业务实现。

## 调用链（主链路）

```
data_entry 能力选择（S01）
  → analysis_runtime_rail 装配（S02）
  → start/context 公共召回（S07）
  → submit-plan 规划校验（S02）
  → dispatch → 隔离 worker（S02）
  → 指标编译 / LLM SQL → 只读执行（S03 / S05）
  → 证据/计算/验收（S04）
  → finish → 报告/追踪（S09）
  → 前端工作台/追踪（S14）
```

## 本地铁律

1. 不引用基座的代码（不 `import jiuwenswarm.…`），也不直接读写基座的 `config.yaml`。确实需要基座的能力时，先看能不能改成通过 HTTP 调用基座的进程；做不到再提交讨论。
2. 产品对用户的数据库只读：不提供建表、改表、写入数据的能力。
3. 业务读取统一走 `datasource/access.py`，**必须显式 `source_id`**；`db_ref` 只做一致性校验（S03/S08）。
4. 打开业务库连接的代码只出现在 `access/`；连接器的实现只在接入层（`access/` 和数据源登记 `datasource/`）里引用，其余模块通过接入接口取数。
5. 元库是 MySQL/SQLite 双方言，禁用 Doris 特有语法；DDL 唯一真相源在 `deploy/schema/ddl/`（S11）。
6. 语义发布/影响传播在**同一元库事务**内完成，失败整体回滚（S05/S08）。
7. 报告/追踪/页面**只读**，不为补资料重新取数或运行模型（S09/S14）。
8. 变化信息只追加末尾，历史发送后不改写；工具 schema 与稳定 system 不随阶段变（S13）。

## 改哪里，验证哪里

| 改动 | 主要验证位置 |
|---|---|
| 分析运行时/规划/预算/worker | `tests/unit_tests/dataagent/test_analysis_task_execution.py`、`test_analysis_query_sharing.py`、`test_analysis_review_findings.py` |
| 计算与流程边界、报告证据 | `test_analysis_runtime_regressions.py`、`test_report_contract.py` |
| SQL 只读/连接器 | `test_readonly_query_ast.py`、`tests/unit/channel/test_duckdb_warehouse.py` |
| 召回与知识/字段资料 | `tests/unit_tests/web/test_analysis_recall.py`、`test_analysis_shortcut.py`、`test_analysis_knowledge_flow.py` |
| 语义发布/影响/多源 | `test_semantic_availability.py`、`test_workspace_context.py` |
| 知识入库 | `test_knowledge_extraction_retry.py`、`test_document_cleaning.py`、`test_document_import_guardrails.py`、`test_knowledge_extraction_jobs.py` |
| 代码放在哪里、谁引用谁 | `tests/unit_tests/knowledge_engine/`（守护测试） |

## 文档同步

改契约/不变量/公共 API 时同步修订对应 `docs/specs/S_*`；`feat` 走三连提交（代码 → 测试 → 文档）。归档约束见 `docs/AGENTS.md`。
