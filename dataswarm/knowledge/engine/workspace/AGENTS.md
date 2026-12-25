# 工作空间接口（dataswarm/knowledge/engine/workspace/）

工作空间是数据源、指标、术语和知识的归属单位，每个工作空间有自己的元数据库。这个目录提供工作空间的列表、新建、修改、删除和连通性探测。工作空间的配置解析、上下文切换和登记表在 `../common/`，见 `../common/AGENTS.md`。规约见 `docs/specs/S_08`（工作空间与数据源多源）。

## 模块构成

| 文件 | 职责 |
|---|---|
| 接口 | HTTP 路由在 `../../service/v1/domains/workspaces.py`：`GET/POST /v1/workspaces`、`GET /v1/workspaces:current`、`PATCH/DELETE /v1/workspaces/{workspace_id}`、`GET ...:probe`、`POST ...:select`、`GET ...:context`。页面通过列表拿到可选的工作空间，所以它不要求请求先选定工作空间 |
| `service.py` | 列表、新建、修改、删除、探测的实现 |

## 当前的行为

这一节描述接口目前怎么做，不是产品层面的约束。扩展功能时可以调整；调整之后更新这一节和对应的设计规约。

- 新建工作空间时不接受「默认业务数据源」。数据源登记到某个工作空间之后，就归属这个工作空间。
- 编号 `default` 留给配置文件里声明的旧工作空间，不能占用。配置文件里声明的工作空间是只读的，要修改就改配置文件。
- 全新环境里一个工作空间都没有时，列表接口会自动创建一个默认工作空间，编号是 `default-ws`。
- 删除工作空间是物理删除：先处理它登记的数据源，再删除登记信息，最后删除它的元数据库文件。编号 `default` 的工作空间、配置文件里声明的工作空间、最后一个工作空间不能删除。元数据库文件删除失败时不回滚。
- 工作空间的编号和它使用的连接在新建之后不能修改，只能修改名称和描述。新建时描述最多 500 个字符。
- 空间列表汇总各空间的源摘要时复用同一次空间解析得到的 `metadata_db_ref`，不对每个空间重新解析和校验全部元库引用。

## 改哪里，验证哪里

- `tests/unit_tests/knowledge_engine/v1/test_edke_v1_workspaces.py`、`tests/unit/channel/test_workspace_layer.py`、`tests/unit_tests/dataagent/test_workspace_list_empty.py`：接口和自动创建默认工作空间。
- `tests/unit_tests/orchestration/test_workspace_isolation.py`：多个工作空间之间的数据隔离。

## 文档同步

改接口或删除规则时，同步修订 `docs/specs/S_08`；提交方式见 `docs/AGENTS.md`。
