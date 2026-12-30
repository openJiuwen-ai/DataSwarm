# 元库与 schema 治理

## 元信息

| 项 | 值 |
|---|---|
| 类型 | spec |
| 关联模块 | `deploy/schema/ddl/`、`scripts/dw-ops/{sync_schema,ensure_workspace_meta}.py`、`ensure_system_schema` |
| 最近一次修订日期 | 2026-12-30 |
| 关联 feature | F_07_ontology-workbench.md、[F_41](../features/F_41_release-import-export-async-tasks.md) |

## 范围 / 边界

本规约管：系统表 schema 的唯一真相源、双方言 DDL、幂等建表、元库目标方言、连接串解析与展示脱敏。

本规约不管：各表的具体业务语义（分别见 S05/S08/S10）、业务库连接器（Doris 仅作业务源连接器）。

## 不变量

1. `deploy/schema/ddl/` 是系统表 schema **唯一真相源**，每张表两份：`<table>.ddl.sqlite.sql` + `<table>.ddl.mysql.sql`，**必须同时改**。当前约 50 张表 × 2 方言（`ls | wc -l` ≈ 100）。
2. 建表经 `ensure_system_schema` **幂等执行**；改完跑 `python scripts/dw-ops/sync_schema.py` 校验。
3. 新增 DDL 模仿同方言已有写法。
4. 元数据库目标态是 **MySQL**（生产/演示）+ **SQLite**（本地/单测）双方言；Doris 仅作业务库连接器，**元库 doris 方言已退役**（2026-10-24 删除全部 `.ddl.doris.sql`）。
5. 新代码保持方言无关，**禁用 Doris 特有语法**（`VERSION()` 恒返回 `5.7.99`；`SHOW`/`DESCRIBE`/聚合禁止追加 `LIMIT`；`information_schema` 禁止占位符参数）。
6. Doris 无跨语句事务原子性：批量写入按行收集失败并汇总重试指引，不宣称整批事务回滚。
7. 连接串只从运行时 config yaml 解析；展示时**去除用户名、密码和敏感 query 参数**。
8. `metadata_db_ref` 连接串从 config 读不写死。
9. 不做旧分析协议迁移或兼容；不因新 schema 需要而擅自清库/重建用户空间。
10. schema 准备入口：`scripts/dw-ops/ensure_workspace_meta.py`、`scripts/dw-ops/sync_schema.py`。

## 接口契约

- `deploy/schema/ddl/<table>.ddl.{sqlite,mysql}.sql`：双方言 DDL 文件。
- `ensure_system_schema(META_DB_REF)`：启动时幂等建表。
- `scripts/dw-ops/sync_schema.py`：schema 同步/校验。
- `scripts/dw-ops/ensure_workspace_meta.py`：工作空间元库准备。
- `common/db_connector.py`：元库/写入连接。

## 数据结构 / 状态机

- `dw_ontology_workbench`：以 `(workspace_id,record_kind,record_id)` 保存实体结构、手动关系与领域视图，正文为 JSON，`revision` 比较保存，`name_key` 唯一约束同名视图与重复关系。实体记录不保存另一份规范名称/定义；这部分仍由术语库负责。SQLite/MySQL DDL 同步，存量空间仅新增表，不清库。

- `dw_workspace_releases` 按空间+版本安装，保存内容摘要、字节数和正式资产计数；`dw_workspace_release_bindings`、`dw_workspace_release_binding_refs`、`dw_workspace_release_binding_jobs` 分别保存本地绑定、解析后的依赖索引和负向更新重试。复用 `dw_workspace_release_state`。新建库不再创建旧 `dw_ontology_releases`，不自动迁移或删除用户表。详见 [S18](S_18_ontology-release-model.md)。
- `dw_async_tasks`：通用异步任务台账（Release 导入/导出），含状态机、租约 owner/until、fencing_generation、输入摘要、上传目标哈希与结果/错误引用；索引文件独立（`idx_async_tasks_*`）。
- `dw_artifacts`：导出制品台账（对象 key、sha256、过期时间与状态）；到期由任务维护循环回收对象。
- 表集合（示例）：`dw_analysis_sessions`、`dw_analysis_query_runs`、`dw_datasources`、`dw_business_knowledge`、`dw_bi_dashboards`、`dw_bi_dashboard_cards`、`dw_bi_dimensions`、`dw_inspection_findings`、`dw_inspection_fixes`、`dw_semantic_change_events`、`dw_semantic_side_effect_tasks`、`dw_semantic_asset_impacts`、`dw_semantic_runs` 等。
- 每张表：`.ddl.sqlite.sql` + `.ddl.mysql.sql` 成对存在。

## 与其它 spec 的关系

- 下游：S05（语义表）、S08（变更事件/副作用表）、S02（分析会话/查询运行表）都依赖本规约的表与方言。
- 关联：S15 的 patch/归档必须携带双方言 DDL。
