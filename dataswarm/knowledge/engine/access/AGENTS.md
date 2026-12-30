# 接入模块（dataswarm/knowledge/engine/access/）

引擎里唯一打开业务库连接的地方：连接器、连接引用（db-ref）的解析、SQL 方言、只读校验、业务库的库表浏览。数据源怎么登记在同级目录 `../datasource/`；登记好之后按 `source_id` 取数也在那里（`../datasource/access.py`）。规约见 `docs/specs/S_03`（取数执行与只读安全）。

## 模块构成

| 文件或目录 | 职责 |
|---|---|
| `connectors/` | 连接器：按数据源类型声明的执行引擎，实现连接、目录、表结构、查询和预览 |
| `connectors/` 下的五个连接器实现 | `duckdb_connector.py`、`sqlalchemy_connector.py`、`sampled_connector.py`、`staged_connector.py`、`schema_only_connector.py`，与下面「执行引擎」表里的五行一一对应 |
| `connectors/` 下的文件探查工具 | `duckdb_native.py`、`sqlite_file.py`：以只读方式探查本地的 DuckDB 文件和 SQLite 文件 |
| `connectors/base.py` | 连接器的基类和公共结构：`Connector` 基类、统一的返回体 `build_catalog` / `build_schema`、能力协议、引擎注册表 |
| `connectors/manager.py` | 按数据源的登记信息找到执行引擎，创建连接器 |
| `connectors/sql_guard.py` | 只读 SQL 的校验 `validate_read_only_sql`；文件源物化专用的写语句白名单 `parse_write_sql` |
| `connectors/errors.py` | 连接器对外抛出的错误类型 |
| `connectors/paths.py` | 本地文件路径的解析规则：只允许访问指定数据目录里的文件 |
| `connectors/database_scope.py` | MySQL 一族数据源声明的数据库范围，SQL 不能超出这个范围 |
| `db_connector.py` | 按连接引用（db-ref）工作的入口：解析连接引用、连接、查询、读表结构、执行前预检、探活。各种数据库协议的 `RefCodec` 实现也在这里 |
| `ref_codec.py` | 连接引用编解码器的注册表：一种连接地址的写法对应一个 codec，新的写法在这里注册 |
| `dialect_registry.py` | 数据源类型到 SQL 方言和能力的映射：标识符的引号、系统 schema、类型归类 |
| `sql_dialect_ops.py`、`sql_parameters.py` | 生成 SQL 的小工具：按方言限制行数、引用表名、时间分桶、绑定参数 |
| `sql_accounting.py` | 执行 SQL 前的计数钩子。分析任务借它给每条 SQL 记账，接入模块不需要知道分析的存在 |
| `connection_options.py` | 连接选项的校验：PostgreSQL 的 schema、SQL Server 的加密选项 |
| `business_data/` | 业务库的库表浏览：列库、列表、表详情、数据预览。其中 `sqlite_impl.py`、`doris_impl.py`、`duckdb_impl.py` 是三种固定实现，`codec_impl.py` 面向已经登记的数据源类型 |
| `dw_layer.py` | 按表名前缀推断数仓分层（`ods_`、`dwd_`、`dws_`、`ads_`） |

执行引擎有五个，数据源类型用哪一个在 `../datasource/registry.py` 里声明：

| 引擎 | 数据源类型 | 取数方式 |
|---|---|---|
| `duckdb` | CSV、Excel、Parquet、JSON、S3、OSS、DuckDB 文件 | 用 DuckDB 把文件当作表来查询 |
| `sqlalchemy` | MySQL、Doris、PostgreSQL、Hologres、SQL Server、SQLite | 直接连接数据库 |
| `sampled` | MongoDB、Redis、HBase | 先采样推断结构，再把有限条数的数据物化到 DuckDB 里查询 |
| `staged` | FTP / SFTP、HDFS | 先把远端文件下载到缓存，再用 DuckDB 查询 |
| `schema_only` | DDL 文本 | 只有表结构，没有数据 |

## 调用链

```
按 source_id 取数（产品功能的标准路径，入口在 ../datasource/access.py）
  read({source_id, operation, ...})
    → resolve_source：source_id 必填，数据源属于当前工作空间并且已启用
    → ConnectorManager.get：按登记的类型找到执行引擎，创建连接器
    → connector.query：先过 validate_read_only_sql，再执行

按连接引用取数（引擎读取结构、访问自己的元数据库时使用）
  db_connector.query / query_dict / tables / schema(db_ref, ...)
    → codec_for 找到这种连接引用的 codec → 解析并打开连接 → 执行
```

