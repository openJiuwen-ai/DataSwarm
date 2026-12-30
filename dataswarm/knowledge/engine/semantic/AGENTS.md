# 物理语义层（dataswarm/knowledge/engine/semantic/）

采集数据源的物理结构（数据库、表、列、关联、字段画像），保存成带版本的快照，并在结构发生变化时通知依赖它的指标和知识。指标、术语、知识引用的表和列是否仍然有效，都以这里的快照为准。规约见 `docs/specs/S_05`（语义层与指标）、`docs/specs/S_08`（工作空间与数据源多源）。

## 模块构成

| 文件或目录 | 职责 |
|---|---|
| `adapters/` | 采集器：按数据源类型，从数据库的系统表或连接器的目录里读出数据库、表、列、表之间的关联和视图的血缘 |
| `model.py`、`fingerprint.py` | 快照的数据结构；表和列的指纹（只看结构，不看数据），用来比较两次采集之间有什么变化 |
| `repository.py` | 元数据库的读写：采集批次、快照、变更事件、告警、字段画像、维值字典、关联的人工确认、外部索引的清理任务 |
| `service.py` | 一次采集的完整流程（采集、比较、暂存、发布、影响传播），以及浏览、检索、字段上下文等查询 |
| `graph_config.py` | 实例级 Neo4j 连接、图投影开关、旧环境迁移、连接测试与版本校验；HTTP 接口在 `../../service/v1/domains/settings.py`（`/v1/settings/graph`）。见 [F12](../../../../docs/features/F_12_graph-settings-extension.md) |
| `graph.py`、`semantica.py` | 把快照投影成语义图（Semantica/Neo4j）；图节点/边带 `workspace_id`/`release_id` 作用域属性，读侧支持显式作用域过滤；连接图服务的适配器 |
| `vector_docs.py`、`vector_store.py` | 把快照里的表和列写成文档并向量化，供按意思检索表和字段；纯物理文档按当前工作空间、来源、代际和快照过滤，实时与固定版本共用 |
| `impact.py`、`availability_impact.py` | 物理结构发生变化之后，把影响传给绑定它的指标和已经发布的知识 |
| `source_changes.py` | 删除数据源、修改数据源连接地址时的原子操作：登记信息的修改和它的影响在一个事务里完成 |
| `associations.py` | 知识、术语与物理表列的关联记录 |
| `eligibility.py` | 发布之前的资格检查：候选引用的指标、表、列此刻是否仍然有效 |
| `side_effects.py` | 数据源删除或更换地址之后，清理图和向量里属于它的内容；失败会在后台重试 |
| `scheduler.py` | 每日画像采集的到期检查，由 `../jobs.py` 驱动 |
| `browser.py` | 语义浏览的只读视图 `browse`（图、库表、知识等视图），并转出 `analysis.trace_view.sanitize` 给接口层脱敏。HTTP 路由在 `../../service/v1/domains/semantic.py`：工作台、浏览、采集批次、关联、字段上下文、值匹配和向量召回 |
| `workbench.py`、`workbench_store.py` | 本体工作台：复用规范术语身份的实体结构、物理映射、业务关系和持久化视图；分析用当前映射补充表列种子，关系仅作语义资料 |
| `release_graph.py` | Release 版本图装配（Release 页图预览的数据源）：业务内容严格读 Release 分节、物理底座读当前发布快照，幽灵表断端可视化、`unbound` 版本仍可读；HTTP 在 `service/v1/domains/releases.py` 的 `getReleaseGraph`。见 [F42](../../../../docs/features/F_42_release-page-and-version-graph.md) |
| `workbench_actions.py` | 关系类型/端点和物理关联校验、修改历史、显式非敏感列预览与真实召回检验；被动浏览不执行查询 |

## 调用链（一次采集）

```
start_run（页面上手动发起；登记数据源之后、每日到期时自动发起）
  → 采集：adapters 按数据源类型读出结构，生成快照
  → 比较：和上一次发布的快照比较，得到变更事件
  → 暂存：快照、字段画像、维值字典写入元数据库
  → 图投影：开关打开时发布到语义图，没有打开就跳过
  → 发布：在同一个元数据库事务里写入已发布的快照和变更事件，并传播影响
  → 收尾：同步向量，登记需要清理的外部索引
```

## 本地铁律

