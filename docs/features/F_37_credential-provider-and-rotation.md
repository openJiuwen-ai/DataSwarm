# 数据源凭据提供器、secret 引用与轮换连接池（G6 第一批）

## 元信息

| 项 | 值 |
|---|---|
| 日期 | 2026-12-25 |
| 范围 | `dataswarm/knowledge/engine/datasource/credentials.py`（新增）、`datasource/{service,store,access}.py`、`access/connectors/{base,errors,manager,sqlalchemy_connector}.py`、`service/v1/domains/data_sources.py`、`service/v1/mapping.py`、`deploy/schema/ddl/dw_datasources.ddl.{sqlite,mysql}.sql`、测试与契约产物 |
| 测试基线 | `pytest tests/unit_tests/dataagent/test_credential_provider.py` 11 项通过；数据源/凭据/契约/守护相关套件 280 项通过（其中 `test_registry_catalog_has_categories_and_planned_types` 因环境缺 ftp 驱动为存量失败）；`edke_contract.py --check` 一致 |
| Refs | 设计 `docs/企业版v2/OntoNexus/03-数据源凭据与SQL访问.md` §1/§2/§6、`02-EDKE接口与执行上下文.md` §2.1；spec [S03](../specs/S_03_fetch-execution-and-readonly-safety.md)、[S08](../specs/S_08_workspace-and-multi-source.md)、[S17](../specs/S_17_edke-v1-api.md) |

## 背景

G5 之后数据源仍把密码等敏感字段直接混在 `dw_datasources.config` 里，由 `db_connector` 的四元组查询和 SQLAlchemy 连接器的进程缓存各自保管；凭据轮换靠全局失效并清理全部 Engine，且没有企业 secret 引用的登记字段与版本概念。G6 第一批把凭据解析收敛为 `CredentialProvider` 接口，引入 `credential_ref`/`credential_version`，并让连接池按凭据版本换代、旧池排空、提供器不可用时 fail-closed。

## 决策

1. **凭据解析独立成接口。** 新增 `engine/datasource/credentials.py`：`CredentialProvider.get_credential(workspace_id, source_id, credential_ref)` 与 `credential_version(...)` 返回 `SourceCredential(version, values)`。`LocalCredentialProvider` 读取工作空间元库既有 `dw_datasources.config` 格式中的 secret 字段（`password`/`secret_key` 等，由数据源类型的 `secret_keys` 声明），不改变个人版本地凭据存储格式；企业适配器通过 `set_credential_provider`/`use_credential_provider` 注入，从 Secret Manager 按 ref 取当前版本。
2. **secret 引用与版本进入数据源登记。** `dw_datasources` 双方言 DDL 新增 `credential_ref`（默认空串）与 `credential_version`（默认 1），`_ensure_source_columns` 为存量表补列。`POST/PATCH /v1/workspaces/{workspace_id}/data-sources` 接受可选 `credential_ref`；若同时提供内联敏感字段返回 `400 CREDENTIAL_REF_CONFLICT`，企业登记只存引用；`credential_version` 仅在 secret 字段变化时递增，单纯凭据轮换不改变 `config_version`/`binding_generation`，不触发语义影响传播（S08 既有约定）。本地 Provider 遇到带 `credential_ref` 的行显式失败，避免把引用当空密码连接。
3. **连接器按当前 Provider 解析并携带版本。** `ConnectorManager.source()` 每次请求从已加载的源行经 `resolve_source_credential` 解析凭据，把 `values` 叠加到非敏感配置上，并把 `credential_version` 传入 `SourceDefinition`；`SQLAlchemyConnector._engine` 的缓存键包含凭据版本与配置指纹，生成新键时先从缓存移除并 `dispose()` 同源旧 Engine（SQLAlchemy `dispose()` 关闭空闲连接、已借出连接在归还后关闭，即新池启用、旧池停止分配并排空）。
4. **Provider 不可用时 fail-closed。** `CredentialUnavailableError`（继承连接器错误）在 `ConnectorManager` 建源定义时抛出，不读写旧 Engine、不退回缓存的旧密码；`/v1` 经 `mapping.translate` 映射为 `503 CREDENTIAL_UNAVAILABLE`（可重试）。数据源登记/更新前探测也先解析 Provider，解析失败返回同一错误码且不落库。
5. **公开响应只暴露引用与版本。** `getDataSource`/`listDataSources` 与取数环境字段新增 `credential_ref`、`credential_version`，不返回任何 secret 字段；`list_datasources` 的公开配置仍经 `public_config` 脱敏。
6. **测试基线固化读写语义。** 覆盖本地 Provider 读取/版本、轮换只递增版本、外部 ref 本地拒绝、外部 Provider 按 ref 取值、不可用映射 503、连接池换代排空、带 ref 登记只存引用且与内联密码互斥、经 `access.resolve_source` 的凭据注入。

## 拒绝的方案

- **只为凭据轮换清空全局缓存并重建所有连接池。** 会把无关数据源全部踢下线，且在途请求无法优雅结束；按源版本换键、只排空同源旧池。
- **Provider 解析失败时回退到缓存旧凭据。** 明确违背设计「Secret Manager 暂不可用时不使用陈旧缓存凭据新建连接」；失败即 `503 CREDENTIAL_UNAVAILABLE`。
- **允许 `credential_ref` 与明文密码同时保存。** 会出现两个真源，企业登记容易把 Secret Manager 之外的明文落入业务元库；登记期直接拒绝。
- **把 `credential_ref` 凭证版本放进 `config` JSON。** 版本是独立字段且会参与轮换同步；独立列便于查询与后续控制面引用。

## 验证

- `pytest tests/unit_tests/dataagent/test_credential_provider.py -q`（11 项）：本地读取与版本、轮换版本递增且 `config_version`/`binding_generation` 不变、外部 ref 本地拒绝、外部 Provider 注入与 fail-closed、503 映射、Engine 换代且旧池 `dispose`、登记 `credential_ref` 不存密码、与内联密码冲突、`access.resolve_source` 解析凭据、更新源轮换。
- `pytest tests/unit_tests/knowledge_engine/v1/test_edke_v1_data_sources.py tests/unit_tests/knowledge_engine/v1/test_edke_v1_contract.py tests/unit_tests/knowledge_engine/test_guard_layout.py`：全部通过（契约产物已重导出；OPENAPI 新增 `credential_ref`/`credential_version` 与 `CREDENTIAL_REF_CONFLICT`，通用错误码总数 120）。
- 既有数据源/凭据回归：`test_bound_source_credentials.py`、`test_datasource_store.py`、`test_unified_business_access.py`、`test_datasource_layer.py` 通过（仅 ftp 驱动缺失用例为环境存量失败）。

## 已知遗留（G6 后续批次）

1. **企业 Secret Manager Provider 适配**：G6 当前只交付接口、登记字段与测试用可注入 Provider；真实 Secret Manager/K8s Secret 读取与最小权限 workload identity 在 G11 企业部署接入。
2. **完整 `db_ref` 直连路径统一**：`db_connector` 按连接四元组的本地凭据查找仍服务元库/兼容调用；source_id 产品取数路径已走 Provider，后续企业远程路径如继续使用完整 ref 需接入同一 Provider 与版本换代。
3. **物理源兼容校验与 Release 失效接线**：已由 [F_38](F_38_physical-source-compatibility-and-release-invalidation.md) 承接；数据源配置状态机/条件 generation 等控制面条目仍在 G6 后续/企业接入批次。
