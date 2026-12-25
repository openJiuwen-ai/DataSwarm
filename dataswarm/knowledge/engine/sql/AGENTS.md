# SQL 查询接口（dataswarm/knowledge/engine/sql/）

对外提供两个接口：执行一条只读查询，以及在执行之前预检一条 SQL。这个目录本身很薄，查询业务库的工作交给 `../datasource/access.py`。规约见 `docs/specs/S_03`（取数执行与只读安全）。

## 模块构成

| 文件 | 职责 |
|---|---|
| 接口 | HTTP 路由在 `../../service/v1/domains/data_sources.py`：`POST /v1/workspaces/{workspace_id}/data-sources/{source_id}/sql:execute`（查询）和 `.../sql:preview`（预检），以及查元数据库的 `POST /v1/workspaces/{workspace_id}/metadata-sql:execute`、`metadata-sql:preview`。没有 GET 接口 |
| `service.py` | `run_sql`（只读查询）和 `explain_sql`（预检）的实现 |

## 调用链

```
POST /v1/workspaces/{workspace_id}/data-sources/{source_id}/sql:execute
  → service.run_sql
      → 查业务库：datasource.access.read（需要 source_id）
      → 查元数据库：db_connector.query（当前工作空间自己的元数据库）

POST /v1/workspaces/{workspace_id}/data-sources/{source_id}/sql:preview
  → service.explain_sql
      → 业务库：datasource.access.read（operation 为 preflight）
      → 元数据库：db_connector.dry_run

POST /v1/workspaces/{workspace_id}/metadata-sql:execute|preview
  → service.run_sql / explain_sql（role 为 metadata，查当前工作空间自己的元数据库）
```

## 本地铁律

1. 产品对用户的数据库只读：这里只提供查询和预检，不提供建表、改表、写入数据。（产品决定；守护测试 `tests/unit_tests/knowledge_engine/test_guard_removed.py` 检查）
2. 查询业务库必须带 `source_id`，由 `../datasource/access.py` 确认数据源属于当前工作空间。（取数的授权边界，规约 S03）

## 当前的行为

这一节描述代码目前怎么做，不是产品层面的约束。扩展功能时可以调整；调整之后更新这一节和对应的设计规约。

- 请求里的 `role` 为 `metadata` 时，查询的是当前工作空间的元数据库，不是业务库。
- `service` 查询出错时返回 `ok: false` 和错误信息，不抛出异常；`/v1` 接口层把它翻译成错误 envelope（通常是 422 `QUERY_FAILED`，连不上数据源为 503 `SOURCE_UNAVAILABLE`，元数据库不可用为 503 `METADATA_UNAVAILABLE`）。例外是分析任务的额度拒绝（`SQLAdmissionError`），它原样抛出，交给分析流程处理。

## 改哪里，验证哪里

- `tests/unit_tests/knowledge_engine/v1/test_edke_v1_data_sources.py`、`tests/unit/channel/test_sql_layer.py`、`test_sql_envelope.py`：接口、返回结构和出错时的返回。
- `tests/unit_tests/knowledge_engine/test_guard_removed.py`：确认这里只有 `run_sql` 和 `explain_sql`，没有写数据的接口。

## 文档同步

改接口或返回结构时，同步修订 `docs/specs/S_03`；提交方式见 `docs/AGENTS.md`。
