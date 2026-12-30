# 旧地址 → `/v1` 接口映射表

> 本文件由 `scripts/dataswarm/edke_contract.py` 从接口登记生成，不要手工修改。
> 「取代的旧地址」写在每个 `/v1` 接口的 `legacy` 声明里；退役清单在
> `dataswarm/knowledge/service/v1/retired.py`。

共 173 条映射、12 条退役。
一条旧接口拆成多个 `/v1` 接口时（例如按请求体里的 `action` 拆分），旧地址会在多行里出现。

## 接手的旧地址

| 旧地址 | `/v1` 接口 | operationId | 用途 |
|---|---|---|---|
| `POST /api/dataagent/analysis/runtime` | `POST /v1/workspaces/{workspace_id}/analyses` | `startAnalysis` | 登记用户的原始问题并开始一次分析 |
| `POST /api/dataagent/analysis/runtime` | `GET /v1/workspaces/{workspace_id}/analyses/{analysis_id}` | `getAnalysis` | 读取一个分析的只读任务与上下文 |
| `POST /api/dataagent/analysis/runtime` | `POST /v1/workspaces/{workspace_id}/analyses/{analysis_id}:compute-results` | `computeResultsAnalysis` | 用完整的已存结果做父级计算 |
| `POST /api/dataagent/analysis/runtime` | `POST /v1/workspaces/{workspace_id}/analyses/{analysis_id}:context` | `contextAnalysis` | 取回公共召回材料 |
| `POST /api/dataagent/analysis/runtime` | `POST /v1/workspaces/{workspace_id}/analyses/{analysis_id}:dispatch` | `dispatchAnalysis` | 按依赖和并发上限派发计划里的任务 |
| `POST /api/dataagent/analysis/runtime` | `POST /v1/workspaces/{workspace_id}/analyses/{analysis_id}:fetch-prepare` | `fetchPrepareAnalysis` | 取回一个任务的取数准备 |
| `POST /api/dataagent/analysis/runtime` | `POST /v1/workspaces/{workspace_id}/analyses/{analysis_id}:finish` | `finishAnalysis` | 汇总证据并交付报告 |
| `POST /api/dataagent/analysis/runtime` | `POST /v1/workspaces/{workspace_id}/analyses/{analysis_id}:read-results` | `readResultsAnalysis` | 按读取请求批量读取已有的结果文件，不执行 SQL |
| `POST /api/dataagent/analysis/runtime` | `POST /v1/workspaces/{workspace_id}/analyses/{analysis_id}:review-core` | `reviewCoreAnalysis` | 保存首轮综合答案和对必要缺口的判断 |
| `POST /api/dataagent/analysis/runtime` | `POST /v1/workspaces/{workspace_id}/analyses/{analysis_id}:run` | `runAnalysis` | 收取在途任务的执行结果 |
| `POST /api/dataagent/analysis/runtime` | `POST /v1/workspaces/{workspace_id}/analyses/{analysis_id}:step` | `stepAnalysis` | 推进一个任务的一步取数 |
| `POST /api/dataagent/analysis/runtime` | `POST /v1/workspaces/{workspace_id}/analyses/{analysis_id}:submit-plan` | `submitPlanAnalysis` | 提交意图和分析计划；意图保存之后不能修改 |
| `GET /api/dataagent/analysis/sessions` | `GET /v1/workspaces/{workspace_id}/analyses` | `listAnalyses` | 列出工作空间里的分析 |
| `GET /api/dataagent/analysis/sessions/{id}` | `GET /v1/workspaces/{workspace_id}/analyses/{analysis_id}` | `getAnalysis` | 读取一个分析的只读任务与上下文 |
| `POST /api/dataagent/dashboard/cards/{card_id}/render` | `POST /v1/workspaces/{workspace_id}/dashboards/{dashboard_id}/cards/{card_id}:render` | `renderDashboardCard` | 渲染一张卡片 |
| `GET /api/dataagent/dashboard/dashboards` | `GET /v1/workspaces/{workspace_id}/dashboards` | `listDashboards` | 分页列出看板 |
| `POST /api/dataagent/dashboard/dashboards` | `POST /v1/workspaces/{workspace_id}/dashboards` | `createDashboard` | 新建看板 |
| `GET /api/dataagent/dashboard/dashboards/{id}` | `GET /v1/workspaces/{workspace_id}/dashboards/{dashboard_id}` | `getDashboard` | 读取一个看板和它的卡片 |
| `GET /api/dataagent/dashboard/dashboards/{id}/cards` | `GET /v1/workspaces/{workspace_id}/dashboards/{dashboard_id}/cards` | `listDashboardCards` | 列出看板上的卡片 |
| `POST /api/dataagent/dashboard/dashboards/{id}/cards` | `POST /v1/workspaces/{workspace_id}/dashboards/{dashboard_id}/cards` | `createDashboardCard` | 在看板上添加一张卡片 |
| `POST /api/dataagent/dashboard/dashboards/{id}/cards/{card_id}/delete` | `DELETE /v1/workspaces/{workspace_id}/dashboards/{dashboard_id}/cards/{card_id}` | `deleteDashboardCard` | 从看板上删除卡片 |
| `POST /api/dataagent/dashboard/dashboards/{id}/cards/{card_id}/update` | `PATCH /v1/workspaces/{workspace_id}/dashboards/{dashboard_id}/cards/{card_id}` | `updateDashboardCard` | 修改卡片 |
| `POST /api/dataagent/dashboard/dashboards/{id}/delete` | `DELETE /v1/workspaces/{workspace_id}/dashboards/{dashboard_id}` | `deleteDashboard` | 删除看板和它的卡片 |
| `POST /api/dataagent/dashboard/dashboards/{id}/render` | `POST /v1/workspaces/{workspace_id}/dashboards/{dashboard_id}:render` | `renderDashboard` | 渲染看板的全部卡片 |
| `POST /api/dataagent/dashboard/dashboards/{id}/reorder` | `POST /v1/workspaces/{workspace_id}/dashboards/{dashboard_id}/cards:reorder` | `reorderDashboardCards` | 调整看板上卡片的顺序 |
| `POST /api/dataagent/dashboard/dashboards/{id}/update` | `PATCH /v1/workspaces/{workspace_id}/dashboards/{dashboard_id}` | `updateDashboard` | 修改看板 |
| `GET /api/dataagent/dashboard/dimensions` | `GET /v1/workspaces/{workspace_id}/dimensions` | `listDimensions` | 分页列出维度 |
| `POST /api/dataagent/dashboard/dimensions` | `POST /v1/workspaces/{workspace_id}/dimensions` | `createDimension` | 新建维度 |
| `GET /api/dataagent/dashboard/dimensions/{id}` | `GET /v1/workspaces/{workspace_id}/dimensions/{dimension_id}` | `getDimension` | 读取一个维度 |
| `POST /api/dataagent/dashboard/dimensions/{id}/delete` | `DELETE /v1/workspaces/{workspace_id}/dimensions/{dimension_id}` | `deleteDimension` | 删除维度 |
| `POST /api/dataagent/dashboard/dimensions/{id}/update` | `PATCH /v1/workspaces/{workspace_id}/dimensions/{dimension_id}` | `updateDimension` | 修改维度 |
| `GET /api/dataagent/dashboard/dimensions/{id}/values` | `GET /v1/workspaces/{workspace_id}/dimensions/{dimension_id}/values` | `getDimensionValues` | 读取维度的取值 |
| `POST /api/dataagent/dashboard/import-from-report` | `POST /v1/workspaces/{workspace_id}/dashboards:import-from-report` | `importDashboardFromReport` | 从 dw-report 的产出导入看板 |
| `GET /api/dataagent/databases` | `GET /v1/workspaces/{workspace_id}/data-sources/{source_id}/catalog/schemas` | `listSourceSchemas` | 列出一个数据源里的数据库 |
| `GET /api/dataagent/databases/schema-gap` | `GET /v1/workspaces/{workspace_id}/data-sources/{source_id}/catalog:schema-gap` | `analyzeSourceSchemaGap` | 检查数仓的各个分层里是否都有表 |
| `POST /api/dataagent/databases/schema-snapshot` | `POST /v1/workspaces/{workspace_id}/data-sources/{source_id}/catalog/tables:schema-snapshot` | `snapshotSourceSchema` | 一次读取多张表的结构、索引和建表语句 |
| `GET /api/dataagent/databases/search` | `GET /v1/workspaces/{workspace_id}/data-sources/{source_id}/catalog/tables:search` | `searchSourceTables` | 按表名搜索 |
| `GET /api/dataagent/databases/{db}/tables` | `GET /v1/workspaces/{workspace_id}/data-sources/{source_id}/catalog/tables` | `listSourceTables` | 列出一个数据源里的表 |
| `GET /api/dataagent/databases/{db}/tables/{table}` | `GET /v1/workspaces/{workspace_id}/data-sources/{source_id}/catalog/tables/{table}` | `getSourceTable` | 读取一张表的详情：建表语句、列、索引、行数 |
| `GET /api/dataagent/databases/{db}/tables/{table}/preview` | `GET /v1/workspaces/{workspace_id}/data-sources/{source_id}/catalog/tables/{table}/page` | `pageSourceTable` | 分页读取一张表的数据（带偏移） |
| `GET /api/dataagent/datasource/catalog` | `GET /v1/workspaces/{workspace_id}/data-sources/{source_id}/catalog` | `getDataSourceCatalog` | 读取数据源的目录：有哪些 schema 和表（文件源是文件和数据集） |
| `POST /api/dataagent/datasource/create` | `POST /v1/workspaces/{workspace_id}/data-sources` | `createDataSource` | 在工作空间里登记一个数据源 |
| `GET /api/dataagent/datasource/current` | `GET /v1/workspaces/{workspace_id}:context` | `getWorkspaceContext` | 读取指定工作空间的数据源目录：它登记的数据源和元数据库，不含连接配置 |
| `GET /api/dataagent/datasource/current` | `GET /v1/workspaces:current` | `getCurrentWorkspace` | 读取调用方当前生效的工作空间和数据源目录（不含连接信息） |
| `POST /api/dataagent/datasource/delete` | `DELETE /v1/workspaces/{workspace_id}/data-sources/{source_id}` | `deleteDataSource` | 删除数据源，并在同一个事务里处理它对指标和知识的影响 |
| `POST /api/dataagent/datasource/infer` | `POST /v1/workspaces/{workspace_id}/data-sources:infer-schema` | `inferSchema` | 推断一个 CSV 文件（或目录下全部 CSV）的字段结构 |
| `GET /api/dataagent/datasource/list` | `GET /v1/workspaces/{workspace_id}/data-sources` | `listDataSources` | 列出工作空间里登记的数据源 |
| `GET /api/dataagent/datasource/meta` | `GET /v1/workspaces/{workspace_id}:context` | `getWorkspaceContext` | 读取指定工作空间的数据源目录：它登记的数据源和元数据库，不含连接配置 |
| `GET /api/dataagent/datasource/meta` | `GET /v1/workspaces:current` | `getCurrentWorkspace` | 读取调用方当前生效的工作空间和数据源目录（不含连接信息） |
| `GET /api/dataagent/datasource/preview` | `GET /v1/workspaces/{workspace_id}/data-sources/{source_id}/catalog/tables/{table}/preview` | `previewSourceTable` | 读取一张表开头的一段数据，并说明这段数据的范围 |
| `GET /api/dataagent/datasource/probe` | `GET /v1/workspaces/{workspace_id}/data-sources/{source_id}:probe` | `probeDataSource` | 测试一个已登记的数据源当前能否连通 |
| `POST /api/dataagent/datasource/query` | `POST /v1/workspaces/{workspace_id}/data-sources/{source_id}/sql:execute` | `executeSql` | 在数据源上执行一条只读 SQL |
| `POST /api/dataagent/datasource/read` | `GET /v1/workspaces/{workspace_id}/data-sources/{source_id}` | `getDataSource` | 读取数据源的连接能力和 SQL 方言（不含连接配置） |
| `POST /api/dataagent/datasource/read` | `GET /v1/workspaces/{workspace_id}/data-sources/{source_id}/catalog` | `getDataSourceCatalog` | 读取数据源的目录：有哪些 schema 和表（文件源是文件和数据集） |
| `POST /api/dataagent/datasource/read` | `GET /v1/workspaces/{workspace_id}/data-sources/{source_id}/catalog/columns` | `getSourceColumns` | 一次读取数据源里全部表的列 |
| `POST /api/dataagent/datasource/read` | `GET /v1/workspaces/{workspace_id}/data-sources/{source_id}/catalog/tables/{table}/columns` | `getSourceTableColumns` | 读取一张表的列 |
| `POST /api/dataagent/datasource/read` | `GET /v1/workspaces/{workspace_id}/data-sources/{source_id}/catalog/tables/{table}/count` | `countSourceTable` | 统计一张表的行数 |
| `POST /api/dataagent/datasource/read` | `GET /v1/workspaces/{workspace_id}/data-sources/{source_id}/catalog/tables/{table}/preview` | `previewSourceTable` | 读取一张表开头的一段数据，并说明这段数据的范围 |
| `POST /api/dataagent/datasource/read` | `GET /v1/workspaces/{workspace_id}/data-sources/{source_id}/catalog/tables/{table}/values` | `getSourceTableValues` | 读取一张表里若干列的去重取值 |
| `POST /api/dataagent/datasource/read` | `POST /v1/workspaces/{workspace_id}/data-sources/{source_id}/sql:execute` | `executeSql` | 在数据源上执行一条只读 SQL |
| `POST /api/dataagent/datasource/read` | `POST /v1/workspaces/{workspace_id}/data-sources/{source_id}/sql:preview` | `previewSql` | 预检一条 SQL：要执行计划，或只做只读校验 |
| `GET /api/dataagent/datasource/schema` | `GET /v1/workspaces/{workspace_id}/data-sources/{source_id}/catalog/tables/{table}/columns` | `getSourceTableColumns` | 读取一张表的列 |
| `POST /api/dataagent/datasource/test` | `POST /v1/workspaces/{workspace_id}/data-sources:test-connection` | `testDataSourceConnection` | 用表单里填写的连接参数测试连通性（不保存） |
| `GET /api/dataagent/datasource/types` | `GET /v1/data-source-types` | `listDataSourceTypes` | 列出数据源类型、每种类型的表单字段和当前是否可用 |
| `POST /api/dataagent/datasource/update` | `PATCH /v1/workspaces/{workspace_id}/data-sources/{source_id}` | `updateDataSource` | 编辑数据源（密码留空沿用原值） |
| `POST /api/dataagent/glossary/reindex` | `POST /v1/workspaces/{workspace_id}/glossary:reindex` | `reindexGlossary` | 重建术语的两个投影（运维兜底） |
| `GET /api/dataagent/glossary/resolve` | `GET /v1/workspaces/{workspace_id}/glossary:resolve` | `resolveGlossary` | 检索术语：精确别名、向量相似、名称与定义的模糊匹配三路一起查 |
| `GET /api/dataagent/glossary/terms` | `GET /v1/workspaces/{workspace_id}/glossary/terms` | `listGlossaryTerms` | 分页列出术语 |
| `POST /api/dataagent/glossary/terms` | `POST /v1/workspaces/{workspace_id}/glossary/terms` | `createGlossaryTerm` | 新建术语：先和既有术语消歧，再入库并同步投影 |
| `POST /api/dataagent/glossary/terms/import` | `POST /v1/workspaces/{workspace_id}/glossary/terms:import` | `importGlossaryTerms` | 批量导入术语：按名称幂等，单条失败不阻断整批 |
| `GET /api/dataagent/glossary/terms/{id}` | `GET /v1/workspaces/{workspace_id}/glossary/terms/{term_id}` | `getGlossaryTerm` | 读取一个术语 |
| `POST /api/dataagent/glossary/terms/{id}/delete` | `DELETE /v1/workspaces/{workspace_id}/glossary/terms/{term_id}` | `deleteGlossaryTerm` | 废弃术语（软删除） |
| `POST /api/dataagent/glossary/terms/{id}/update` | `PATCH /v1/workspaces/{workspace_id}/glossary/terms/{term_id}` | `updateGlossaryTerm` | 修改术语的名称、定义、别名、归属人或标签 |
| `GET /api/dataagent/knowledge` | `GET /v1/workspaces/{workspace_id}/knowledge/assets` | `listKnowledgeAssets` | 列出知识候选（逐候选、按组、待澄清、待审核） |
| `GET /api/dataagent/knowledge/assets` | `GET /v1/workspaces/{workspace_id}/knowledge/assets` | `listKnowledgeAssets` | 列出知识候选（逐候选、按组、待澄清、待审核） |
| `POST /api/dataagent/knowledge/assets` | `POST /v1/workspaces/{workspace_id}/knowledge/assets` | `createKnowledgeAsset` | 新建一条知识候选 |
| `GET /api/dataagent/knowledge/assets/{id}` | `GET /v1/workspaces/{workspace_id}/knowledge/assets/{asset_id}` | `getKnowledgeAsset` | 读取一条知识候选及其冲突、审计事件和被引用情况 |
| `POST /api/dataagent/knowledge/assets/{id}/clone-candidate` | `POST /v1/workspaces/{workspace_id}/knowledge/assets/{asset_id}:clone` | `cloneKnowledgeAsset` | 以一条已发布或已过时的知识为底稿新建修订候选 |
| `POST /api/dataagent/knowledge/assets/{id}/transition` | `POST /v1/workspaces/{workspace_id}/knowledge/assets/{asset_id}:transition` | `transitionKnowledgeAsset` | 推进一条候选的状态（批准、发布、退役） |
| `POST /api/dataagent/knowledge/assets/{id}/update` | `PATCH /v1/workspaces/{workspace_id}/knowledge/assets/{asset_id}` | `updateKnowledgeAsset` | 修改一条评审中的候选（已发布的知识不可修改，请新建修订） |
| `GET /api/dataagent/knowledge/documents` | `GET /v1/workspaces/{workspace_id}/knowledge/documents` | `listKnowledgeDocuments` | 列出已入库的文档版本 |
| `POST /api/dataagent/knowledge/documents/extract` | `POST /v1/workspaces/{workspace_id}/knowledge/documents:extract` | `extractKnowledgeDocuments` | 提交后台批量抽取（请求立即返回，进度看文档列表） |
| `POST /api/dataagent/knowledge/documents/parse` | `POST /v1/workspaces/{workspace_id}/knowledge/documents:parse` | `parseKnowledgeDocument` | 解析导入目录里的一个文件并登记为文档版本 |
| `POST /api/dataagent/knowledge/documents/upload` | `POST /v1/workspaces/{workspace_id}/knowledge/documents:upload` | `uploadKnowledgeDocument` | 上传一个文档（内容经 Base64 编码）并解析入库 |
| `DELETE /api/dataagent/knowledge/documents/{id}` | `DELETE /v1/workspaces/{workspace_id}/knowledge/documents/{version_id}` | `deleteKnowledgeDocument` | 删除一个文档版本（它产出的候选先退役，审计事件保留） |
| `GET /api/dataagent/knowledge/documents/{id}/candidates` | `GET /v1/workspaces/{workspace_id}/knowledge/documents/{version_id}/candidates` | `getKnowledgeDocument` | 读取一个文档版本（正文、证据片段、解析结构和质量结论） |
| `POST /api/dataagent/knowledge/documents/{id}/candidates/extract` | `POST /v1/workspaces/{workspace_id}/knowledge/documents/{version_id}:extract` | `extractKnowledgeDocument` | 同步抽取一个文档版本的知识候选 |
| `DELETE /api/dataagent/knowledge/extraction-config` | `DELETE /v1/settings/knowledge-extraction` | `clearKnowledgeExtractionSettings` | 清除知识抽取专用的模型配置，回落到对话主模型 |
| `GET /api/dataagent/knowledge/extraction-config` | `GET /v1/settings/knowledge-extraction` | `getKnowledgeExtractionSettings` | 读取知识抽取专用的模型配置 |
| `POST /api/dataagent/knowledge/extraction-config` | `PUT /v1/settings/knowledge-extraction` | `replaceKnowledgeExtractionSettings` | 保存知识抽取专用的模型配置 |
| `POST /api/dataagent/knowledge/retired/purge` | `POST /v1/workspaces/{workspace_id}/knowledge/retired:purge` | `purgeRetiredKnowledgeAssets` | 物理清理已退役的条目（审计事件保留） |
| `GET /api/dataagent/knowledge/retired/sources` | `GET /v1/workspaces/{workspace_id}/knowledge/retired/sources` | `listRetiredKnowledgeSources` | 按来源文档聚合已退役的条目（供按文档清理） |
| `POST /api/dataagent/knowledge/schema-enrichment/cancel` | `POST /v1/workspaces/{workspace_id}/knowledge/schema-enrichment:cancel` | `cancelKnowledgeDerivation` | 请求取消运行中的知识派生任务（当前表完成后停止） |
| `POST /api/dataagent/knowledge/schema-enrichment/run` | `POST /v1/workspaces/{workspace_id}/knowledge/schema-enrichment:run` | `runKnowledgeDerivation` | 提交或重试知识派生任务（按表列名字派生候选，再由模型补充定义） |
| `GET /api/dataagent/metrics/embedding-config` | `GET /v1/settings/embedding` | `getEmbeddingSettings` | 读取向量服务配置（不返回密钥） |
| `POST /api/dataagent/metrics/embedding-config` | `PUT /v1/settings/embedding` | `replaceEmbeddingSettings` | 替换向量服务配置 |
| `POST /api/dataagent/metrics/embedding-config/test` | `POST /v1/settings/embedding:test` | `testEmbeddingSettings` | 用提交的向量服务配置做一次连接测试，不保存 |
| `POST /api/dataagent/metrics/v2/concept-map/{id}/confirm` | `POST /v1/workspaces/{workspace_id}/metrics/concept-maps/{mapping_id}:confirm` | `confirmMetricMapping` | 确认或驳回一条候选业务映射；只有确认过的映射才进入正式投影 |
| `POST /api/dataagent/metrics/v2/explore` | `POST /v1/workspaces/{workspace_id}/metrics:explore` | `exploreMetrics` | 受控探索：由模型在表结构子图的范围内生成 SQL（不执行） |
| `GET /api/dataagent/metrics/v2/health` | `GET /v1/workspaces/{workspace_id}/metrics/health` | `getMetricHealth` | 读取指标语义层的可用状态：有没有语义快照、具备哪些能力、当前批次的投影状态 |
| `GET /api/dataagent/metrics/v2/metrics` | `GET /v1/workspaces/{workspace_id}/metrics` | `listMetrics` | 分页列出指标：身份、当前修订摘要、修订数和是否已发布 |
| `POST /api/dataagent/metrics/v2/metrics` | `POST /v1/workspaces/{workspace_id}/metrics` | `createMetric` | 新建指标：身份、第一个修订和可选的物理绑定 |
| `GET /api/dataagent/metrics/v2/metrics/{key}` | `GET /v1/workspaces/{workspace_id}/metrics/{metric_key}` | `getMetric` | 读取指标详情和修订历史 |
| `GET /api/dataagent/metrics/v2/metrics/{key}/context` | `GET /v1/workspaces/{workspace_id}/metrics/{metric_key}/context` | `getMetricContext` | 读取指标的语义上下文：口径、依赖和涉及的表结构（Release 固定版本或当前生效批次） |
| `POST /api/dataagent/metrics/v2/metrics/{key}/delete` | `DELETE /v1/workspaces/{workspace_id}/metrics/{metric_key}` | `deleteMetric` | 删除指标及其修订、绑定和候选映射 |
| `POST /api/dataagent/metrics/v2/metrics/{key}/revisions` | `POST /v1/workspaces/{workspace_id}/metrics/{metric_key}/revisions` | `createMetricRevision` | 为指标新建一个修订（口径变更的唯一入口） |
| `GET /api/dataagent/metrics/v2/metrics/{key}/terms` | `GET /v1/workspaces/{workspace_id}/metrics/{metric_key}/terms` | `listMetricTerms` | 列出指标已经绑定的业务术语 |
| `POST /api/dataagent/metrics/v2/metrics/{key}/terms` | `POST /v1/workspaces/{workspace_id}/metrics/{metric_key}/terms:bind` | `bindMetricTerm` | 把指标绑定到一个业务术语（点选即确认，不需要再确认一轮） |
| `POST /api/dataagent/metrics/v2/metrics/{key}/terms` | `POST /v1/workspaces/{workspace_id}/metrics/{metric_key}/terms:unbind` | `unbindMetricTerm` | 解除指标与一个业务术语的绑定 |
| `POST /api/dataagent/metrics/v2/metrics/{key}/update` | `PATCH /v1/workspaces/{workspace_id}/metrics/{metric_key}` | `updateMetric` | 修改指标的名称、描述或负责人（口径的变更请新建修订） |
| `POST /api/dataagent/metrics/v2/ossie/import` | `POST /v1/workspaces/{workspace_id}/metrics:import-ossie` | `importOssieModel` | 导入 Ossie 语义模型：落库为候选修订、物理绑定和候选业务映射 |
| `POST /api/dataagent/metrics/v2/query` | `POST /v1/workspaces/{workspace_id}/metrics:query` | `queryMetrics` | 按结构化的查询规格取数：确定性地编译成 SQL，校验之后执行（或者只编译）；口径取自 Release 固定版本或当前生效批次 |
| `GET /api/dataagent/metrics/v2/query-log` | `GET /v1/workspaces/{workspace_id}/metrics/query-log` | `listMetricQueries` | 分页列出最近的指标查询追溯记录 |
| `POST /api/dataagent/metrics/v2/query-log/{id}/feedback` | `POST /v1/workspaces/{workspace_id}/metrics/query-log/{query_id}:feedback` | `recordMetricQueryFeedback` | 记录对一次查询结果的反馈；verified 的权威查询会固化成可复用的 SQL |
| `GET /api/dataagent/metrics/v2/recall` | `GET /v1/workspaces/{workspace_id}/metrics/recall` | `recallMetrics` | 按问题召回已发布的指标定义 |
| `GET /api/dataagent/metrics/v2/releases` | `GET /v1/workspaces/{workspace_id}/metrics/releases` | `listMetricReleases` | 分页列出指标发布批次 |
| `POST /api/dataagent/metrics/v2/releases/publish` | `POST /v1/workspaces/{workspace_id}/metrics/releases:publish` | `publishMetricRelease` | 把一批修订发布成新的指标发布批次，并投影到语义图 |
| `GET /api/dataagent/semantic/browse` | `GET /v1/workspaces/{workspace_id}/semantic/browse` | `browseSemantic` | 浏览已发布的语义对象：图、文档、表、字段、字段画像和维值 |
| `POST /api/dataagent/semantic/field-context` | `POST /v1/workspaces/{workspace_id}/semantic/field-context` | `readSemanticFieldContext` | 读取选定字段的资料：已发布的画像、维值和语义版本 |
| `GET /api/dataagent/semantic/graph-config` | `GET /v1/settings/graph` | `getGraphSettings` | 读取图谱服务配置（不返回密码） |
| `POST /api/dataagent/semantic/graph-config` | `PUT /v1/settings/graph` | `replaceGraphSettings` | 替换图谱服务配置 |
| `POST /api/dataagent/semantic/graph-config/test` | `POST /v1/settings/graph:test` | `testGraphSettings` | 用提交的图谱服务配置做一次连接测试，不保存 |
| `GET /api/dataagent/semantic/joins` | `GET /v1/workspaces/{workspace_id}/semantic/joins` | `listSemanticJoins` | 列出数据源最新已发布快照里的表关联（含人工确认的结果；Release 固定版本或实时） |
| `POST /api/dataagent/semantic/joins/confirm` | `POST /v1/workspaces/{workspace_id}/semantic/joins/{join_node_id}:confirm` | `confirmSemanticJoin` | 人工确认或否定一条表关联 |
| `GET /api/dataagent/semantic/runs` | `GET /v1/workspaces/{workspace_id}/semantic/runs` | `listSemanticRuns` | 列出结构采集任务 |
| `POST /api/dataagent/semantic/runs` | `POST /v1/workspaces/{workspace_id}/semantic/runs` | `startSemanticRun` | 发起一次结构采集：读取数据源的物理结构，比较变化，发布快照并传播影响 |
| `GET /api/dataagent/semantic/runs/{id}` | `GET /v1/workspaces/{workspace_id}/semantic/runs/{run_id}` | `getSemanticRun` | 读取一个结构采集任务 |
| `GET /api/dataagent/semantic/value-matches` | `GET /v1/workspaces/{workspace_id}/semantic/value-matches` | `matchSemanticValues` | 在数据源的维值字典里找出问题中出现的取值 |
| `GET /api/dataagent/semantic/vector-recall` | `GET /v1/workspaces/{workspace_id}/semantic/vector-recall` | `recallSemanticVectors` | 按意思召回与问题相近的表和字段（向量通道） |
| `GET /api/dataagent/semantic/workbench` | `GET /v1/workspaces/{workspace_id}/semantic/workbench` | `getSemanticWorkbench` | 读取本体工作台：业务目录、实体结构与物理映射、业务关系和领域视图 |
| `POST /api/dataagent/semantic/workbench` | `PATCH /v1/workspaces/{workspace_id}/semantic/workbench` | `updateSemanticWorkbench` | 修改本体工作台：保存实体、视图、关系，新建、修订或启用知识，移除视图或手动关系 |
| `POST /api/dataagent/semantic/workbench` | `GET /v1/workspaces/{workspace_id}/semantic/workbench:history` | `readSemanticWorkbenchHistory` | 读取本体工作台的修改历史 |
| `POST /api/dataagent/semantic/workbench` | `POST /v1/workspaces/{workspace_id}/semantic/workbench:inspect-usage` | `inspectSemanticWorkbenchUsage` | 用一个问题检验召回：会用到哪些术语、指标、规则和表 |
| `POST /api/dataagent/semantic/workbench` | `GET /v1/workspaces/{workspace_id}/semantic/workbench:preview` | `previewSemanticWorkbenchItem` | 预览一个实体映射到的来源数据：最多 10 行、最多 20 个非敏感列 |
| `POST /api/dataagent/sql/explain` | `POST /v1/workspaces/{workspace_id}/data-sources/{source_id}/sql:preview` | `previewSql` | 预检一条 SQL：要执行计划，或只做只读校验 |
| `POST /api/dataagent/sql/explain` | `POST /v1/workspaces/{workspace_id}/metadata-sql:preview` | `previewMetadataSql` | 预检一条写给元数据库的 SQL |
| `POST /api/dataagent/sql/run` | `POST /v1/workspaces/{workspace_id}/data-sources/{source_id}/sql:execute` | `executeSql` | 在数据源上执行一条只读 SQL |
| `POST /api/dataagent/sql/run` | `POST /v1/workspaces/{workspace_id}/metadata-sql:execute` | `executeMetadataSql` | 只读查询这个工作空间自己的元数据库 |
| `GET /api/dataagent/workspaces` | `GET /v1/workspaces` | `listWorkspaces` | 列出调用方可见的工作空间 |
| `POST /api/dataagent/workspaces` | `POST /v1/workspaces` | `createWorkspace` | 创建工作空间 |
| `POST /api/dataagent/workspaces/{workspace_id}/delete` | `DELETE /v1/workspaces/{workspace_id}` | `deleteWorkspace` | 删除工作空间 |
| `POST /api/dataagent/workspaces/{workspace_id}/probe` | `GET /v1/workspaces/{workspace_id}:probe` | `probeWorkspace` | 探测工作空间的业务库和元数据库能否连通 |
| `POST /api/dataagent/workspaces/{workspace_id}/select` | `POST /v1/workspaces/{workspace_id}:select` | `selectWorkspace` | 把宿主会话的当前工作空间切换为这个工作空间 |
| `POST /api/dataagent/workspaces/{workspace_id}/update` | `PATCH /v1/workspaces/{workspace_id}` | `updateWorkspace` | 修改工作空间的名称或描述 |
| `GET /api/inspection/findings` | `GET /v1/workspaces/{workspace_id}/inspection-findings` | `searchInspectionFindings` | 检索一个巡检批次里发现的问题 |
| `GET /api/inspection/findings/{uid}` | `GET /v1/workspaces/{workspace_id}/inspection-findings/{uid}` | `getInspectionFinding` | 读取一条发现的明细 |
| `POST /api/inspection/fix/context` | `POST /v1/workspaces/{workspace_id}/inspection-fix-plans/{run_id}:context` | `buildInspectionFixContext` | 准备勾选的发现的修复上下文 |
| `POST /api/inspection/fix/execute` | `POST /v1/workspaces/{workspace_id}/inspection-fix-plans/{run_id}:execute` | `executeInspectionFixPlan` | 不提供：产品对用户的数据库只读，不执行修复 |
| `POST /api/inspection/fix/persist` | `POST /v1/workspaces/{workspace_id}/inspection-fixes:persist` | `persistInspectionFixes` | 把修复记录存进元数据库 |
| `GET /api/inspection/fix/plan` | `GET /v1/workspaces/{workspace_id}/inspection-fix-plans/{run_id}` | `getInspectionFixPlan` | 读取巡检批次最新的修复方案 |
| `POST /api/inspection/fix/plan` | `POST /v1/workspaces/{workspace_id}/inspection-fix-plans` | `createInspectionFixPlan` | 为一个巡检批次生成修复方案（只读，不执行） |
| `POST /api/inspection/persist` | `POST /v1/workspaces/{workspace_id}/inspection-results:persist` | `persistInspectionResult` | 把一次巡检的完整结果存进元数据库 |
| `GET /api/inspection/runs` | `GET /v1/workspaces/{workspace_id}/inspection-runs` | `listInspectionRuns` | 列出这个工作空间的巡检批次 |
| `POST /api/inspection/runs` | `POST /v1/workspaces/{workspace_id}/inspection-runs` | `startInspectionRun` | 发起一次巡检 |
| `GET /api/inspection/runs/{run_id}` | `GET /v1/workspaces/{workspace_id}/inspection-runs/{run_id}/summary` | `getInspectionRunSummary` | 读取巡检批次的汇总结果 |
| `POST /api/inspection/runs/{run_id}/assistant-session` | `POST /v1/workspaces/{workspace_id}/inspection-runs/{run_id}:assistant-session` | `bindInspectionAssistantSession` | 记下修复这个批次的治理助手会话 |
| `POST /api/inspection/runs/{run_id}/bind-session` | `POST /v1/workspaces/{workspace_id}/inspection-runs/{run_id}:bind-session` | `bindInspectionRunSession` | 记下发起巡检的会话，用来追溯巡检来源 |
| `GET /api/inspection/runs/{run_id}/manifest` | `GET /v1/workspaces/{workspace_id}/inspection-runs/{run_id}/manifest` | `getInspectionRunManifest` | 读取巡检批次的 manifest |
| `POST /api/inspection/runs/{run_id}/origin-session-deleted` | `POST /v1/workspaces/{workspace_id}/inspection-runs/{run_id}:origin-session-deleted` | `markInspectionOriginSessionDeleted` | 标记发起巡检的会话已被删除 |
| `GET /api/inspection/{dimension}` | `GET /v1/workspaces/{workspace_id}/inspection-runs/{run_id}/artifacts/{dimension}` | `getInspectionRunArtifact` | 读取巡检批次某个维度最新的结果文件 |
| `POST /internal/analysis/session` | `POST /v1/workspaces/{workspace_id}/analysis-sessions/{session_id}:begin` | `beginAnalysisSession` | 取回这个宿主会话当前持有的分析；知识服务重启之后据此重新接上 |
| `POST /internal/analysis/session` | `POST /v1/workspaces/{workspace_id}/analysis-sessions/{session_id}:budget-report` | `getAnalysisBudgetReport` | 按当前账本生成预算报告 |
| `POST /internal/analysis/session` | `POST /v1/workspaces/{workspace_id}/analysis-sessions/{session_id}:current-answer` | `getAnalysisCurrentAnswer` | 取回服务端校验过的当前业务结论 |
| `POST /internal/analysis/session` | `POST /v1/workspaces/{workspace_id}/analysis-sessions/{session_id}:delivery-check` | `checkAnalysisDelivery` | 取回已校验报告的文件路径和交付版本 |
| `POST /internal/analysis/session` | `POST /v1/workspaces/{workspace_id}/analysis-sessions/{session_id}:delivery-complete` | `confirmAnalysisDelivery` | 确认报告文件已经交付给用户 |
| `POST /internal/analysis/session` | `POST /v1/workspaces/{workspace_id}/analysis-sessions/{session_id}:delivery-result` | `recordAnalysisDeliveryResult` | 登记宿主发送报告文件时的工具参数和结果 |
| `POST /internal/analysis/session` | `POST /v1/workspaces/{workspace_id}/analysis-sessions/{session_id}:invoke` | `invokeAnalysisAction` | 以宿主会话的身份执行一个分析动作：校验分析归属，并记录模型用量 |
| `POST /internal/analysis/session` | `POST /v1/workspaces/{workspace_id}/analysis-sessions/{session_id}:reserve-model` | `reserveModelBudget` | 为一次父级模型调用预占额度，返回模型票据 |
| `POST /internal/analysis/session` | `POST /v1/workspaces/{workspace_id}/analysis-sessions/{session_id}:settle-model` | `settleModelBudget` | 按实际用量结算一张模型票据 |
| `POST /internal/analysis/session` | `POST /v1/workspaces/{workspace_id}/analysis-sessions/{session_id}:view` | `getAnalysisSessionState` | 读取宿主控制所需的状态、状态快照和恢复摘要 |
| `POST /internal/analysis/session` | `POST /v1/workspaces/{workspace_id}/analysis-sessions/{session_id}:worker-closing` | `analysisWorkerClosing` | 主管进入收尾阶段：子任务不再新增取数 |
| `POST /internal/analysis/session` | `POST /v1/workspaces/{workspace_id}/analysis-sessions/{session_id}:worker-results` | `analysisWorkerResults` | 提交子任务的回执并结算它们的额度 |
| `POST /internal/analysis/session` | `POST /v1/workspaces/{workspace_id}/analysis-sessions/{session_id}:worker-step` | `analysisWorkerStep` | 取数插件以派发给它的额度推进一个子任务的一步 |

