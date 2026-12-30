# 多工作空间形态下 scope=none 任务/制品接口读不到任务行

## 元信息

| 项 | 值 |
|---|---|
| 日期 | 2026-12-26 |
| 严重程度 | 中——个人版多空间形态下导入/导出任务接口全量不可用（G8 交付面） |
| 范围 | `dataswarm/knowledge/engine/tasks/service.py`；测试 `tests/unit_tests/knowledge_engine/v1/test_release_import_export_tasks.py` |
| 测试基线 | 新增多空间回归 1 项；任务套件 10 项、v1+目录守护全量通过 |
| 关联 spec | [S_18](../specs/S_18_ontology-release-model.md)（任务状态机与接口） |

## 现象

G10 个人版冒烟（独立引擎进程 + 真实多工作空间配置）中，导出任务创建成功后
`GET /v1/tasks/{task_id}` 返回 `WORKSPACE_CONTEXT_REQUIRED`（"workspace_id is
required when multiple workspaces are configured"），上传/finalize/制品读取同路径
全部失败；单工作空间环境下不出现。

## 根因

任务/制品表按工作空间分元库存放，而 `tasks` 域四个接口是 `scope="none"`
（task_id/artifact_id 全局唯一，地址不带空间）。这些入口的服务层经
`_connect()` 按「当前工作空间」解析元库：单空间时 `current_workspace()`
自动选中该空间，因此 G8 单测全绿；多空间且无上下文时解析直接抛
`WorkspaceContextRequired`——测试盲区恰好叠在真实个人形态上。

## 决策

服务层新增 `_locate_row_workspace`：先按当前上下文查（单空间形态保持原行为），
无上下文或未命中时逐工作空间主键查找（id 全局唯一，逐库 PK 查找代价可控），
定位后进入该空间上下文执行业务与写回；登记表本身不可读时按「未命中」报告
not-found，不把定位失败伪装成空间上下文错误。`get_task`/`upload_package`/
`finalize_task`/`get_artifact`/`verify_artifact_download` 五个入口统一走该作用域。

## 拒绝的方案

- **把任务/制品表搬到顶层统一元库**：租约/fencing 与过期清理都按空间元库事务
  设计，搬库改变 G8 已验证的隔离与事务边界，代价远超修复需要。
- **路由层逐空间重试**：定位职责会散到域处理函数，且 upload/finalize 的写路径
  同样需要正确空间上下文，服务层收口一处更稳。
- **登记表不可读时抛上下文错误**：会把「当前空间查不到 + 无法扫描」误报成
  调用方缺参数，404 语义更贴近事实。

## 验证

- 新增 `test_scope_free_task_routes_locate_workspace_across_registry`：双空间注册、
  无当前上下文时 get/upload/finalize/get_artifact 定位到任务所属空间，未知 id
  仍 404，作用域结束不泄漏上下文。
- G10 冒烟（`g10_personal_smoke.py`，隔离数据目录真实引擎进程）20/20 通过，
  含导出→制品→受控下载→跨空间导入全任务流。

## 已知遗留

- 扫描逐库 PK 查找在空间数量极大时是 O(n) 次连库；个人版空间量级下可接受，
  企业多副本形态如成瓶颈再按 task_id 前缀路由或统一登记。
