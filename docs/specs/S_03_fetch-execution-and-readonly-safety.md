# 取数执行与只读安全

## 元信息

| 项 | 值 |
|---|---|
| 类型 | spec |
| 关联模块 | `dataswarm/knowledge/engine/{access/connectors,sql,datasource/access.py}`、`dataswarm/knowledge/engine/analysis/{query_coordinator,query_store}.py`、`dataswarm/knowledge/engine/access/{sql_accounting,sql_dialect_ops}.py` |
| 最近一次修订日期 | 2026-12-25 |
| 关联 feature | [F_37](../features/F_37_credential-provider-and-rotation.md)、[F_38](../features/F_38_physical-source-compatibility-and-release-invalidation.md) |

## 范围 / 边界

本规约管：业务只读入口的源解析与授权、SQL 校验与只读 AST、方言判定、查询共享与缓存、物理 SQL 记账、执行结果的数据范围与截断标记。

本规约不管：任务编排与预算 policy（S02）、指标编译语义（S05）、元库 schema（S11）。

## 不变量

1. 业务只读入口统一走 `datasource/access.py` 的 `resolve_source/read`；执行**必须显式传 `source_id`**，服务先校验当前工作空间归属与有效注册，再解析连接。
2. `db_ref` 只能用于一致性校验，**不能单独授权**；工作空间可有多个接入即归属的源，无默认业务绑定。
3. 关系库共用 `SQLAlchemyConnector` 的 Engine 缓存，缓存键含数据源配置版本与凭据版本；凭据轮换建新池并淘汰、排空旧池，元库/写入仍走 `common/db_connector`，业务读**不失败回退旧池**。
4. 源配置代次和指纹区分连接；SQLite 连接使用 `mode=ro`。
5. SQL 执行环境由服务端返回 `source_type/engine/sql_dialect/target_sql_dialect/capabilities`；NL2SQL 不再本地解析 ref 决定方言。
6. 目录/字段使用同一连接器；材料保留 `dataset/sql_identifier/sql_dialect/queryable`；同名 schema 与字面点号不靠裸表名猜测。
7. 时间桶与限行辅助函数集中在 `common/sql_dialect_ops.py`；发布指标补 PG/Hologres 与 T-SQL 时间族，`result_check` 按实际方言解析。
8. 共享 `preflight` 返回 `CHECKED/SKIPPED`；SQL Server 与 sampled 明确跳过数据库计划检查；DDL 只提供结构；`STATIC_ONLY, executed=false` 时事实取数在能力边界拒绝，不能把 DDL 映射成可查询 DuckDB。
9. 查询返回 `data_scope` 与原有 sample/materialize 截断字段；输出 `truncated` 与输入完整性分开；`TaskResult`、inspect/reuse/compute 继承范围与 limitations。
10. `SQLAdmissionError` 把预算拒绝**原样传回**分析生命周期，不包装成可修 SQL 错误。
11. SQL 记账走中立钩子：执行层依赖 common 回调，**不向上 import** 分析预算服务。
12. 只读由 AST 校验强制（回归 `test_readonly_query_ast.py`），不依赖 SQL 文本约定。
13. 数据源凭据经 `CredentialProvider` 解析：个人版读取工作空间元库既有凭据格式，企业适配器按 `credential_ref` 取当前版本；提供器不可用时返回可重试的 `CREDENTIAL_UNAVAILABLE`，不得退回缓存旧凭据建新连接。凭据与 SQL 参数不进入日志、错误消息和公开响应，只暴露 `credential_ref`/`credential_version`（F_37）。
14. Release 发布/导入与干跑按当前活源校验引用表列存在性与工作台声明类型兼容；源不可达返回可重试的 `SOURCE_UNAVAILABLE` 且不产生写入/不标 invalid。已确认的表列删除、类型不兼容或源删改址使引用它的 active Release 永久 invalid，单向不恢复（F_38）。

## 接口契约

- `datasource/access.py`：`resolve_source(source_id)` 校验归属并解析连接；`read` 执行只读读取。NL2SQL 经 `dw_client → dwcli datasource read → HTTP`，分析及指标预览进程内调用同一服务。
- `query_coordinator.py` / `query_store.py`：直接 SQL 与指标编译都在 `execute` 的 guard 之后协调相同物理读取。首版仅相同 SQL 文本与参数，另纳入分析/源配置/行数限制/结构版本等身份；易变函数、未知 UDF 与临时 scope 绕过共享。元库 `dw_analysis_query_runs`（SQLite/MySQL）原子登记执行权、心跳与带类型 JSON 原始结果；等待在事务外，不增加模型调用或动作轮次。成功结果默认复用 300 秒。
- `common/sql_accounting.py`：物理 SQL 记账的中立回调钩子。
- `common/sql_dialect_ops.py`：方言相关的时间桶/限行辅助。

## 数据结构 / 状态机

- 执行环境：`{source_type, engine, sql_dialect, target_sql_dialect, capabilities}`。
- 查询结果：`data_scope`（源数据完整性/范围）+ `truncated` + `limitations`；`preview`/分页截断与 `data_scope` 分开。
- 共享记录：`dw_analysis_query_runs`（执行权、心跳、原始结果）。
- admission 结果：`CHECKED` / `SKIPPED` / `STATIC_ONLY`。

## 与其它 spec 的关系

- 上游：S02 发起查询提案并做预算预留。
- 下游：S04 消费结果登记证据；S05 指标编译生成受控 SQL。
- 治理：S11 定义元库表与方言；S08 定义 `source_id` 与多源归属。
