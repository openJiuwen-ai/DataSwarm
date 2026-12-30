# 业务术语库（dataswarm/knowledge/engine/glossary/）

业务术语的登记、检索和同步。术语是业务名词的标准说法和定义，例如「销售额」指什么、还有哪些别名。指标、知识和分析召回都靠它对齐说法。规约见 `docs/specs/S_05`（语义层与指标）；检索结果的排序见 `docs/specs/S_07`（召回与排序）。

## 模块构成

| 文件 | 职责 |
|---|---|
| `db.py` | 术语表 `dw_ontology_terms` 的读写。这张表是术语的唯一真相源：新建、修改、软删除、批量导入、按关键词查找 |
| 接口 | HTTP 路由在 `../../service/v1/domains/glossary.py`：术语的增删改查、批量导入（`terms:import`）、检索（`glossary:resolve`，消费面：带 `release_id` 读 Release 固定内容，不带时按 Working Copy 实时检索，见 [F44](../../../../docs/features/F_44_clear-active-and-unbound-live-consumption.md)）、重建投影（`glossary:reindex`）。对账（`sync.reconcile`）由后台循环驱动，没有 HTTP 入口 |
| `recall.py` | 术语检索 `resolve`（Working Copy 三路）：精确别名、向量、模糊匹配，再合并打分 |
| `release_view.py` | Release 术语行与本地绑定投影；复用 `db._project_term` 和 `recall.resolve_terms`，向量提供方按 pin 选择 |
| `release_vectors.py` | Release 作用域术语向量索引：按 `(workspace_id, release_id)` 存放在 `<向量目录>/<workspace>/releases/<release_id>.faiss`，与 Working Copy 索引物理隔离；缺失/损坏/维度漂移降级不回退，发布/导入成功后尽力预热 |
| `sync.py` | 术语的两个投影：图（Semantica/Neo4j）和向量（FAISS）。术语写入后同步更新投影；引擎启动后由后台循环对账 |

## 调用链

```
写入术语（页面上的增删改、批量导入）
  → db.py 写 dw_ontology_terms
  → sync.publish_term 同步图和向量两个投影

检索术语
  → recall.resolve(query)
      → 精确别名命中（分数最高）
      → 向量相似（使用 ../metrics/embedding.py 的嵌入通道）
      → 名称、别名、定义的模糊匹配
      → 合并，按分数返回

后台对账
  → ../jobs.py 每 10 秒驱动一次 sync.reconcile_tick
      → 每个工作空间成功对账一次；失败的话 60 秒后重试
```

## 本地铁律

真相源是 `dw_ontology_terms` 表。图和向量是从这张表重建出来的投影，投影失败不回滚表的写入，由对账补齐。（设计约定）

## 当前的行为

这一节描述代码目前怎么做，不是产品层面的约束。扩展功能时可以调整；调整之后更新这一节和对应的设计规约。

- 删除术语是软删除：状态改成 `deprecated`，记录保留。默认的术语列表不返回已废弃的术语。
- 术语名和定义不能为空，名称最多 200 个字符，定义最多 4000 个字符。别名不能是空白，不能和术语名重复，同一个术语内不能重复；名称或别名和其他术语冲突时拒绝写入。
- 本体工作台的实体复用术语 ID，`create_term(..., conn=...)` 可与实体结构同事务创建；`update_term(..., expected_fingerprint=...)` 支持原子比较定义指纹，拒绝旧页面覆盖（S05/F07）。
- 术语所属的数据源被停用之后，这个术语按「未激活」处理：默认的列表和检索不返回它，也不能把它绑定到指标上。
- 向量和指标共用一份嵌入配置：环境变量优先，其次是 `knowledge.yaml` 里的 `embed` 设置。没有配置嵌入时，向量投影整体跳过。
- 分析链固定在某个 Release 时（`engine/release/context.py`），`db.list_terms/get_term` 与 `recall.resolve` 透明改读 `release_view` 的 Release 固定内容；向量通道只读该 Release 自己的索引（`release_vectors.py`），索引缺失、损坏或维度漂移时降级为 warnings 且绝不回退 Working Copy 或其他版本索引；发布/导入后尽力预热版本内索引，构建失败不阻断发布。固定上下文之外保持活表行为。

## 改哪里，验证哪里

| 改动 | 主要验证位置 |
|---|---|
| 术语的增删改、校验、导入 | `tests/unit_tests/dataagent/test_glossary_db.py`、`test_glossary_scope_roundtrip.py` |
| 图和向量投影、对账 | `tests/unit_tests/dataagent/test_glossary_sync.py` |
| 检索 `resolve` | `tests/unit_tests/dataagent/test_glossary_recall.py`、`test_glossary_recall_scope.py` |
| 固定版本视图与版本内向量 | `tests/unit_tests/knowledge_engine/v1/test_edke_v1_glossary.py`、`test_release_storage_adapters.py` |
| 新建术语时和已有术语消歧 | `tests/unit_tests/dataagent/test_glossary_disambiguation.py` |
| `/v1` 接口 | `tests/unit_tests/knowledge_engine/v1/test_edke_v1_glossary.py` |

## 文档同步

改术语的存储、投影或检索规则时，同步修订 `docs/specs/S_05`（检索排序同时修订 S07）；提交方式见 `docs/AGENTS.md`。
