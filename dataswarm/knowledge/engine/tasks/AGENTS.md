# 通用异步任务与制品（dataswarm/knowledge/engine/tasks/）

Release 导入/导出等持久化异步任务的状态机、租约/fencing、上传目标、导出制品与对象回收。契约见 [S18](../../../../docs/specs/S_18_ontology-release-model.md) 与设计《02-EDKE接口与执行上下文》§6、《04-存储与异步任务》§2；接口在 `../../service/v1/domains/tasks.py`。

## 模块构成

| 文件 | 职责 |
|---|---|
| `store.py` | `dw_async_tasks`/`dw_artifacts` DAO：任务插入/状态迁移、事务内原子认领（SQLite `BEGIN IMMEDIATE` / MySQL `FOR UPDATE SKIP LOCKED`）、带 owner+fencing 条件的终态写回、制品过期与引用查询 |
| `service.py` | 导入任务创建与短期上传目标（token 只存摘要）、上传 staging、finalize 校验转 queued、导出任务、Artifact 元数据/短期下载凭证、过期与孤儿对象回收 |
| `worker.py` | 认领并执行导入/导出：导入复用 `release.service.import_release` 并同事务写 Task succeeded；导出生成 ZIP 制品并同事务登记 Artifact；失败落脱敏 error |

## 状态机与铁律

- 导入：`awaiting_upload → queued → running → succeeded | failed | expired`；导出从 `queued` 开始。失败/过期任务是终态，不能复活，修正后新建任务；首版无取消接口。
- 上传目标凭证只绑定 Task 且短期有效，不是 EDKE 授权；上传/导出/制品读取仍按 capability 拒绝。
- 终态写回必须带 `lease_owner + fencing_generation` 条件；旧 worker 更新 0 行即放弃结果，不得覆盖新副本。
- 导入成功时 Release 行与 Task succeeded 同一元数据库事务；对象先写、事务失败留下的对象按内容寻址可复用，由孤儿清理延迟回收。
- Artifact 默认 24 小时过期；下载凭证短期签名，响应/日志不暴露对象 key、路径或存储凭据。
- 共享对象清理必须跨全部工作空间元库核对引用；任一元库不可读即保留对象（fail-closed）。

## 当前的行为

- `engine/jobs.py` 逐工作空间驱动 `worker.tick` 与 `expire_artifacts`，并按 600 秒节流执行共享对象孤儿清理（默认 24h 宽限）。
- 个人版上传走 `/v1/tasks/{task_id}:upload`（`application/zip` 二进制，副作用接口要求 `Idempotency-Key`，幂等摘要按字节 sha256+长度归一）；企业预签名上传目标与下载代理随企业传输适配接入。
- 导出 ZIP 由 `release/archive.py` 生成/校验（`manifest.json` + `content.json`）。

## 改哪里，验证哪里

| 改动 | 主要验证位置 |
|---|---|
| 任务状态机、上传/finalize、导出制品、过期与清理 | `tests/unit_tests/knowledge_engine/v1/test_release_import_export_tasks.py` |
| 租约/fencing 与后台循环 | 同上 fencing 用例、`tests/unit_tests/orchestration/test_jobs.py` |
| `/v1` tasks/artifacts 接口 | `tests/unit_tests/knowledge_engine/v1/test_edke_v1_contract.py`、`test_edke_v1_capabilities.py` |

改 DDL 后运行 `python scripts/dw-ops/sync_schema.py`；改接口登记后重导出 S_17 契约。
