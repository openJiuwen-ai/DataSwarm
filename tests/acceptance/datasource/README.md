# DataAgent 数据源接入扩展

本模块为 DataAgent 增加数据库、文件、对象存储和远端文件的统一接入能力。数据源通过注册表声明配置字段和执行引擎，连接器提供目录、字段、预览与查询接口；保存后的配置可继续用于数据浏览、分析查询和知识候选派生。

## 接入类型与实现

本次扩展包含以下 14 类数据源，继续兼容已有的 CSV、Excel、MySQL 和 Doris 接入。

| 接入类型 | 引擎 | 实现方式 |
| --- | --- | --- |
| PostgreSQL、Hologres、SQL Server | `sqlalchemy` | 连接数据库，通过对应方言和 ref codec 读取元数据、执行只读查询。Hologres 使用 PostgreSQL 协议。 |
| Parquet、JSON、S3、OSS | `duckdb` | 将文件映射为可查询的表；对象存储通过 DuckDB `httpfs` 和 S3 兼容接口读取。 |
| DuckDB 原生文件 | `duckdb` | 只读打开已有数据库文件，读取多个 schema 下的表、视图和字段，直接执行 SQL。 |
| MongoDB、Redis、HBase | `sampled` | 采样推断字段，将有界数据物化到 DuckDB 后执行 SQL。 |
| FTP / SFTP、HDFS | `staged` | 将远端文件暂存到本地，再交由 DuckDB 读取；HDFS 使用 WebHDFS。FTP / SFTP 共用一个接入类型。 |
| DDL | `schema_only` | 解析表结构，提供目录、字段和知识候选所需元数据。 |

## 主要功能

- **配置与凭据管理**：按类型生成配置字段，检查驱动是否可用；保存配置、脱敏回显，并按数据源归属和工作空间绑定查找凭据。
- **统一元数据接口**：规范化目录、字段、主键、注释等结构；索引、外键或 DDL 不受支持时返回明确的能力状态。
- **查询与数据浏览**：按源类型选择方言，执行只读校验和结果行数限制；前端支持未知总行数分页、采样及截断提示、失败重试和过期响应隔离。
- **数据源管理与知识候选**：通过 ref codec 连接保存配置与数据源接口，生成 schema 快照，在绑定工作空间派生并持久化知识候选。
- **语义采集与召回**：绑定、手动采集及临时分析范围回流共用采集入口，按源能力生成物理语义快照、字段画像和维度值字典；发布后同步 schema 向量。
- **远端文件缓存**：按源身份隔离暂存内容，并检查缓存期限、配额及快照完整性。

## 代码结构

