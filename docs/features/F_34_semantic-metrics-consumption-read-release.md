# 消费读切 Release 第二片：semantic:joins 与 metrics 消费族固定版本（G5 第二批之二）

## 元信息

| 项 | 值 |
|---|---|
| 日期 | 2026-12-25 |
| 范围 | `dataswarm/knowledge/engine/metrics/release_view.py`（新增）、`metrics/semantic_link/core.py`、`metrics/service.py`、`semantic/repository.py`、`semantic/service.py`、`service/v1/domains/metrics.py`、`service/v1/domains/semantic.py`、`packages/dwcli/src/dwcli/main.py`、契约产物与测试 |
| 测试基线 | `pytest tests/unit_tests/knowledge_engine/v1` 606 项通过；`tests/unit_tests/dwcli` 150 项通过；web 指标测试（v2_api 24 / v5_explore 4 / v2_e2e 16 / glossary_expansion 3）通过；`tests/unit_tests/skills` 42 项通过；契约 `--check` 一致 |
| Refs | 设计 `docs/企业版v2/OntoNexus/05-DataSwarm适配与语义版本消费.md` 消费路径矩阵；spec [S19](../specs/S_19_session-pin-and-request-context.md)、[S18](../specs/S_18_ontology-release-model.md)；前置 [F_33](F_33_glossary-consumption-read-release.md) |

## 背景

G5 第二批把 `/v1` 知识消费接口逐个切到 Release 固定内容。本片覆盖 semantic 读族与指标消费族：

- `semantic:joins` 返回快照表和人工确认的关联状态——确认是语义决策，必须固定在发布版本里；
- 指标消费三条：`metrics:query`、`metrics:explore`、`metrics:getContext`（语义上下文），它们决定口径、绑定、业务映射与编译 SQL，必须读会话固定的 Release 内容。

指标管理层（增删改查、修订、发布批次、术语绑定、健康检查、查询记录与反馈）是编辑面，保持 Working Copy 实时读。

## 决策

1. **physical 活读 + semantic 固定：混合口径。** semantic 读族里 `field-context`、`value-matches`、`vector-recall` 是物理扫描衍生数据（画像、维值字典、向量），按设计走「针对当前真实源」的活读、只要求 source 授权，不要求 Release；`semantic:joins` 的快照边取当前发布快照，人工确认覆盖层改取 Release 内容的 `semantic_join_status` 行（`latest_published_snapshot(..., join_overlay_rows=...)`）。同一接口里两种数据来源按「物理现实 vs 语义决策」划分，不把整个接口硬拆成两套读面。
2. **指标消费从 Release 内容构建 `Bundle`。** `metrics/release_view.py` 读取 Release 的 `metric_defs`、已发布 `metric_revisions`、对应 `metric_bindings`/`metric_concept_map`、`metric_verified_sql`，在内存中组装成 `Bundle`；`published_revision` 只认 `def.current_revision_id` 指向且状态为 published 的修订（不拿内容里其他已发布修订凑数）。版本里没有该指标即 `404 METRIC_NOT_FOUND`，不回落活表的当前有效发布批次。
3. **编译与校验逻辑不分叉。** `release_view` 复用 `service` 的依赖闭包、绑定状态检查、数据源解析与 `compiler.compile_spec`/`guard.check` 全套函数，只替换取数来源；`semantic_link.build_semantic_context` 引入可注入的 `ContextSource`，默认仍读活表（编辑面），`release_view` 传入基于 `Bundle` 的实现。这样口径校验、授权与编译只有一份实现。
4. **显式 `spec.release` 与固定版本冲突时拒绝。** 固定版本模式下 spec 里若声明了非 `active` 的 `release`（例如指定另一个版本），返回 `422 QUERY_PLAN_INVALID`，不做静默覆盖。
5. **查询日志记 Release 编号。** `release_view.query` 与 `service.explore` 在成功和失败路径写 `dw_metric_query_log.release_id` 都取当前固定的 ontology release id；explore 即使不走 Bundle 也带 `release_id` 入日志，便于按版本追溯。trace 中指标口径的解析仍只来自 Release 内容。
6. **`semantic:joins` 响应回显 `release_id`。** 与 `glossary:resolve` 一致，消费响应带固定版本编号，调用方可以核对实际读的版本；`semantic:joins` 额外声明 `release_id` 必填查询参数。
7. **dwcli 的 `release_id` 注入分 query 与 body 两种。** `metric-v2 context` 是 GET 查询参数，其余指标消费命令（`metric-v2 query` / `metric-v2 explore` 等）走请求体；`resolve_release` 命令统一按 `--release-id` > env `DATASWARM_RELEASE_ID` > `working-copy.active_release_id` 解析，body 路由注册 `--release-id` 并写入 `body.release_id`（原 body 用 `_replace` 保留其余字段）。
8. **`metrics:recall` 不在本片切换。** 该接口依赖 `analysis.recall`（`recall_all`、`context_pack.metric_candidates`）活表召回链，它属于第三批分析链接入范围，提前单独改造会复制一份召回逻辑。

