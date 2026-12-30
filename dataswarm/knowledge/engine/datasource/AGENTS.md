# 数据源登记与授权取数（dataswarm/knowledge/engine/datasource/）

管理产品能看到哪些数据：数据源类型的声明，数据源的登记、修改和删除，以及登记之后按 `source_id` 取数的统一入口。连接器本身在同级目录 `../access/`。规约见 `docs/specs/S_08`（工作空间与数据源多源）、`docs/specs/S_03`（取数执行与只读安全）。

## 模块构成

| 文件 | 职责 |
|---|---|
| `registry.py` | 数据源类型的注册表。每种类型声明表单字段、校验规则、连接引用的写法、连通性测试、产品是否开放、使用哪个执行引擎 |
| `store.py` | 数据源登记表 `dw_datasources` 的读写，每个工作空间的元数据库里各有一份；含 `credential_ref`/`credential_version` 与存量表补列 |
| `credentials.py` | 凭据提供器接口：`LocalCredentialProvider` 读元库既有凭据格式，企业适配器按 `credential_ref` 取 Secret；提供器不可用 fail-closed（503） |
| `service.py` | 数据源管理：登记、编辑、删除、连通性测试，以及查看目录、表结构和预览 |
| `access.py` | 授权取数的统一入口。`resolve_source` 确认数据源可以使用，`read` 执行一次读取。HTTP 接口、NL2SQL、分析任务、指标查询都走这里 |
| `context.py` | 向命令行和页面描述当前的工作空间和数据源：只给出类型、方言和库名，不带连接信息 |
| 接口 | HTTP 路由在 `../../service/v1/domains/data_sources.py`：数据源登记、编辑、删除、连通性测试（`:test-connection`、`:infer-schema`、`:probe`）、目录浏览、SQL 执行和元数据库 SQL；类型列表是 `GET /v1/data-source-types` |

当前开放的数据源类型有 19 种，另有 11 种（Oracle、Kafka、RESTful API 等）登记为「尚未开放」，不能使用。

## 调用链

```
登记数据源
  页面表单 → registry 里该类型的校验 → 生成连接引用 → service.create_source
    → store.insert_source（写入当前工作空间的元数据库）
    → 触发一次语义采集（../semantic/）

按 source_id 取数
  access.read({source_id, operation, ...})
    → resolve_source：source_id 必填；数据源属于当前工作空间、已启用、类型已开放
    → 按 operation 分发：context / validate / catalog / schema / schema-columns /
      values / count / preflight / query / preview
    → 连接器执行；query 和 preview 在执行前调用 sql_accounting.consume_sql 记账
```

## 本地铁律

1. 取数必须带 `source_id`，并且由 `access.py` 确认数据源属于当前工作空间、已启用、类型已开放。`db_ref` 不是选择数据源用的，只用来核对和登记的是否一致。（取数的授权边界，规约 S03、S08）
2. 所有取数通道（HTTP 接口、NL2SQL、分析任务、指标查询）都通过 `access.py` 的 `read` 取数，授权在这里统一完成。新增取数通道时也走这个入口。（统一入口，规约 S03）
3. 一个数据源只属于一个工作空间。同一个物理库在一个工作空间里只能登记一次；删除之后的 `source_id` 不能再用。（规约 S08）
4. 删除数据源、修改数据源的连接地址，要通过 `../semantic/source_changes.py`：登记信息的修改和它对指标、知识的影响在同一个元数据库事务里完成。直接改登记表会被 `store.update_source_row` 拒绝。（规约 S08）
5. 密码这类敏感字段不返回给页面，也不出现在错误信息里。（安全约束）
6. 凭据只经 `credentials.resolve_source_credential` 解析：`credential_ref` 与内联敏感字段不能同时保存；secret 变化只递增 `credential_version`，连接池按版本换代并排空旧池；Provider 不可用时返回 503，不退回缓存旧密码。

## 新增一种数据源类型

在 `registry.py` 里写一个 `SourceTypeAdapter` 的子类，用 `@register_source_type` 注册，声明字段、校验、连接引用的写法和执行引擎。需要新的连接方式时，在 `../access/connectors/` 里增加连接器并注册引擎。产品验证可用之前，`released` 保持为 False。

## 当前的行为

这一节描述代码目前怎么做，不是产品层面的约束。扩展功能时可以调整；调整之后更新这一节和对应的设计规约。

- 一次读取做一件事，由 `operation` 说明，可选的值见「调用链」。
- 修改数据源时类型不能改，要换类型只能删除后重新登记。
- 敏感字段由数据源类型的 `secret_keys` 标记。返回给页面的配置经过 `public_config` 处理，只额外暴露 `credential_ref`/`credential_version`；编辑时敏感字段留空表示沿用原来的值；错误信息里的敏感值和连接串会被替换掉（`access.py` 的 `_redacted_detail`）。
- 个人版凭据仍保存在 `dw_datasources.config`，由 `LocalCredentialProvider` 读取；企业登记只保存 `credential_ref`，由注入的 Provider 解析，缺 Provider 时本地直接拒绝。连接器把 Provider 返回的 secret 字段叠加到 `SourceDefinition.config`，SQLAlchemy Engine 池键包含凭据版本。
- `store.list_sources_readonly` 只读取现成的登记表，不会顺手建表或迁移数据，授权取数查找数据源时用的是它。`store.list_sources` 会先确保登记表存在。调用方已经持有工作空间上下文时，用 `store.list_sources_for_meta(metadata_db_ref, workspace_id)` 直接读取对应元库，避免按 `workspace_id` 再次解析工作空间。

## 改哪里，验证哪里

| 改动 | 主要验证位置 |
|---|---|
| 数据源类型的声明、字段和校验 | `tests/unit_tests/dataagent/test_source_type_conformance.py` |
| 登记、编辑、删除、连通性测试 | `tests/unit_tests/dataagent/test_datasource_service.py`、`tests/unit/channel/test_datasource_layer.py` |
| 授权取数 `resolve_source` / `read` | `tests/unit_tests/dataagent/test_unified_business_access.py` |
| `/v1` 接口 | `tests/unit_tests/knowledge_engine/v1/test_edke_v1_data_sources.py` |
| 工作空间和数据源的归属 | `tests/unit_tests/common/test_workspace_datasource_identity.py` |
| 给命令行的工作空间描述 | `tests/unit_tests/knowledge_engine/test_datasource_context_dialect.py` |
| 按类型选择连接器 | `tests/unit/channel/test_datasource_connectors.py` |
| 代码放在哪里、谁能引用连接器 | `tests/unit_tests/knowledge_engine/test_guard_layout.py` |

## 文档同步

改数据源的生命周期或取数入口时，同步修订 `docs/specs/S_08`（取数入口同时修订 S03）；提交方式见 `docs/AGENTS.md`。