| 模块 | 职责 |
| --- | --- |
| [datasource/registry.py](../../../dataswarm/knowledge/engine/datasource/registry.py) | 类型注册、配置字段、驱动依赖、参数校验与 ref 构造。 |
| [datasource/service.py](../../../dataswarm/knowledge/engine/datasource/service.py)、[store.py](../../../dataswarm/knowledge/engine/datasource/store.py) | 数据源创建、更新、保存、绑定及凭据回读。 |
| [connectors/base.py](../../../dataswarm/knowledge/engine/access/connectors/base.py)、[manager.py](../../../dataswarm/knowledge/engine/access/connectors/manager.py) | `SourceDefinition`、能力协议、引擎注册与连接器创建。 |
| [sqlalchemy_connector.py](../../../dataswarm/knowledge/engine/access/connectors/sqlalchemy_connector.py)、[duckdb_connector.py](../../../dataswarm/knowledge/engine/access/connectors/duckdb_connector.py) | 数据库 SQL 查询，以及本地文件和对象存储查询。 |
| [duckdb_native.py](../../../dataswarm/knowledge/engine/access/connectors/duckdb_native.py) | 原生 DuckDB 文件的只读连接、多 schema 目录、字段约束及持久 DDL。 |
| [sampled_connector.py](../../../dataswarm/knowledge/engine/access/connectors/sampled_connector.py)、[staged_connector.py](../../../dataswarm/knowledge/engine/access/connectors/staged_connector.py) | 非 SQL 存储的采样物化、远端文件暂存与缓存。 |
| [schema_only_connector.py](../../../dataswarm/knowledge/engine/access/connectors/schema_only_connector.py) | DDL 解析与结构访问。 |
| [ref_codec.py](../../../dataswarm/knowledge/engine/access/ref_codec.py)、[db_connector.py](../../../dataswarm/knowledge/engine/access/db_connector.py)、[dialect_registry.py](../../../dataswarm/knowledge/engine/access/dialect_registry.py) | 引用编解码、数据源接口路由、SQL 方言与类型归一。 |
| [business_data/codec_impl.py](../../../dataswarm/knowledge/engine/access/business_data/codec_impl.py)、[databases/service.py](../../../dataswarm/knowledge/engine/databases/service.py) | 数据浏览 DAO、目录和字段读取、预览与 schema 快照。 |
| [knowledge/schema_candidates.py](../../../dataswarm/knowledge/engine/knowledge/schema_candidates.py) | 根据源结构派生知识候选。 |
| [semantic/adapters](../../../dataswarm/knowledge/engine/semantic/adapters)、[semantic/service.py](../../../dataswarm/knowledge/engine/semantic/service.py) | MySQL 深度元数据采集及通用连接器采集，编排差分、图发布、维值和向量同步。 |
| [nl2sql/scripts](../../../jiuwenswarm/resources/agent/workspace/skills/nl2sql/scripts) | 分析工具的表检索、字段读取与维度值查询，保留原生库的 schema 限定表名。 |
| [前端数据管理模块](../../../jiuwenswarm/channels/web/frontend/src/features/data-management) | 元数据展示、数据预览和分页状态。 |

数据源创建时由 service 调用 adapter 校验并保存配置。读取时由 `ConnectorManager` 加载配置、构造 `SourceDefinition`，再按注册引擎创建连接器。数据源查询通过 ref codec 解析目标和绑定身份，使用同一份源配置。

## 安装与配置

使用 Python 3.11–3.13，先按仓库说明安装项目依赖，再按目标类型选择额外驱动。例如，在仓库根目录执行：

```sh
python -m pip install -e ".[ds-postgres]"
```

| 可选依赖 | 用途 |
| --- | --- |
| `ds-postgres` | PostgreSQL、Hologres 的 psycopg 驱动。 |
| `ds-sqlserver` | SQL Server 的 pyodbc 驱动；另需安装系统 ODBC Driver。 |
| `ds-mongodb`、`ds-redis`、`ds-hbase` | 对应存储客户端；HBase 需要 Thrift 服务。 |
| `ds-ftp` | SFTP 的 Paramiko 客户端；FTP 使用标准库。 |
| `ds-hdfs` | WebHDFS 客户端依赖。 |
| `ds-all` | 聚合上述依赖，但不包含需要系统 ODBC Driver 的 `ds-sqlserver`。 |

配置字段以类型注册表为准。关系型数据库填写地址、库名及认证参数；文件源填写 `location` 和可选表名；远端文件填写协议、路径和格式。Redis 必须显式声明逻辑表，例如 `hash:orders:*`、`stream:events` 或 `zset:ranking`。

`POST /api/dataagent/datasource/create` 成功返回 HTTP 200 + `ok:true`；参数或业务校验失败返回
400 + `ok:false`，已有绑定冲突返回 409（保留 `error_code/detail`），服务端异常返回 500。
调用方须同时检查状态码和响应体，失败时不继续绑定或等待采集。

DuckDB 原生文件使用 `type="duckdb"`，配置只需 `location`，例如 `{"location": "D:/data/analytics.duckdb"}`。在新增数据源的关系型数据库分组选择 `DuckDB (Native File)`，填写运行 DataAgent 的机器可访问的已有文件路径，测试连接后保存并绑定工作空间。相对路径以 `JIUWENSWARM_DATA_ROOTS` 的首个目录（默认 `data/`）解析；不需要填写表名。

S3 / OSS 还需按服务填写 endpoint、region 和认证参数。OSS 使用 S3 兼容端点，并显式设置对应地域及 `url_style="vhost"`。SFTP 使用可信的 `known_hosts` 或 `host_key_sha256` 校验服务器身份。