1. 元数据库里的快照是真相源，语义图和向量是从快照重建出来的，它们写入失败不阻断采集和发布。（设计约定，规约 S05）
2. 发布快照、写入变更事件、传播影响在同一个元数据库事务里完成，失败时一起回滚。（规约 S08）
3. 采集过程中数据源被删除或更换了地址时，这次采集作废，不发布过时的快照。（规约 S08：过期的任务不得重新发布已归档的内容）
4. 删除数据源、修改数据源的连接地址必须调用 `source_changes.py`。清理图和向量的工作登记成持久的任务，同步影响和清理任务全部完成后，这件事才算结束。（规约 S08）
5. 判断一个引用是否有效，只看当前发布的快照，不回退到历史版本。（设计约定）

## 当前的行为

这一节描述代码目前怎么做，不是产品层面的约束。扩展功能时可以调整；调整之后更新这一节和对应的设计规约。

- 同一个工作空间里的同一个数据源，同一时间只能有一个采集任务在运行。一次采集最多指定 3 个 schema。
- 上一次发布的对象不少于 20 个，而这一次采集到的不到上次的一半时，不发布，这次采集按失败处理。采样类的数据源除外，只记录这个现象。
- 图投影开关由知识服务管理，默认关闭。旧实例首次从 `SEMANTICA_*` 导入。关闭时采集照常完成。维值字典抽取失败、向量同步失败都只记录，不中断采集。
- 自动采样和统计会排除时间列和编号列；维值字典只收集非敏感的文本值。
- 工作台的显式保存写元数据，不采样或执行业务 SQL。实体结构与物理范围同事务，视图不复制定义；API、并发修订和召回边界见 S05/S07。验证 `test_ontology_workbench.py` 与 `test_semantic_browser.py`。
- `relation_seeds` 处理手动 measures 的发布指标发现；`apply_relation_scopes` 将 applies 合并到规则只读适用范围，移除边后不再合并。工作台关系/视图可按修订移除，实体和物理源保留。
- 绑定到整张表、没有绑定到具体列的术语，在 `workbench.read()` 里按实体返回，结构按当前快照派生（`derived` 为真，修订号为 0）。派生结构不写入 `dw_ontology_workbench`，也不进入 `entity_seeds`；在工作台保存后才成为正式结构。
- `/v1` 的 `semantic:joins` 走混合口径：快照边取当前发布快照，人工确认覆盖层由 `repository.list_join_status` 按当前 pin 选取已绑定的版本行或实时行。管理图显式提供覆盖层，构建包时传空列表以读取尚未套用驳回的原始边。传 `None` 与传空列表含义不同：空列表是「没有任何人工确认」，已确认与已驳回的关联都不反映实时结果，活读不能传空列表。物理扫描类读接口（字段上下文、值匹配、向量召回）按 source 授权活读，不要求 Release。
- 分析链固定在某个 Release 时（`engine/release/context.py`），`repository.list_join_status`、`associations.active_scope/has_invalid`、`workbench_store.records` 与 `eligibility` 的资产/关联判断透明改读 Release 内容与 Release 行；快照结构、画像、维值与数据源启用状态仍读活表。
- 图投影发布时把 `workspace_id`/`release_id`（Working Copy 图为空串）写入节点/边属性；`read_neighbors(workspace_id=..., release_id=...)` 显式按作用域过滤，未标记或跨作用域节点不命中。纯物理 Schema 向量使用当前快照索引，不混入 Working Copy 语义。术语向量仍按 Release 隔离（F_45）。

## 改哪里，验证哪里

| 改动 | 主要验证位置 |
|---|---|
| 采集流程、快照比较、影响传播 | `tests/unit_tests/dataagent/test_semantic_availability.py`、`test_semantic_sampled_diff.py` |
| 采集器 | `tests/unit_tests/dataagent/test_semantic_connector_adapter.py` |
| 删除、更换地址之后的清理任务 | `tests/unit_tests/dataagent/test_semantic_side_effect_tasks.py` |
| 字段画像、维值字典、关联 | `tests/unit_tests/dataagent/test_semantic_profile_policy.py`、`test_semantic_value_dict.py`、`test_semantic_join_evidence.py` |
| 向量 | `tests/unit_tests/dataagent/test_semantic_vector_store.py` |
| 快照结构、指纹、语义浏览 | `tests/unit_tests/dataagent/test_semantic_physical_layer.py` |
| `/v1` 接口 | `tests/unit_tests/knowledge_engine/v1/test_edke_v1_semantic.py` |

## 文档同步

改采集流程、快照结构或影响传播规则时，同步修订 `docs/specs/S_05` 和 `docs/specs/S_08`；提交方式见 `docs/AGENTS.md`。

- 采集确认的表列删除/类型不兼容事件与源删除/改址事件，经 `release/binding.invalidate_for_events` 将本地命中的 Binding 置为 unbound；失败登记持久化重试。源暂时不可达不触发变化（F_45）。
