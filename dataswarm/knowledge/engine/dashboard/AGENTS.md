# 看板（dataswarm/knowledge/engine/dashboard/）

BI 看板的后端：维度、看板和看板上的卡片。卡片里保存一条 SQL，渲染时执行这条 SQL 并生成图表配置。指标的定义不在这里，在 `../metrics/`。表结构见 `docs/specs/S_11`（元库与 schema 治理）。

## 模块构成

| 文件 | 职责 |
|---|---|
| 接口 | HTTP 路由在 `../../service/v1/domains/dashboards.py`：维度、看板、卡片、渲染（`dashboards/{dashboard_id}:render`、`.../cards/{card_id}:render`），以及从报告导入看板（`dashboards:import-from-report`） |
| `db.py` | 元数据的读写和卡片的渲染。三张表：`dw_bi_dimensions`、`dw_bi_dashboards`、`dw_bi_dashboard_cards` |
| `bootstrap.py` | 建表的入口，目前没有代码调用它。表由引擎启动时统一创建（见 `../../service/bootstrap.py`） |

## 调用链

```
渲染卡片  POST /v1/workspaces/{workspace_id}/dashboards/{dashboard_id}/cards/{card_id}:render
  → db.render_card
      → 按 source_id 找到当前工作空间里登记的数据源
      → 以只读方式在数据源上执行卡片里的 SQL
      → 生成图表配置，并把结果缓存到卡片上
```

## 本地铁律

卡片里的 SQL 必须带 `source_id`，数据源要是当前工作空间里登记的，执行时以只读方式进行。（产品决定；取数的授权边界，见规约 S03）

## 当前的行为

这一节描述代码目前怎么做，不是产品层面的约束。扩展功能时可以调整；调整之后更新这一节和对应的设计规约。

- 卡片里的 SQL 直接在数据源上执行。渲染结果缓存到卡片上；SQL 里带时间占位符，或者要求强制刷新时，才重新执行。
- 数据源更换过连接地址之后，原来使用它的卡片不能继续渲染，要先编辑卡片。
- 时间范围里的日期格式是 `YYYY-MM-DD`。

## 改哪里，验证哪里

- `tests/unit_tests/knowledge_engine/v1/test_edke_v1_dashboards.py`、`tests/unit/channel/test_dashboard_time_filter.py`、`test_dashboard_import_data_loading.py`：接口、时间范围，从报告导入看板。
- `tests/unit_tests/dataagent/test_dashboard_source_invalidation.py`：数据源失效之后的处理。

## 文档同步

表结构在 `deploy/schema/ddl/` 的建表脚本里。改表结构时，SQLite 和 MySQL 两种方言的脚本都要改（见 `.claude/rules/dw-engineering.md`），并同步修订 `docs/specs/S_11`。提交方式见 `docs/AGENTS.md`。
