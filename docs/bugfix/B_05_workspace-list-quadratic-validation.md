# 空间列表逐空间重复解析导致库表列表缓慢

## 元信息

| 项 | 值 |
|---|---|
| 日期 | 2026-12-20 |
| 严重程度 | 中：空间列表接口从约 0.5s 降到约 20ms，消除随空间数平方增长的解析开销 |
| 范围 | `dataswarm/knowledge/engine/workspace/service.py`、`dataswarm/knowledge/engine/datasource/store.py` |
| 测试基线 | 工作空间上下文、隔离、列表和元库测试 47 项通过 |
| 关联 spec | [S_08](../specs/S_08_workspace-and-multi-source.md) |

## 现象

本机登记约 50 个工作空间时，打开业务页面/获取库表前需要多次请求 `GET /api/dataagent/workspaces`，每次约 0.49～0.81s；实际数据库/表接口仅约 25～45ms。`list_workspaces()` 的直接调用同样约 0.5s。

## 根因

`list_workspaces()` 需要为每个工作空间返回数据源摘要，逐个调用 `_registered_sources_for_workspace(workspace_id)` → `store.list_sources(workspace_id)` → `_resolve_db_ref` → `metadata_db_ref` → `resolve` → `_workspace_records()` → `_validate_unique_metadata`。每一次内层 `resolve` 又校验全部工作空间的元库引用唯一性，并对每个 SQLite 元库路径做 `Path.resolve()`。50 个空间产生约 51 次全量解析、2550 次路径规范化（cProfile 中 `_validate_unique_metadata`/`normalize_db_ref` 约占 0.42s）。同时 `_registered_sources()` 的全量业务源汇总也有同样路径。

## 决策

- 保留元库唯一性校验与每次请求重新读取登记表的语义，不删除隔离校验、不加进程级永久缓存。
- 在 `datasource/store.py` 增加 `list_sources_for_meta(meta_ref, workspace_id=None)`，直接使用调用方已持有的 `metadata_db_ref` 读取登记表；`list_sources(workspace_id)` 保持原语义并委托给它。
- `workspace/service.py` 的 `list_workspaces()`、`update_workspace()` 和 `_registered_sources()` 复用一次 `workspace_context` 解析得到的 `metadata_db_ref`，不再按 `workspace_id` 进入第二次全量解析与校验。
- 增加回归测试验证多空间列表只调用一次 `_workspace_records()` 且不经过按空间的 `list_sources` 解析；同步 S_08 与模块 AGENTS。

## 拒绝的方案

- 删除元库唯一性校验：会破坏工作空间隔离边界。
- 进程级永久缓存工作空间列表：其他进程或请求的改名/换绑无法及时生效，违反 S_08 的读取语义。
- 只优化 `normalize_db_ref` 路径缓存：仍会执行 N² 次解析，治标不治本。
- 在前端去掉源摘要字段：左下角空间切换器和数据资产页数据源下拉框依赖该摘要，会丢失功能。

## 验证

- 修改前 `list_workspaces()` 约 490～810ms；修改后稳定约 17～20ms（50 个空间，冷启动首次约 400ms 为路径/连接缓存填充）。
- 重启后接口 `GET /api/dataagent/workspaces` 约 19～22ms；`/databases` 约 30ms、`/tables` 约 24ms。
- 工作空间上下文、隔离、列表、元库相关 47 项测试通过；新增 `list_sources_for_meta` 与单次解析回归测试。

## 已知遗留

- 插件后端打开页面、宿主与 iframe 启动时仍会各自请求 `/api/dataagent/workspaces`；接口本身提速后剩余重复调用可在后续收敛。
- 后台 `jobs.tick()` 仍按空间调用 `set_current()` 逐个 `resolve`，本轮未改。