## 退役的旧地址

| 旧地址 | 原因 |
|---|---|
| `GET /api/dataagent/analysis/efforts` | 无调用方 |
| `GET /api/dataagent/datasource/databases` | 无调用方（库的列表改由 catalog/schemas 提供） |
| `GET /api/dataagent/knowledge/{id}` | 旧写法，已由 /knowledge/assets/{id} 取代 |
| `GET /api/dataagent/semantic/alerts` | 无调用方（告警仍写入元库） |
| `GET /api/dataagent/semantic/changes` | 无调用方（变更事件仍写入元库） |
| `GET /api/dataagent/semantic/graph/search` | 无调用方 |
| `GET /api/dataagent/workspaces/sources` | 无调用方；响应回显原始连接引用 |
| `POST /api/dataagent/datasource/bind` | 功能已下线：数据源登记时即归属工作空间，旧接口恒定拒绝 |
| `POST /api/dataagent/glossary/reconcile` | 无调用方（后台循环仍在做对账，reindex 保留） |
| `POST /api/dataagent/knowledge/resolve` | 无调用方（分析在进程内直接调用检索函数） |
| `POST /api/dataagent/knowledge/schema-candidates/derive` | 无调用方（派生仍由绑定数据源和后台任务触发） |
| `POST /api/dataagent/metrics/v2/reprojects` | 无调用方 |
