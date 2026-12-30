# 语义层与指标

## 元信息

| 项 | 值 |
|---|---|
| 类型 | spec |
| 关联模块 | `dataswarm/knowledge/engine/{semantic,metrics,glossary}`、`metrics/{store,versioning,semantic_link}` |
| 最近一次修订日期 | 2026-12-25 |
| 关联 feature | F_07_ontology-workbench.md、[F_12](../features/F_12_graph-settings-extension.md)、[F_39](../features/F_39_storage-adapters-and-release-scoped-vectors.md)、[F_40](../features/F_40_release-scoped-graph-and-vector-isolation.md) |

## 范围 / 边界

本规约管：语义模型（源/快照/表列/关联/指标定义/术语）、指标的定义/导入/发布/版本/编译、术语表与值消歧、物理变更后的发布资格与影响传播、知识/术语的当前有效视图。

本规约不管：召回排序算法（S07）、知识文档入库（S06）、`source_id` 生命周期（S08，但两者在变更传播上强耦合）、SQL 执行（S03）。

### 实例级图谱设置

知识服务负责 Neo4j 配置。未保存时读取旧 `SEMANTICA_*`，启动时对存在旧配置的实例导入一次。已有配置优先，停用或清除密码后重启不恢复旧值。每次新建图适配器读当前版本，术语同步按配置修订刷新。开关关闭时跳过图投影，继续发布语义快照。保存连接不迁移历史图数据。

启用前对目标数据库执行只读连通性测试。测试成功不保证写权限。停用不要求数据库在线。提交后在锁内复查版本并原子替换文件，验证失败或冲突保留旧配置。密码省略表示保留，更换目标或账号须重新输入，清除密码必须明确指定且同时停用。配置文件保存密文，密钥独立保存在实例配置目录。

## 不变量

1. **OSSIE 导入**：`service/v1/domains/metrics.py`（`POST /v1/workspaces/{workspace_id}/metrics:import-ossie`）将文件交给 `versioning/ossie_import.py` 先解析，再由 `import_sources.py` 按数据集 `source_id`、模型级 `source_id`、旧 `datasource_alias` 推导当前工作空间有效源；别名只允许精确 ID 或唯一名称，缺失/歧义**不回退默认库**。
2. 可用请求 `source_bindings` 映射逻辑源，单逻辑源可用 `source_id` 覆盖；实际源同时决定方言和表列绑定，声明方言须一致；多数据集分别使用各自源。
3. `ossie.py` 以显式指标 `dataset` 或唯一表达式前缀确定归属；列映射只包含公式/时间/维度/固定过滤/维度关联所需的本表列；无法解析公式时保留全量声明。
4. 重导入复用相同绑定；**已发布绑定不就地改写**，改变源/表/映射须新建修订；导入候选仍须经发布时的当前语义快照表列校验。
5. **发布事务**锁定 lineage 根行，防同 lineage 双 `published`；`versioning/publish.py` 拒绝 `failed`、过时旧修订、缺失/环/跨源依赖，并在提交前锁定源、快照及修订复核。
6. 物理变更后的发布资格：`semantic/availability_impact.py` 在同一影响事务内将受影响当前指标及反向依赖闭包置 `outdated`，根事件/原因存 `dw_semantic_asset_impacts`；mapping/rule 任一已声明物理依赖或 rule 的指标依赖命中时整版本过时，正文与原始关联留作审计。
7. `semantic/service.py` 的快照发布、当前快照指针和影响传播共享连接提交，失败整体回滚；`semantic_graph`/`semantic_vector` 副作用任务同事务入队，按当前发布资产重建/清理投影，失败重试；新召回不等待清理。物理传播**不撤销整个 release**。
8. `semantic/eligibility.py` 是候选到新模型材料的元库资格边界；知识 `selection.visible_assets/rules_for_context/resolve_for_plan` 回元库读取当前正文和物理投影，`analysis/service.build_context` 及 `fetch_service._public_context` 在最终组包再次核验，拒绝身份与原因记 `warnings`。
9. 指标词法/向量/图候选与专业通路复用 `store.published_revision*`，release 限定召回**不能回退到历史 published 修订**。
10. `glossary/db.py` 保留失去物理关联的 active 概念，`scope` 与 `scope_json` 统一投影有效目标；手工停用/退役仍生效。
11. 知识修订通过 `clone-candidate` 从 published/outdated 规则、映射或示例创建 candidate，记录 `lineage_id/version_no/supersedes_asset_id`；原行正文不可原地编辑。同 lineage 发布仅能原子替换其明确 supersedes 的当前版本，其余并发旧候选拒绝。工作台视图/手动关系按 lineage 解析当前已发布引用，原知识 scope 审计不自动改写。
12. mapping 必须唯一解析并钉定当前源代际与已发布快照中的真实表列；`dimensions` 不能代替物理目标；typed 字段仍需落在审核范围。
13. 存量升级脚本 `scripts/dw-ops/migrate_semantic_availability.py --db-ref <元库引用>` 幂等补 lineage 字段/回填 v1，并将无物理目标的历史 published mapping 标 `outdated`；运行前须备份与授权。
14. 固定版本术语检索（`glossary/release_view.py`）的向量通道只读取该 Release 自己的索引（`glossary/release_vectors.py`，与 Working Copy 索引物理隔离，发布/导入成功后尽力预热）；索引缺失、损坏、空或维度漂移时降级为词法通道并给出 warnings，绝不回退 Working Copy 或其他版本/工作空间索引（F_39）。
15. 图/向量派生索引带显式 `workspace_id + release_id` 作用域：图投影发布时标记节点与边属性，`read_neighbors` 支持按作用域显式过滤，未标记或跨作用域节点不命中；固定 Release 与实时共享纯物理 Schema 向量索引，按工作空间、来源、代际和快照过滤；不共享术语索引，指标/知识向量缓存作用域包含 `release_id`（F_40）。