## 调用示例

以下示例读取已有的 `data/orders.parquet`，展示连接器的目录、结构、预览与查询接口。在仓库根目录运行：

```python
from dataclasses import asdict
from pathlib import Path

from dataswarm.knowledge.engine.access.connectors.base import SourceDefinition
from dataswarm.knowledge.engine.access.connectors.manager import ConnectorManager

source = SourceDefinition(
    source_id="local-orders",
    source_type="parquet",
    name="Orders",
    engine="duckdb",
    config={
        "location": str(Path("data/orders.parquet").resolve()),
        "table_name": "orders",
    },
)
manager = ConnectorManager(
    lambda source_id: asdict(source) if source_id == source.source_id else None
)

with manager.get(source.source_id) as connector:
    print(connector.catalog()["datasets"])
    print(connector.schema("orders")["columns"])
    print(connector.preview("orders", limit=10)["rows"])
    print(connector.query('SELECT COUNT(*) AS n FROM "orders"')["rows"])
```

示例使用内存中的配置加载函数，不保存数据源，也不代替 adapter 参数校验。应用中的创建和更新操作应通过 `datasource/service.py`；读取已保存数据源时可使用 `get_connector_manager()`。连接器支持上下文管理器，退出时调用 `close()`。

读取已有 DuckDB 原生文件时，将示例中的 `source_type` 改为 `"duckdb"`，配置改为 `{"location": str(Path("data/analytics.duckdb").resolve())}`。连接器目录分别返回 `schema` 和 `name`；数据源接口使用完整表名，例如 `"main"."orders"`，避免不同 schema 的同名表混淆。预览和查询示例：

```python
with manager.get(source.source_id) as connector:
    print(connector.schema('"main"."orders"')["columns"])
    print(connector.preview('"main"."orders"', limit=10)["rows"])
    print(connector.query('SELECT COUNT(*) AS n FROM "main"."orders"')["rows"])
```

## 语义采集

MySQL 保留原有专用采集器；其余已发布类型复用连接器的目录、字段和查询能力。工作空间可以采集本空间注册的源，或已绑定的跨空间源。后台任务按工作空间和源去重，并在结束时关闭连接器。

| 来源 | 结构与画像 | 维度值范围 |
| --- | --- | --- |
| 数据库、本地文件、对象存储 | 从目录读取结构，以有界样本生成画像；通用数据库采集器不补造连接器未提供的外键、索引或视图信息。 | 非敏感文本列的低基数取值；超过上限的列不进入字典。 |
| MongoDB、Redis、HBase | 保存本次采样观察到的字段、类型和覆盖情况。字段未命中或类型漂移记为待确认观察，不直接判定物理删除或使指标绑定失效。 | 仅当前有界样本中的观察值，不代表完整枚举。 |
| FTP / SFTP、HDFS | 采集本次暂存文件的结构和有界画像。 | 当前暂存文件范围内的低基数取值。 |
| DDL | 只生成结构快照和 schema 向量文档。 | 跳过画像与维度值抽取，原因是 `metadata_only`。 |

绑定和成功使用临时范围的分析响应包含 `semantic_collection`：接受采集时返回 `run_id` 与 `run_status`，不支持、禁用、无授权或启动失败时返回明确状态。调用方可通过 `GET /api/dataagent/semantic/runs/{run_id}` 读取最终状态，以及 `diagnostics` 中的维值、向量、影响传播和采集范围信息。`queued` 只表示任务已接受，不表示采集完成。

手动采集已保存的数据源：

```http
POST /api/dataagent/semantic/runs
Content-Type: application/json

{"source_id":"local-orders","include_profile":true,"profile_sample_rows":1000}
```

请求使用应用现有的工作空间上下文。每日调度仍由 `DATAAGENT_SEMANTIC_P0_ENABLED` 控制；该开关不禁用绑定和查询回流。维值读取只使用最近成功发布的快照，暂存或失败代不参与召回。schema 向量按源隔离更新，并保留完整表标识以区分不同 schema 的同名表；未配置嵌入服务时明确返回 `embedding_not_configured`。

