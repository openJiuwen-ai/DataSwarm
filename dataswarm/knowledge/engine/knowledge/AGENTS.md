# 业务知识库（dataswarm/knowledge/engine/knowledge/）

管理从文档和数据结构里得到的业务知识：规则、示例、字段映射和术语候选。知识先作为「候选」保存，经过审核之后发布，发布之后才能被分析和召回复用。规约见 `docs/specs/S_06`（知识库与文档入库）。

## 模块构成

| 关注点 | 入口 |
|---|---|
| 接口 | HTTP 路由在 `../../service/v1/domains/knowledge.py`：候选的列出与评审、文档入库与抽取、已退役条目清理、派生任务；抽取模型设置是实例级的 `GET`/`PUT`/`DELETE /v1/settings/knowledge-extraction` 及连接测试 `POST /v1/settings/knowledge-extraction:test`（在 `../../service/v1/domains/settings.py`，连接测试由 `extraction_llm.test_extraction_connection` 发起一次最小模型调用） |
| 评审列表投影 | `review_projection.py`：冲突、待决策标记、语义对齐建议、适用范围失效和分组的纯计算，不读请求、不写响应；`/v1` 知识接口和测试调用 |
| 候选的保存与审核 | `store.py`：候选的增删改查、状态流转、审计事件。表是 `dw_business_knowledge` 和 `dw_knowledge_events`。`payload.py` 规定规则和映射的内容结构，`names.py` 统一候选的检索名称 |
| 已退役知识的清理 | `retention.py`：按保留天数清理已退役的候选，默认保留 90 天 |
| 发布之前的检查 | `publication.py`：证据是否仍然有效，引用的表、列和指标是否存在；把发布的内容投影到图 |
| 文档入库 | `documents.py`：上传、解析、列出、删除文档，表是 `dw_knowledge_documents`。`document_cleaning.py`、`document_limits.py`、`pdf_bounded_parser.py` 负责清洗文本、限制文件大小和解析开销 |
| 从文档抽取候选 | `extraction_jobs.py`（后台任务队列）、`extraction_admission.py`（抽取成本确认）、`extraction_llm.py`（调用模型）、`scope_suggestions.py`、`landing.py` |
| 从数据结构派生候选 | `schema_candidates.py`（不调用模型，按表和列的名字生成候选）、`schema_enrichment.py`（调用模型补充定义和别名）、`derivation_job_store.py`（派生任务的状态，表是 `dw_knowledge_derivation_jobs`） |
| 与已有知识的关系 | `conflict_judge.py`：判断一条候选和已有的条目是重复、相关还是不同 |
| 供分析使用 | `retrieval.py`、`selection.py`、`expansion.py`：按问题找出已发布并且适用的知识。`roads.py` 是召回结果的公共结构 |
| 手动规则关系 | `selection.visible_assets` 经 `semantic.workbench.apply_relation_scopes` 读侧叠加当前 applies 目标，原发布正文/范围不变；计划与最终材料重检沿用同一投影（S07/F07） |
| 数据源变化之后 | `lifecycle.py`：数据源更换绑定之后，原来数据源上的后台任务作废 |

## 调用链

```
文档入库
  上传或选择文件 → documents.parse（检查大小、类型和所在目录，清洗文本）
    → 提交抽取任务 extraction_jobs.submit_extraction（请求立即返回）
    → 后台线程逐份调用模型，抽出候选 → 候选保存为「待审核」

从数据结构派生
  登记或绑定数据源之后 → schema_enrichment.submit
    → 先按表和列的名字生成候选（不调用模型）
    → 像业务对象的表另生成一条绑定到整张表的候选
    → 再调用模型逐表补充定义和别名（只改写没有人处理过的候选）

审核与发布
  store.transition（approve / publish / retire）
    → publish：检查冲突和待澄清的关系 → publication.validate_publication → 保存并投影
```

## 本地铁律

