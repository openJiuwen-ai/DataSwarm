# 指标（dataswarm/knowledge/engine/metrics/）

指标的定义、版本、发布和查询。一个指标有一份身份和一个或多个修订（修订是口径的版本），修订绑定到真实的表和列，确认之后发布成一批（下文称发布批次），之后的查询都从已发布的批次里取。规约见 `docs/specs/S_05`（语义层与指标）。

## 模块构成

| 文件或目录 | 职责 |
|---|---|
| `model.py`、`errors.py` | 指标的数据结构（指标身份、修订、绑定、发布批次、查询规格）和统一的错误类型 |
| `store/` | 元数据库里 `dw_metric_*` 七张表的读写，按对象拆分：指标身份、修订、绑定、发布批次、业务映射、已验证的 SQL、查询记录 |
| `versioning/` | 修订和发布的流程：新建指标和修订、导入 Ossie 模型、绑定术语、确认业务映射、发布 |
| `semantic_link/` | 指标和物理语义层之间的读取：从语义快照取表和列、校验绑定、组装指标的语义上下文 |
| `compiler.py`、`guard.py` | 把查询规格确定性地编译成 SQL，不调用模型；对编译结果依次做只读、对象范围、口径三项校验 |
| `service.py` | 查询的编排：`query`、`compile_only`、`explore`、`record_feedback` |
| `release_view.py` | 仅供管理面版本图组装指标 `Bundle`；不提供独立的查询或编译实现 |
| 接口 | HTTP 路由在 `../../service/v1/domains/metrics.py`：指标、修订、发布批次、术语绑定、查询、召回、健康检查、查询记录与反馈 |
| `intent.py`、`context.py` | 把自然语言问题解析成查询规格（需要调用模型）；给模型准备候选指标的目录 |
| `generator.py` | 确定性编译覆盖不到时，由模型生成 SQL 的备用通路 |
| `ossie.py`、`import_sources.py` | 导入 Apache Ossie 格式的语义模型 |
| `graph_projection.py` | 把当前生效的指标投影到语义图 |
| `embedding_config.py` | 服务端保存和测试实例级检索模型配置，验证见 `test_embedding_settings.py` |
| `embedding.py` | 向量召回通道：候选指标和表列的向量 |
| `llm.py` | 指标模块调用模型的入口：读取模型配置，发起一次调用 |
| `projection.py`、`sql_structure.py` | 展示用的公式摘要；SQL 结构特征的提取 |
| `migrate_legacy.py` | 把旧的 `dw_bi_*` 指标表迁移到新表的一次性脚本 |

指标存储、修订发布、语义读取这三部分的代码在子包 `store/`、`versioning/`、`semantic_link/` 里。同级的同名文件 `store.py`、`versioning.py`、`semantic_link.py` 不会被加载，修改它们不生效。

## 调用链（一次指标查询）

```
service.query / compile_only
  → 确定发布批次：当前生效的批次，或者查询里指定的批次
  → 取出批次里的修订，连同它依赖的修订
  → 检查绑定：绑定不能是「校验失败」，涉及的修订必须绑定在同一个数据源上
  → 授权：数据源属于当前工作空间（datasource.access.resolve_source）
  → compiler.compile_spec 编译成 SQL
  → guard.check：只读 → 对象范围（表和列都在绑定里）→ 口径（固定过滤和时间维度）
  → query：datasource.access.read 执行 SQL；compile_only 到这里为止，不执行
  → store.log_query 记录这次查询，成功和失败都记
```

## 本地铁律

1. 修订的口径在创建之后不能修改，只有状态可以变。指标换口径时新建修订。（数据模型的设计约定）
2. 元数据库是真相源，语义图是重建出来的。（设计约定）
3. 查询以已发布的批次为准。（设计约定）
4. 在业务库上执行的 SQL，不论是编译出来的还是模型生成的，都要经过同一套校验：只读、对象范围、口径。（安全约束）

## 当前的行为

这一节描述代码目前怎么做，不是产品层面的约束。扩展功能时可以调整；调整之后更新这一节和对应的设计规约。

- 指标身份只能修改名称、描述和负责人。
- 新的口径通过 `versioning/` 的 `create_revision` 创建。发布的条件在 `versioning/publish.py`：修订属于当前工作空间，没有过时，绑定已经通过校验，依赖的指标都已发布并且没有循环依赖。
- 发布时图投影失败不影响发布，发布批次记为「投影失败」，可以重新投影。只有人工确认过的业务映射才进入正式投影。
- 查询目前不能跨数据源，涉及的修订必须绑定在同一个数据源上；跨表的口径用衍生指标表达。
- `/v1` 消费接口（`metrics:query`、`metrics:explore`、`metrics:getContext`、`metrics:recall`）：请求带 `release_id` 时经 `store/` 的 `reader.current_rows` 读该版本定义与口径，复用 `service.py`，不从活表回退；不带时按 Working Copy 实时消费（`service.py` 的活读编排，口径取当前生效的指标发布批次，草稿修订不上业务库；实例开启 `DATASWARM_REQUIRE_RELEASE` 时这种请求被拒，见 [F44](../../../../docs/features/F_44_clear-active-and-unbound-live-consumption.md)）。管理接口（列表/详情/修订/发布批次/术语绑定/查询记录/反馈）仍读写 Working Copy。查询日志的 `release_id` 记 ontology Release 编号，活读时为空。
- 分析链固定版本时（`engine/release/context.py` 的 `pinned` 上下文），`store/` 的读入口（defs/revisions/bindings/concept_maps/verified_sql/releases）与 `service._resolve_release` 透明改从 Release 内容取数；新增 store 读函数若要被分析链消费，需要同样接入固定上下文分支。
- 由模型生成 SQL 的备用通路在 `generator.py`，`explore` 也使用它。
- `llm.py` 的 `call_llm_sync` 在模型没有配置、调用失败或超时时返回空字符串，不抛出异常，由调用方按「无法回答」处理，不能编造结果。模型配置读取引擎自己的 `knowledge.yaml`。

## 改哪里，验证哪里

| 改动 | 主要验证位置 |
|---|---|
| 查询、编译、校验 | `tests/unit_tests/web/test_metrics_v2_e2e.py`、`test_metrics_v4_routing.py` |
| Release 固定版本消费（`service.py`、`store/`） | `tests/unit_tests/knowledge_engine/v1/test_edke_v1_metrics.py`、`tests/unit_tests/web/test_analysis_release_pin.py` |
| 接口 | `tests/unit_tests/knowledge_engine/v1/test_edke_v1_metrics.py`、`tests/unit_tests/web/test_metrics_v2_api.py` |
| 意图解析、候选指标目录 | `tests/unit_tests/web/test_metrics_v3_llm.py` |
| 绑定与发布 | `tests/unit_tests/dataagent/test_metric_binding_generation_guard.py`、`test_semantic_availability.py` |
| 绑定术语、业务映射 | `tests/unit_tests/web/test_metric_term_binding.py`、`test_metrics_glossary_expansion.py` |
| 向量召回 | `tests/unit_tests/web/test_metrics_embedding.py` |
| 语义读取 `semantic_link/` | `tests/unit_tests/dataagent/test_semantic_link_identity.py` |

## 文档同步

改指标的数据结构、发布规则、编译或校验规则时，同步修订 `docs/specs/S_05`；涉及召回排序时同时修订 S07。提交方式见 `docs/AGENTS.md`。