图发布沿用已有 Semantica / Neo4j 服务，通过运行时的 `SEMANTICA_URI`、`SEMANTICA_USERNAME`、`SEMANTICA_PASSWORD` 和可选 `SEMANTICA_DATABASE` 配置（前端设置页「知识图库 → Neo4j 连接」）。图投影由开关 `SEMANTICA_GRAPH_ENABLED`（同一设置页，默认关）控制：关闭时任务降级——跳过整段图投影、快照照常作为已发布版本参与召回，run 诊断以 `graph: {"status": "unavailable", "reason": "graph_projection_disabled"}` 标记，打开开关后下一次采集自动重建图投影；开关开启但服务不可用时任务仍记录失败，暂存快照不参与召回。嵌入服务则是独立的可选增强。

## 使用限制

- DDL 只有结构，没有业务数据，不提供数据预览或 SQL 查询。
- DuckDB 原生文件仅支持已有本地数据库，不创建新库、不写入源文件，也不接入远端 URI、内存库或文件通配符。原生库连接禁用外部文件读取与扩展自动加载；依赖外部文件或扩展的视图可能无法查询。使用前应关闭占用该文件的写连接；索引和外键详情暂不提供。
- MongoDB、Redis、HBase 的 SQL 在物化后的数据上执行。采样或达到物化上限时会返回相应标记，截断结果不能当作全量统计。Redis 只支持声明的 Hash、Stream、ZSet 逻辑表，不自动扫描整个键空间。
- 数据浏览每页最多 1,000 行，预览窗口最多 10,000 行；未知总量返回 `null`。查询结果行数限制不等于扫描量或执行时间限制。
- S3 / OSS 使用 S3 兼容读取接口，Hologres 复用 PostgreSQL 协议；厂商专有认证和扩展语义不属于通用适配保证。
- SFTP 当前使用密码认证并拒绝未知主机密钥；WebHDFS 使用简单用户认证。远端文件的目录和结构访问也可能触发暂存下载。
- 应用只读校验不能替代数据库账号权限，连接账号应按实际需要配置只读权限。

## 测试入口

[pr_regression_tests.json](pr_regression_tests.json) 列出相关后端测试。可先运行注册契约、保存配置和浏览 DAO 的测试：

```sh
python -m pytest -q --no-cov tests/unit_tests/dataagent/test_source_type_conformance.py tests/unit_tests/dataagent/test_saved_source_governance.py tests/unit_tests/dataagent/test_codec_business_dao.py
```

本目录还提供固定 fixture 与集成脚本，检查创建、更新、绑定、浏览、查询和知识候选处理：

```sh
python -I tests/acceptance/datasource/batch1/make_fixture.py artifact/datasource-validation/fixture
python tests/acceptance/datasource/batch17/verify_gates.py --sources ddl,parquet,csv,json
python tests/acceptance/datasource/duckdb_native/verify_gates.py
```

Redis 和已有 PostgreSQL 实例的参数见 [本地集成脚本说明](batch17/README.md)。统一运行器 `run_validation.py` 可按 `--batches` 选择脚本；涉及外部服务的脚本需要预先准备对应的专用测试环境。

[DuckDB 原生文件验收脚本](duckdb_native/README.md) 在临时目录创建小型数据库，覆盖接入、浏览、SQL 分析和知识候选持久化，结束后清理本次创建的数据。

多源语义链路测试使用临时 CSV、JSON、Parquet、Excel、DuckDB 原生文件和 DDL，验证快照、画像、维值持久化与发布失败隔离。图发布和嵌入采用确定性测试替身，不调用外部 LLM；数据库和云端连接器的适配契约测试不等同于厂商实例验收。

```sh
python -m pytest -q --no-cov tests/unit_tests/dataagent/test_semantic_connector_adapter.py tests/unit_tests/dataagent/test_semantic_multisource_pipeline.py tests/unit_tests/dataagent/test_semantic_sampled_diff.py
```

前端预览测试从 `jiuwenswarm/channels/web/frontend` 目录执行：

```sh
npm run test:data-preview
```