## 拒绝的方案

- **把物理扫描读接口也要求 release。** 画像/维值字典/向量索引没有版本内隔离，挂在历史 Release 上要么跨版本兜底要么空读；按设计物理浏览走 source 授权。
- **把当前快照也快照进 Release 内容。** Release 内容只带 `physical_refs.source_ids`；物理结构是当前现实，快照版本隔离属于 G7 存储适配。当前发布的快照 + Release 确认覆盖层是现阶段可成立的最小混合。
- **`release_view` 直接调 `service.query` 并用 monkeypatch 换 store。** 隐式全局替换难以阅读且影响并发请求；显式 `Bundle` 对象加可注入 `ContextSource` 更清晰，且 `compile_only`/`query` 复用同一组 helper。
- **Release 内容里找不到指标时回退到活表已发布修订。** 固定版本的核心是不受发布后变更影响；回退等于不再固定。
- **在 `service.query` 增加 `release_id` 分支。** 编辑面/发布批次管理与消费面取数混进同一条函数会造成两套数据源条件交错；单独 `release_view` 保持 `service` 对 Working Copy/发布批次的既有语义不动。

## 验证

- `pytest tests/unit_tests/knowledge_engine/v1/test_edke_v1_metrics.py -q`（128 项）：新增「消费接口的 Release 固定版本（G5）」用例——从真实业务 sqlite 造指标、发布并导入 Release；`metrics:query` 缺 `release_id` 422、未知版本 404、`compile_only` 回显 `release_id` 且 SQL 引用 Release 指标、版本外指标 404、`spec.release` 冲突 422，执行通路返回 `commerce_gmv == 300`；`metrics:context` 从 Release 内容读出 `operator=sum`、版本外指标 400、未知版本 404、缺参 422。
- `pytest tests/unit_tests/knowledge_engine/v1/test_edke_v1_semantic.py -q`（33 项）：joins 缺参 422、未知版本 404、响应回显 `release_id`；确认 join 后旧 Release 保持 candidate，重新发布后新 Release 为 verified。
- `pytest tests/unit_tests/dwcli -q`（150 项）：新增 json body 命令注入 `release_id`、显式 `--release-id` 优先、`metric-v2 context` 走 query 参数等用例。
- `pytest tests/unit_tests/web/test_metrics_v2_api.py tests/unit_tests/web/test_metrics_v5_explore.py -q`：e2e HTTP 链路按新契约携带 `release_id`，覆盖 context/query/explore/反馈闭环；e2e fixture 把 Release 对象目录指向临时目录不碰真实数据目录。
- 契约产物重导出并与接口登记 `--check` 一致（`semantic:joins`、`metrics:query`、`metrics:explore`、`metrics:getContext` 新增强制 `release_id` 与 `x-release: required`）。
- ruff/mypy：新增/改动行零新增告警。

## 已知遗留（后续批次）

1. **`metrics:recall`**：随第三批分析链一起切换（依赖 `analysis.recall` 的召回材料）。
2. **分析链进程内直读**：`engine/analysis/` 13 个文件仍直读四域活表；需从会话 pin 把 `release_id` 带到分析实例并改用 Release 内容取数。
3. **技能脚本与宿主会话注入**：dwcli 已统一解析链，宿主创建/绑定产品会话时注入 `DATASWARM_RELEASE_ID` 尚未接线。
4. **`metrics:query` 的会话校验**：当前仅当调用方带 `session_id` 时才校验 pin；主链路从分析实例透传 `session_id` 待第三批接线。
