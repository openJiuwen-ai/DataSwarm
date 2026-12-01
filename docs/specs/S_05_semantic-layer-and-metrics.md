# 语义层与指标

## 元信息

| 项 | 值 |
|---|---|
| 类型 | spec |
| 关联模块 | `jiuwenswarm/channels/web/dataagent/{semantic,metrics,glossary}`、`metrics/{store,versioning,semantic_link}` |
| 最近一次修订日期 | 2026-12-01 |
| 关联 feature | （暂无） |

## 范围 / 边界

本规约管：语义模型（源/快照/表列/关联/指标定义/术语）、指标的定义/导入/发布/版本/编译、术语表与值消歧、物理变更后的发布资格与影响传播、知识/术语的当前有效视图。

本规约不管：召回排序算法（S07）、知识文档入库（S06）、`source_id` 生命周期（S08，但两者在变更传播上强耦合）、SQL 执行（S03）。

## 不变量

1. **OSSIE 导入**：`metrics/api_v2.py` 将文件交给 `versioning/ossie_import.py` 先解析，再由 `import_sources.py` 按数据集 `source_id`、模型级 `source_id`、旧 `datasource_alias` 推导当前工作空间有效源；别名只允许精确 ID 或唯一名称，缺失/歧义**不回退默认库**。
2. 可用请求 `source_bindings` 映射逻辑源，单逻辑源可用 `source_id` 覆盖；实际源同时决定方言和表列绑定，声明方言须一致；多数据集分别使用各自源。
3. `ossie.py` 以显式指标 `dataset` 或唯一表达式前缀确定归属；列映射只包含公式/时间/维度/固定过滤/维度关联所需的本表列；无法解析公式时保留全量声明。
4. 重导入复用相同绑定；**已发布绑定不就地改写**，改变源/表/映射须新建修订；导入候选仍须经发布时的当前语义快照表列校验。
5. **发布事务**锁定 lineage 根行，防同 lineage 双 `published`；`versioning/publish.py` 拒绝 `failed`、过时旧修订、缺失/环/跨源依赖，并在提交前锁定源、快照及修订复核。
6. 物理变更后的发布资格：`semantic/availability_impact.py` 在同一影响事务内将受影响当前指标及反向依赖闭包置 `outdated`，根事件/原因存 `dw_semantic_asset_impacts`；mapping/rule 任一已声明物理依赖或 rule 的指标依赖命中时整版本过时，正文与原始关联留作审计。
7. `semantic/service.py` 的快照发布、当前快照指针和影响传播共享连接提交，失败整体回滚；`semantic_graph`/`semantic_vector` 副作用任务同事务入队，按当前发布资产重建/清理投影，失败重试；新召回不等待清理。物理传播**不撤销整个 release**。
8. `semantic/eligibility.py` 是候选到新模型材料的元库资格边界；知识 `selection.visible_assets/rules_for_context/resolve_for_plan` 回元库读取当前正文和物理投影，`analysis/service.build_context` 及 `fetch_service._public_context` 在最终组包再次核验，拒绝身份与原因记 `warnings`。
9. 指标词法/向量/图候选与专业通路复用 `store.published_revision*`，release 限定召回**不能回退到历史 published 修订**。
10. `glossary/db.py` 保留失去物理关联的 active 概念，`scope` 与 `scope_json` 统一投影有效目标；手工停用/退役仍生效。
11. 知识恢复通过 `POST /api/dataagent/knowledge/assets/{id}/clone-candidate` 创建新 candidate，记录 `lineage_id/version_no/supersedes_asset_id`；原 `outdated` 行**不可原地编辑**；返回仍引用旧 ID 的知识供人工确认，不自动改写。
12. mapping 必须唯一解析并钉定当前源代际与已发布快照中的真实表列；`dimensions` 不能代替物理目标；typed 字段仍需落在审核范围。
13. 存量升级脚本 `scripts/dw-ops/migrate_semantic_availability.py --db-ref <元库引用>` 幂等补 lineage 字段/回填 v1，并将无物理目标的历史 published mapping 标 `outdated`；运行前须备份与授权。

## 接口契约

- 导入：`metrics/api_v2.py` → `versioning/ossie_import.py` → `metrics/import_sources.py`。
- 发布：`versioning/publish.py`（校验 + 提交前锁定/复核）+ `metrics/semantic_link/core.py`（校验全部必需绑定）。
- 影响：`semantic/source_changes.py`（源级事件、旧快照归档、失效、源状态同事务）、`semantic/impact.py`（表列事件事务内传播旧物理影响）、`semantic/associations.py`（带源代际的原始物理关联及逐条失效事件）、`semantic/side_effects.py`（向量/图清理任务，由 `orchestration/scheduler.py` 按工作空间调度、失败持久重试）、`semantic/availability_impact.py`（发布资格）。
- 读侧保护：`semantic/repository.py`（当前源/代际检查保护快照与维值读侧）、`semantic/vector_store.py`（以源代际和快照过滤旧索引）、`knowledge/lifecycle.py`（派生最终写入前重新核验源代际）。
- 资格：`semantic/eligibility.py`；知识选择 `knowledge/selection.py`。
- 术语：`glossary/db.py`（active 概念与有效关联）。

## 数据结构 / 状态机

- 指标版本：candidate → published / outdated / failed；同 lineage 仅一个 published。
- 物理关联：带源代际，逐条失效事件；当前视图只投影有效关联。
- 影响记录：`dw_semantic_asset_impacts`（根事件/原因）；副作用任务：`dw_semantic_side_effect_tasks`（`event_id`、目标、状态、重试计数）。
- 运行记录：`dw_semantic_runs`（`trigger_type`，`run_id` 关联 `operation_id`）。
- 知识 lineage：`{lineage_id, version_no, supersedes_asset_id}`。

## 与其它 spec 的关系

- 上游：S08 定义 `source_id` 生命周期与删除/改址事务；S11 定义元库表。
- 下游：S07 召回消费发布定义与候选；S02 规划时做发布指标参数前检。
- 关联：S06 知识派生与物理代际核验。