## 本地铁律

1. 打开业务库连接的代码（引入数据库驱动、调用 `connect`）只能出现在这个目录里，其他模块取数时调用这里的函数。唯一的例外是引擎自己的登记库（`../common/workspace_store.py`）。（守护测试检查）
2. 接入层（这个目录和 `../datasource/`）以外的代码，只能引用接入层的这些模块：`db_connector`、`dialect_registry`、`ref_codec`、`sql_dialect_ops`、`sql_accounting`、`connection_options`、`sql_parameters`、`connectors.base`、`connectors.errors`、`connectors.manager`、`connectors.database_scope`、`connectors.paths`、`connectors.sql_guard`、`business_data`。连接器的具体实现不对外；确实需要对外开放新模块时，在守护测试的 `ACCESS_CONTRACTS` 名单里登记并写明原因。（守护测试检查）
3. 判断一条 SQL 是否只读，全仓只用 `connectors/sql_guard.py` 的 `validate_read_only_sql`。新增加的执行路径也调用它，不要另写一套判断，避免各处的判断不一致。（设计约定）

产品对用户的数据库只读，这是产品层面的决定，见 `../AGENTS.md`。

## 新增或修改连接器

- 执行引擎和连接器类通过 `@register_engine` 对应，重名注册会报错。数据源类型使用哪个引擎，只在 `../datasource/registry.py` 里声明，这里不另存一份对应关系。
- 连接器能做什么，由它实现了哪个能力协议决定：支持 SQL 查询的实现 `SqlQueryable`，支持扫描的实现 `TabularScannable`，只有结构的实现 `MetadataOnly`。`query`、`preview` 不要写成基类里只会报错的占位方法，否则不支持 SQL 的连接器也会被当成支持。
- DuckDB、关系库和远端文件三类连接器解析本地文件路径时使用 `connectors/paths.py`，只允许访问指定的数据目录。新增处理本地文件的连接器时也使用它。
- 对外抛错使用 `connectors/errors.py` 里的错误类型，上层按错误类型决定返回给页面的状态码。

## 当前的行为

这一节描述代码目前怎么做，不是产品层面的约束。扩展功能时可以调整；调整之后更新这一节和对应的设计规约。

- 写语句目前只用于一种情况：把本地的 CSV、Excel 文件源物化成 DuckDB 里的表。这条路径使用 `parse_write_sql` 的白名单（`CREATE TABLE`、`INSERT`、`DROP TABLE`、`ALTER TABLE`、`TRUNCATE`、`COPY ... TO`），只能写物化产生的表，不能修改源文件。
- `validate_read_only_sql` 按数据源的方言解析 SQL，要求只有一条语句，拒绝写操作；在 DuckDB 上还拒绝读取数据源之外的文件和外部函数。
- 数据源连接先经 `datasource.credentials.resolve_source_credential` 取凭据与版本；SQLAlchemy 连接器的 Engine 缓存按 `(source_id, config_version, credential_version, 配置指纹)` 键控，新键建立时淘汰并 `dispose` 同源旧 Engine（停止分配新请求，在途连接归还后关闭）；Provider 不可用时抛 `CredentialUnavailableError`，不退回缓存旧凭据。

## 改哪里，验证哪里

| 改动 | 主要验证位置 |
|---|---|
| 只读校验、DuckDB 读取外部文件的限制 | `tests/unit_tests/dataagent/test_db_connector_readonly_guard.py`、`test_acceptance_negative_sql_safety.py`、`test_duckdb_external_access.py`、`tests/unit/channel/test_duckdb_warehouse.py` |
| 连接器 | `tests/unit/channel/test_datasource_connectors.py`、`tests/unit_tests/dataagent/test_duckdb_native_connector.py`、`test_schema_only_connector.py` |
| 数据库范围、各种数据库协议的元数据读取 | `tests/unit_tests/dataagent/test_database_scope.py`、`test_sql_family_metadata.py` |
| 库表浏览 | `tests/unit/channel/test_databases_layer.py`、`tests/unit_tests/dataagent/test_sqlite_bound_business_dao.py` |
| 代码放在哪里、谁能引用连接器 | `tests/unit_tests/knowledge_engine/test_guard_layout.py` |

## 文档同步

改只读判定、取数入口或对外开放的模块时，同步修订 `docs/specs/S_03`；提交方式见 `docs/AGENTS.md`。
