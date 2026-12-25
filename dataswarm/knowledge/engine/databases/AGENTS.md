# 库表浏览（dataswarm/knowledge/engine/databases/）

数据资产页面浏览业务库时使用：列出数据库和表、查看表详情、预览表数据、按表名搜索、检查数仓分层是否有缺失，以及一次读取多张表的结构。全部是只读操作。取数前的授权规则见 `../datasource/AGENTS.md`，相关规约见 `docs/specs/S_03`（取数执行与只读安全）。

## 模块构成

| 文件 | 职责 |
|---|---|
| 接口 | HTTP 路由和授权在 `../../service/v1/domains/data_sources.py`。每个请求在地址里带 `source_id` 确认数据源可以使用，再把数据源的连接引用交给业务层 |
| `service.py` | 业务编排：数据库、表、表详情、预览交给 `../access/business_data/` 里对应数据库类型的实现；表名搜索和分层检查使用 `../access/db_connector.py` |

## 接口

接口都在 `/v1/workspaces/{workspace_id}/data-sources/{source_id}` 之下：

| 地址 | 用途 |
|---|---|
| `GET .../catalog/schemas` | 列出一个数据源里的数据库。列出工作空间里登记的数据源用 `GET /v1/workspaces/{workspace_id}/data-sources` |
| `GET .../catalog/tables` | 列出一个数据库里的表 |
| `GET .../catalog/tables/{table}` | 一张表的详情：建表语句、列、索引、行数 |
| `GET .../catalog/tables/{table}/page`、`.../tables/{table}/preview` | 预览表数据：`page` 带偏移分页，`preview` 读取开头一段并说明范围 |
| `GET .../catalog/tables:search` | 按表名搜索 |
| `GET .../catalog:schema-gap` | 检查各个数仓分层里是否有表 |
| `POST .../catalog/tables:schema-snapshot` | 一次读取多张表的结构、索引和建表语句 |

## 本地铁律

1. 只读：这里没有写入、建表、修改数据的接口。（产品决定）
2. 请求带 `source_id` 时，先由 `../datasource/access.py` 的 `resolve_source` 确认数据源属于当前工作空间并且已启用。只提供库名或连接引用、不提供 `source_id` 的请求会被拒绝。（取数的授权边界，规约 S03）

## 当前的行为

这一节描述代码目前怎么做，不是产品层面的约束。扩展功能时可以调整；调整之后更新这一节和对应的设计规约。

- 接口都在数据源之下，地址里必须带 `source_id`。
- 按错误类型返回状态码：参数或表名有问题返回 400 `BAD_REQUEST`，数据源不存在返回 404 `SOURCE_NOT_FOUND`，数据源已停用返回 403 `SOURCE_DISABLED`，表在数据源里找不到返回 404 `NOT_FOUND`。判断「找不到」时只捕获专门的 `TableNotFoundError`；它的父类还会把服务端的缺陷一起当成「找不到」。
- 地址里的库名和表名由路由层先 URL 解码再交给业务层，因为文件源的库名可能是中文的文件名。

## 改哪里，验证哪里

- `tests/unit/channel/test_databases_layer.py`、`test_databases_schema_snapshot.py`、`test_databases_search_params.py`：接口和参数处理。
- `tests/unit_tests/dataagent/test_sqlite_bound_business_dao.py`、`test_unified_business_access.py`：读取业务库的实现。

## 文档同步

目前没有专门描述库表浏览的规约。接口有变化时在 `docs/specs/S_03` 里补充；提交方式见 `docs/AGENTS.md`。