1. 已发布的知识不能修改，要修改就新建一个候选版本；审核过程中的事件只追加，不改写。（数据完整性的设计约定）
2. 没有审核结论时不能发布：存在没有处理的同名冲突，或者还有待澄清的关系时，`publish` 会被拒绝。（审核门禁的设计约定）
3. 证据必须和原文对得上：从文档得到的知识，发布时检查引用的证据片段仍然和文档内容一致；从数据结构得到的知识，要指明来源的表和列；绑定整张表的表级候选只需要指明表。（证据完整性的设计约定）
4. 知识抽取不产生指标。指标要先在指标系统（`../metrics/`）里建模并发布。（产品决定）
5. 后台任务不能覆盖人处理过的候选。（设计约定）
6. 调用模型统一使用 `extraction_llm.py` 里的客户端，它是整个引擎共用的一份实现。（设计约定）
7. 后台任务在独立的线程里运行时，要按提交时记下的工作空间重新设置上下文（`../common/workspace_context.py` 的 `set_current`），处理完再恢复。线程里不会自动带上请求的工作空间。（设计约定）

## 当前的行为

这一节描述代码目前怎么做，不是产品层面的约束。扩展功能时可以调整；调整之后更新这一节和对应的设计规约。

- 知识有五种类型：规则、示例、映射、术语、指标。候选的状态有：待审核（candidate）、已批准（approved）、已发布（published）、已退役（retired）、已过时（outdated）。`publish` 允许直接从待审核发布。
- 个人版本体工作台通过 `clone_candidate` 新建规则/映射/示例修订，支持 published/outdated。新修订启用时在发布事务中退役其明确 supersedes 的当前版本；旧候选不能替换更新版本。结构化编辑仍经过 payload/scope 校验（S05/F07）。
- 模型派生只改写没有人处理过的候选，也就是状态为待审核、没有被修改过、也没有被深化过的候选。
- 分析链固定在某个 Release 时（`engine/release/context.py`），`store.list_assets/get_asset` 透明改读 Release 的 `knowledge_assets` 内容；知识检索向量缓存作用域在固定版本下包含 `release_id`（`business-knowledge-{kind}-{release_id}`）；固定上下文之外保持活表行为。
- 文档抽取和派生深化默认使用对话的主模型，也可以为它们单独指定模型（环境变量，或者 `knowledge.yaml` 里的 `knowledge_extraction` 设置）。
- 文档抽取和知识派生都是提交之后立即返回。派生任务的状态每次变化都写进元数据库，进程重启之后可以读回；重启之前没有跑完的任务，读回时记为失败并注明被中断。
- 上传的文档放在导入目录里，单个文件不超过 30 MiB。解析 PDF、DOCX 时限制解压之后的大小，超过限制时拒绝并说明原因。
- 从数据结构派生时，L1（不调用模型）只派生时间维度占位候选和像业务对象的表级实体候选；普通文本列不再生成占位，深化时由模型从表结构中选择并定义业务列，模型给出定义才创建候选。表级实体候选的规则：这张表有标识列，除标识和技术列之外至少有一列有业务含义，并且表名不像临时、备份、日志或归档表。数据源配置 `derive_entities` 可以关闭表级实体派生，默认开启。模型在同一次逐表调用里为表级实体命名并给出定义；没有定义的候选保留模板原文，不自动发布。
- 深化提示词超字符预算时按列拆成多批调用模型，不丢弃列；单批内先降级样例再截断列名/类型并标记 `truncated`。

## 改哪里，验证哪里

| 改动 | 主要验证位置 |
|---|---|
| 候选的保存、审核、发布 | `tests/unit_tests/dataagent/test_business_knowledge.py` |
| `/v1` 接口 | `tests/unit_tests/knowledge_engine/v1/test_edke_v1_knowledge.py` |
| 文档上传、解析、大小限制 | `tests/unit_tests/dataagent/test_document_import_guardrails.py`、`test_document_cleaning.py` |
| 后台抽取、成本确认 | `tests/unit_tests/dataagent/test_knowledge_extraction_jobs.py`、`test_knowledge_extraction_retry.py` |
| 调用模型的客户端 | `tests/unit_tests/dataagent/test_extraction_llm.py` |
| 从数据结构派生 | `tests/unit_tests/dataagent/test_schema_candidates.py`、`test_schema_enrichment.py`、`test_knowledge_schema_enrichment_scale.py`、`test_knowledge_schema_enrichment_timeout.py` |
| 和已有知识的关系判定 | `tests/unit_tests/dataagent/test_knowledge_conflict_ladder.py` |
| 分析时怎么使用知识 | `tests/unit_tests/web/test_analysis_knowledge_flow.py` |

## 文档同步

改文档入库、抽取或派生流程时，同步修订 `docs/specs/S_06`；改候选的状态、发布条件或适用范围时，同步修订 `docs/specs/S_05`。提交方式见 `docs/AGENTS.md`。
