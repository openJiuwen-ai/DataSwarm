# Release 作用域图适配与向量索引隔离（G7 第二批）

## 元信息

| 项 | 值 |
|---|---|
| 日期 | 2026-12-25 |
| 范围 | `dataswarm/knowledge/engine/semantic/{graph.py,semantica.py,vector_store.py,service.py}`、`analysis/recall.py`、`analysis/graph_expand.py`（固定版本降级行为校验）、`knowledge/retrieval.py`、`glossary/sync.py`、`metrics/graph_projection.py`、`knowledge/publication.py`、模块指南与测试 |
| 测试基线 | 新增用例 9 项（`test_semantica_read.py` 5、`test_semantic_vector_store.py` 1、`test_release_scope_isolation.py` 3）全部通过；语义/术语相关 dataagent 套件 397 项、v1 全量 + 目录守护 672 项、web 召回/图/固定版本 5 个套件 66 项通过；`ruff`/`mypy` 改动文件零新增告警 |
| Refs | 设计 `docs/企业版v2/OntoNexus/04-存储与异步任务.md` §1/§3；spec [S05](../specs/S_05_semantic-layer-and-metrics.md)、[S07](../specs/S_07_recall-and-ranking.md)、[S18](../specs/S_18_ontology-release-model.md)；前置 [F_39](F_39_storage-adapters-and-release-scoped-vectors.md) |

## 背景

G7 第一批交付了对象存储端口与术语版本内向量索引，但图适配器仍只按 namespace 字符串隔离、节点/边不带显式作用域属性；固定 Release 下的分析召回仍可能读取 Working Copy 的 schema 向量索引，指标/知识两条嵌入缓存的作用域也未包含 `release_id`。设计 04 §1 要求图节点/边必须标记 `workspace_id + release_id`，读侧在 Repository/适配器层显式验证作用域，禁止跨 Release/Workspace 回退，索引未就绪时按功能降级。

## 决策

1. **图投影携带显式作用域属性。** `GraphProjection` 增加 `workspace_id`/`release_id`（Working Copy 图的 `release_id` 为空串）；`stamp_scope` 在发布前把两个属性写入所有节点属性与投影内边属性。物理采集、术语、指标、知识四类投影的调用方写入 `workspace_id`，指标/知识跨 namespace 边同样携带作用域属性；Neo4j 跨边直写对原始类型属性追加 `SET r.<key> = $prop_<key>`（关系类型和属性名仍走白名单校验），保持既有纯 id 匹配 Cypher 形状不变。
2. **读侧显式按作用域过滤。** `SemanticaAdapter.read_neighbors` 增加 `workspace_id`/`release_id` 可选过滤：InMemory 适配器以两端节点属性校验；Neo4j 适配器在 Cypher 追加两端节点的 `workspace_id`/`release_id` 条件并在 Python 侧兜底过滤。未标记作用域的历史节点不会命中带作用域过滤的读取；不传作用域保持既有读行为兼容。
3. **固定 Release 不读 Working Copy 语义向量索引。** `semantic/vector_store.recall` 检测 `release.context.current()`：固定版本返回空表与 warning（`semantic_vector_release_index_missing`；工作空间不一致为 `semantic_vector_release_scope_mismatch`），不打开 Working Copy 索引，调用方按既有降级矩阵退回词法通道。
4. **嵌入缓存作用域按 Release 隔离。** 分析指标向量缓存由固定 `metric-head` 改为固定版本下 `metric-{release_id}`（未固定仍 `metric-head`）；知识检索向量缓存固定版本下为 `business-knowledge-{kind}-{release_id}`。文档内容仍来自 Release 固定内容，缓存文件/内存键互不干扰，避免跨版本复用缓存。
5. **固定 Release 图扩展继续按降级处理。** `graph_expand` 在固定上下文不读取跟随 Working Copy 的外部图投影（`graph_status=not_required`、`graph_path=metadata_fallback`），跨层边只走元数据库推导；版本内图索引未建时不制造跨版本回退。

## 拒绝的方案

- **继续只在 namespace 字符串里编码作用域。** 设计 04 明确不能依赖文件路径/Neo4j database 名称隐含隔离；读侧显式校验节点属性才能在共享图上阻断跨 Workspace/Release 读取。
- **固定 Release 下继续读 Working Copy schema 向量索引。** 索引由最新快照/Working Copy 构建，跨版本复用会污染归因；按设计「索引未就绪只降级依赖功能」返回空结果与 warning，不回退。
- **把 Release 图/语义向量索引在发布时同步构建。** 派生索引可重建且不进入 Release digest，构建成本高；当前先完成端口隔离、读侧作用域校验与降级，图/语义向量的版本内构建留待后续运维批次。
- **作用域过滤设为必填导致既有调用全改。** 保留不传作用域时的兼容读，生产固定版本与作用域敏感路径显式传入；守护测试覆盖跨作用域拒绝。

## 验证

- `pytest tests/unit_tests/dataagent/test_semantica_read.py -q`（14 项）：InMemory 发布标记与作用域过滤、跨 namespace 边作用域、GraphBuilder 发布作用域属性、GraphBuilder 读侧 Cypher/Python 过滤、GraphBuilder 跨边作用域属性。
- `pytest tests/unit_tests/dataagent/test_semantic_vector_store.py -q`：新增固定 Release 降级不读 Working Copy 索引、跨工作空间作用域不一致 warning。
- `pytest tests/unit_tests/knowledge_engine/v1/test_release_scope_isolation.py -q`（3 项）：指标/知识向量缓存按 release_id 隔离、固定版本图扩展跳过 Working Copy 图。
- `pytest tests/unit_tests/dataagent/test_semantic_*.py tests/unit_tests/dataagent/test_semantica_read.py tests/unit_tests/dataagent/test_glossary_{sync,recall,recall_scope,db}.py tests/unit_tests/dataagent/test_graph_settings.py -q`：397 项通过。
- `pytest tests/unit_tests/knowledge_engine/v1 tests/unit_tests/knowledge_engine/test_guard_layout.py -q`：672 项通过。
- `pytest tests/unit_tests/web/test_analysis_release_pin.py tests/unit_tests/web/test_analysis_graph_expand.py tests/unit_tests/web/test_metrics_graph_projection.py tests/unit_tests/web/test_analysis_recall.py tests/unit_tests/web/test_analysis_knowledge_flow.py -q`：66 项通过。

## 已知遗留

1. **Release 作用域图与语义向量索引构建**：当前适配器具备显式作用域标记/过滤与固定版本降级，但尚未在发布/导入时构建版本内图/语义向量索引（固定版本依赖这些索引的功能按降级处理）；企业共享图/向量适配器契约随企业部署阶段补齐。
2. **企业 Graph/Vector 适配器契约测试**：本机 InMemory/Neo4j 适配器已覆盖作用域读写；企业共享图谱集群与共享对象存储索引布局需按其部署接口实现同一 `SemanticaAdapter`/`ObjectStore` 及向量端口契约。
