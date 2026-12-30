# 召回与排序

## 元信息

| 项 | 值 |
|---|---|
| 类型 | spec |
| 关联模块 | `dataswarm/knowledge/engine/analysis/{recall,recall_scoring,rerank,context_pack,graph_expand,field_context,full_context,service}.py`、`metrics/semantic_link/snapshots.py`、`knowledge/selection.py`、`semantic/{graph,vector_docs,repository}.py` |
| 最近一次修订日期 | 2026-12-30 |
| 关联 feature | F_07_ontology-workbench.md、[F_13](../features/F_13_backend-system-extensions.md)、[F_40](../features/F_40_release-scoped-graph-and-vector-isolation.md) |

## 范围 / 边界

本规约管：公共召回（小目录直读、术语短路、混合召回）、指标/表/知识候选生成、关系与规则扩展、字段资料与画像供给、候选打包（context pack）与 rerank。

本规约不管：知识文档入库（S06）、指标发布与影响传播（S05）、SQL 执行（S03）、任务编排（S02）。

## 不变量

1. `service.build_context` 统一装配公共材料；小目录直读、术语短路、混合召回按目录规模与命中情况选择，映射/规则及关系扩展后统一装配。
2. **强制适用规则不能仅按 top-k 遗漏**：发布定义、物理快照和候选分开组装（`context_pack.py`/`graph_expand.py`/`knowledge/selection.py`）。
3. 字段资料按 `source/snapshot/column` 回源有限观测值与数值画像（`field_context.attach` + `repository.read_field_profiles`）；**敏感值不带出**。
4. 自动画像在取样/聚合前经 `semantic/adapters/base.py:profile_exclusion_reason` 排除日期时间、主键、明确 ID 命名及 UUID 类型列；原生 MySQL/SQLite 另依据已有外键关系排除两端键列；过滤后才应用画像列数上限。被跳过列落库状态为 `skipped`。
5. 画像统计随 `sample_rows/population_scope/complete/collection_status` 按快照落库；未采集或失败字段显示 `missing`；DDL 只提供结构。
6. 实际消费链：`service.build_context → field_context.attach → fetch_service.prepare/model_materials → worker`；材料较大时省略观测值但保留统计与采样边界。
7. 通常任务按 `query_text` 再次召回；`full_context` 按源复用公共材料；任务召回缺失时 `merged_materials` 仍补入同源公共 `schema_tables/schema_outline`。
8. `planning_adopted` 不代表用户确认；handoff 将用户原话/条件与主 Agent 整理的 `proposed_goals` 分开。
9. 轻量查询的 `nl2sql/recall_tables.py` 在候选表选出后经 `POST semantic/field-context` 按授权源与当前发布快照读取最多 30 列画像；**不补采样、不读取业务行、不触发分析会话**。
10. `semantic_link/snapshots.py` 的源映射严格读取，区分读取失败与正常空注册；指标发现失败标 `unavailable`，**不能放宽源过滤**。
11. nl2sql 结构主通道失败返回错误信封；单表失败保留其余表并返回 `catalog_complete=false` 及 `schema_errors`；**所有表失败不返回空成功**。
12. 文件 `columns_only` 批量反射对目录绑定与对象反射分别隔离；普通查询及带行数统计保持严格失败。
13. 召回故障边界：召回失败保留实际恢复/停止提示，不作为规划成功回执。
14. `semantic/workbench.entity_seeds` 将已召回实体的当前有效映射转成表列种子，复用 `graph_expand` 物理扩展，不创建可执行 join。`attach_context` 在 `service.build_context` 与 `_public_context` 最终组包重新读取，`model_materials` 保留 `packs.ontology_context`；实体属性映射、相关知识和关系仅补充语义资料。最多 20 个实体、30 条关系和 12,000 字符，超限显式标记 `truncated`。视图成员/布局不参与召回，源与快照越界时移除物理引用；建模读取失败保留原召回并给出 warning。
15. 手动 measures 经 `relation_seeds` 回源复验当前指标/术语和源范围，加入已有图扩展候选与发布指标绑定；外部投影缺席也有效。applies 经 `apply_relation_scopes` 在发布资产读侧合并适用目标，最终资格重检保留这份投影，计划阶段仍通过相同规则筛选；移除连线立即失效，不改写原资产 scope。语义资料在 `merged_materials` 新模型组包前重检；不重写已发送对话历史。
16. 固定 Release 下召回不跨版本回退：图扩展不读取跟随 Working Copy 的外部图投影，跨层边走元数据库推导（`graph_status=not_required`、`graph_path=metadata_fallback`）；纯物理 Schema 向量通道按空间、源、代际与快照校验当前索引，术语向量仍按版本隔离；`nl2sql` 仅在选定源内按术语的物理关联补充表候选，版本拒绝不作为通道降级；指标与知识向量缓存作用域包含 `release_id`（F_40）。

## 接口契约

- 向量模型的设置入口由 `dataswarm.embedding.settings` 提供。知识服务读取 `config/embedding.json`，未保存时使用旧环境及 `knowledge.yaml`。显式停用后不回退其他凭据。检索模型与宿主记忆模型配置独立。
- 测试使用草稿请求一次 OpenAI 兼容的 embeddings 端点，检查非空、有限向量后返回维度。更换地址须提供新密钥。指标文档缓存与问题向量缓存按已保存的服务地址和模型区分，凭据不进入缓存身份。

- `analysis/service.py` `build_context`：公共召回与统一材料装配。
- `analysis/full_context.py` / `shortcut.py` / `recall.py`：按源复用公共材料、术语短路、混合召回。
- `analysis/context_pack.py` / `graph_expand.py`：关系/规则扩展与候选组装。
- `analysis/field_context.py` `attach`：字段资料挂载。
- `semantic/repository.py` `read_field_profiles` / `field_context_of`：按源/快照/列投影画像。
- `analysis/recall_scoring.py` / `rerank.py`：词法/向量融合评分与重排。
- `knowledge/selection.py`：`visible_assets/rules_for_context/resolve_for_plan` 回元库读取当前正文与物理投影。
- `metrics/semantic_link/snapshots.py`：源映射与候选快照。
- `semantic/graph.py` / `vector_docs.py`：图/向量投影（值、动态画像、视图 SQL 不作为图冗余投影；普通 schema 向量不灌原始样本）。

## 数据结构 / 状态机

- 公共材料：`metric_candidates`（只返回请求源内、修订身份一致的发布定义与不含连接信息的 `bindings`）、`schema_tables`、`schema_outline`、术语/知识候选。
- 画像：`{sample_rows, population_scope, complete, collection_status}` + 统计（空值率、基数、Top-K、数值统计）。
- 候选状态：`planning_adopted` / `inherited_candidate` / `warning`（冲突）。
- 召回失败：`unavailable` / `catalog_complete=false` + `schema_errors` / 错误信封。

## 与其它 spec 的关系

- 上游：S05 提供发布定义与当前快照；S06 提供知识候选；S08 定义源范围。
- 下游：S02 规划与 worker 消费材料；S04 证据覆盖受召回影响。
- 能力实现：S12 定义 `nl2sql` 的 SKILL.md 契约。