## 接口契约

### 本体工作台

`semantic/workbench*` 提供工作空间内目录、实体结构、业务关系与领域视图读写；入口 `GET/POST /v1/workspaces/{workspace_id}/semantic/workbench`。实体复用 `term:<term_id>`，定义仍由术语库维护；属性与映射附加于该身份。保存比较修订号，物理配置钉定源代际与快照，读取不回退历史绑定。视图仅保存成员 ID 和布局，不形成定义或召回范围。业务连线仅参与已声明语义消费，不自动授权 SQL join。

- 绑定到整张表且没有绑定到具体列的术语，代表这张表对应的业务对象：`GET workbench` 把它报告为 `entity`，并按当前快照派生结构（`details.entity.derived=true`、`revision=0`，属性取表的全部列，映射指向该表）。派生结构不写入 `dw_ontology_workbench`，不进入分析使用的实体种子；在工作台保存后才成为正式的实体结构；保存之前不能使用来源数据预览，预览只按已保存的映射读取。已有保存结构的实体以保存内容为准；绑定的表不在当前快照里时仍按术语返回。
- `GET workbench` 返回当前业务目录、关系、物理表列选项和领域视图；不执行模型、业务 SQL 或新采样。`POST workbench` 通过 `action` 明确创建知识、保存定义/实体/关系/视图、创建知识修订或启用知识。
- 实体结构和视图/手动关系使用 `revision` 比较保存，冲突返回 409；定义修改比较术语 `fingerprint`。新建实体和术语定义同事务落库，结构和术语物理范围同事务保存。重复创建同名领域视图或两端与名称都相同的手动关系按重名拒绝（400），不按修订冲突处理。
- 映射保存锁定当前源，核对 `binding_generation/current_snapshot_id/enabled`，校验表内标识列、属性列类型、粒度与依据。切换来源清除旧列选择；旧映射读侧标 `stale`，不展示旧画像或作为物理召回入口。
- 指标仍由现有指标编辑器管理。规则/值映射/示例创建为 candidate，工作台“启用”复用知识发布门禁；不新增组织审批人。
- 关系类型 business/measures/applies/explains/related 校验端点类型；实体业务关系可保存 1–8 组物理字段及其当前源代际/快照。关系保存重检两端实体修订和源指针，变化拒绝；读侧标记配置失效。关系配置仅提供语义资料，不自动变为执行 join。`relation_types` 各类型带 `consumption` 使用说明；手动 measures 关系进入术语直达判定，问题明确提到该知识且只对应这一个已发布指标时直接采用该指标。
- `remove-view/remove-relation` 比较当前修订并与移除事件同事务提交，只允许领域视图和手动关系；派生关系回所属定义维护。实体属性移除通过完整结构保存，物理字段不删除。
- `POST workbench action=history` 读取最近追加事件（不含图投影同步；工作空间级列表中每条关系变化只出现一次，知识事件带 `title`）；`preview` 在显式动作下经 `datasource.access.read` 按保存映射读取最多 10 行、20 个非敏感列，读取后再检源/快照/敏感范围；`inspect-usage` 使用真实 `analysis.service.build_context` 返回召回材料，另带 `route_reasons`、`shortcut`，`metrics` 含术语直达已选的指标，不执行业务查询或生成答案。

- 导入：`service/v1/domains/metrics.py` → `versioning/ossie_import.py` → `metrics/import_sources.py`。
- 发布：`versioning/publish.py`（校验 + 提交前锁定/复核）+ `metrics/semantic_link/core.py`（校验全部必需绑定）。
- 影响：`semantic/source_changes.py`（源级事件、旧快照归档、失效、源状态同事务）、`semantic/impact.py`（表列事件事务内传播旧物理影响）、`semantic/associations.py`（带源代际的原始物理关联及逐条失效事件）、`semantic/side_effects.py`（向量/图清理任务，由 `jobs.py` 按工作空间调度、失败持久重试）、`semantic/availability_impact.py`（发布资格）。
- 读侧保护：`semantic/repository.py`（当前源/代际检查保护快照与维值读侧）、`semantic/vector_store.py`（以源代际和快照过滤旧索引）、`knowledge/lifecycle.py`（派生最终写入前重新核验源代际）。
- 资格：`semantic/eligibility.py`；知识选择 `knowledge/selection.py`。
- 术语：`glossary/db.py`（active 概念与有效关联）；固定版本检索视图 `glossary/release_view.py` 与版本内向量索引 `glossary/release_vectors.py`。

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

## 2026-12-30 Release v2 物理边界补充

Release v2 不固化物理 Snapshot。物理语义层继续负责采集、Snapshot Diff、源删除/改址事件和当前物理读取；Release v2 的 `physical_contract` 由 Release Binding 消费。确认的物理变化使命中的 Workspace Binding 变为 `unbound`，不修改 Release 内容。Binding 使用当前 published Snapshot，Snapshot ID 变化本身不使 Binding 失效；新增物理表列可以被 Release 模式发现。Neo4j Release 图拓展暂不实现。
