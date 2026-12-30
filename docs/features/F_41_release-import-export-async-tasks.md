# Release 导入导出异步任务与制品治理（G8）

## 元信息

| 项 | 值 |
|---|---|
| 日期 | 2026-12-26 |
| 范围 | `dataswarm/knowledge/engine/tasks/`（新增）、`release/archive.py`（新增）、`release/service.py`、`engine/jobs.py`、`service/v1/{router.py,openapi.py,errors.py,idempotency.py,registry.py,domains/{releases,tasks}.py}`、双方言 DDL（`dw_async_tasks`、`dw_artifacts` 及索引）、契约产物与测试 |
| 测试基线 | 新增 `test_release_import_export_tasks.py` 9 项通过；v1 全量 + 目录守护 687 项通过（含二进制幂等摘要归一用例）；jobs 4 项、schema 方言 11 项、Release/指标/分析固定版本/存储适配/物理兼容相关既有套件通过；`ruff`/`mypy` 改动文件零新增告警；`sync_schema.py` 与 `edke_contract.py --check` 一致 |
| Refs | 设计 `docs/企业版v2/OntoNexus/02-EDKE接口与执行上下文.md` §2.4/§6/§8、`04-存储与异步任务.md` §2、`01-语义模型与Release.md` §4；spec [S11](../specs/S_11_metadata-and-schema-governance.md)、[S17](../specs/S_17_edke-v1-api.md)、[S18](../specs/S_18_ontology-release-model.md)；前置 [F_31](F_31_ontology-release-model.md)、[F_39](F_39_storage-adapters-and-release-scoped-vectors.md) |

## 背景

G4 的导入是同步 JSON 请求（64 MiB 上限），没有任务状态机、上传目标、租约/fencing 与导出制品。设计 02 §6 要求导入走「创建任务 → 受控上传 ZIP → 显式 finalize → 持久化 worker 原子导入」，导出为异步任务并产出默认 24 小时过期的受控 Artifact；多副本通过共享元数据库租约竞争，失败任务不能复活，对象孤儿延迟回收。

## 决策

1. **持久化任务与制品表（双方言 DDL）。** 新增 `dw_async_tasks`（task_id、workspace、kind、principal、request/idempotency 摘要、状态、lease owner/until、fencing_generation、attempt、输入摘要/大小、上传 token 哈希与失效时间、progress、result_kind/ref、脱敏 error、时间戳）与 `dw_artifacts`（artifact_id、workspace、task、kind、content_type、size、sha256、object_key、status、expires_at、expired_at）。索引按仓库惯例拆成独立 sqlite DDL，MySQL 在建表语句内声明。
2. **导入状态机与受控上传。** `POST /v1/workspaces/{workspace_id}/releases:import` 只创建 `awaiting_upload` 任务并返回绑定 Task 的短期上传目标（随机 token 只存 SHA-256 摘要，30 分钟有效）；调用方用 `POST /v1/tasks/{task_id}:upload?token=...` 上传 `application/zip` 二进制（路由新增 `binary_media_type` 声明，OpenAPI 生成 binary requestBody；上传写 staging 对象和任务行，是副作用接口，同样要求 `Idempotency-Key`——幂等摘要把 bytes 归一成 `{binary_sha256, binary_bytes}`，同字节重放、异字节 409，路由与契约守护测试同步接受二进制请求体声明），再带幂等键调用 `POST /v1/tasks/{task_id}:finalize`。错 token 403、目标过期置任务 `expired`、非待上传状态 409 `TASK_NOT_FINALIZABLE`。
3. **ZIP 包格式与安全边界。** 包固定两个条目：`manifest.json`（format_version/package_kind/content_digest/source_release_id/source_digest/created_at）与 `content.json`（canonical Release 内容）。解包 fail-closed 拒绝空包/非 ZIP、路径穿越、目录/重复/未知/加密条目、条目数与解压体积上限、manifest 格式与 digest 不一致；逻辑 digest 仍由 `content.logical_digest` 计算，压缩方式与 ZIP 时间戳不影响。
4. **finalize 校验后转 queued，worker 原子导入。** finalize 校验上传对象存在、sha256/大小与声明一致、ZIP 结构与内容 digest，失败把任务置 `failed`（422，任务 error 保留脱敏 issues），不能通过重新上传复活；成功转 `queued`。worker 认领后复用既有导入校验/事务：内容对象先写、Release 行与 Task succeeded 在同一元数据库事务提交；来源冲突、物理不兼容、对象存储故障分别落 `RESOURCE_ID_CONFLICT`、`VALIDATION_FAILED`、`OBJECT_STORAGE_UNAVAILABLE` 的脱敏错误摘要。导入仍不切 active。
5. **导出任务与 24h 制品。** `POST /v1/workspaces/{workspace_id}/releases/{release_id}:export` 创建 `queued` 任务（单独能力 `release:export`）；worker 从不可变 Release 内容生成确定性 ZIP，写入对象存储并在同一事务登记 Artifact 与 Task succeeded（`result_kind=artifact`）。`GET /v1/artifacts/{artifact_id}` 返回元数据和短期受控下载凭证（HMAC 签名，默认 5 分钟），不暴露对象 key/地址/凭据；过期读取 410 `ARTIFACT_EXPIRED`，内部 `verify_artifact_download` 校验 token、制品有效期与 sha256 后返回字节（供服务代理下载）。
6. **多副本租约与 fencing。** `claim_next_task` 在事务内认领 queued 或租约过期 running 任务：SQLite `BEGIN IMMEDIATE` 串行，MySQL `SELECT ... FOR UPDATE SKIP LOCKED`；递增 `fencing_generation`/`attempt` 并写 owner/lease_until。终态写回 SQL 带 `status='running' AND lease_owner=? AND fencing_generation=?`，旧 worker 晚到更新 0 行即回滚，不能覆盖新结果或提交 Release。
7. **过期与孤儿回收。** `expire_artifacts` 把到期制品置 expired，并在跨全部工作空间元库确认无 Release/ready Artifact/active Task 引用后删除对象；`cleanup_orphan_objects` 按 mtime 宽限期（默认 24h）扫描对象存储（端口可选 `list_objects`），只删除全局未引用键。任一元库不可读即跳过/保留（fail-closed）。`jobs.py` 后台循环逐工作空间执行任务 worker 与制品过期，并按 600 秒节流做共享对象孤儿清理。
8. **契约与能力。** 新域 `tasks`（4 接口：getTask、uploadTaskPackage、finalizeTask、getArtifact），新能力 `release:export`，新错误码 `TASK_NOT_FOUND`/`ARTIFACT_NOT_FOUND`；`dw_error_classify` 同步分类。导入接口响应 202 `{workspace_id, task, upload}`；上传/终态/过期语义进 OpenAPI 并重导出。

## 拒绝的方案

- **保留同步大 JSON 导入入口。** 设计明确不允许单个大 JSON 请求无边界承载整包；`release/service.import_release` 保留为引擎内部复用点，`/v1` 只暴露任务化导入。
- **引入消息队列/额外 broker。** 首版以共享元数据库租约+fencing 协调，多副本语义足够且不新增部署依赖。
- **失败任务允许重试/断点续传。** 设计要求失败任务不能复活，修正后另建 Task；上传目标过期同样进入终态 `expired`。
- **Artifact 永久 URL 或直接暴露对象存储地址。** 下载能力短期有效且需 `release:export`，响应只含 token/摘要/大小，不含对象 key、路径或存储凭据。
- **到期后立即无条件删对象。** 共享对象存储跨工作空间复用；必须先跨元库核对引用，读不到任一元库时保留对象，交给下一轮清理。
- **通用 Task 取消接口。** 设计首版明确不提供 cancel。

## 验证

- `pytest tests/unit_tests/knowledge_engine/v1/test_release_import_export_tasks.py -q`（9 项）：导入全状态机与上传目标绑定/错 token/媒体类型、上传缺幂等键 400 与同键重放/异包冲突、上传目标过期置 expired、坏包 finalize failed 后不能重传复活、导出制品与短期下载凭证/过期回收、导出能力与 404 稳定码、租约过期重认领与旧 worker fencing、旧导入 worker fence lost 不留 Release、孤儿清理保留 Release 引用对象。
- `pytest tests/unit_tests/knowledge_engine/v1 tests/unit_tests/knowledge_engine/test_guard_layout.py -q`：687 项通过（含二进制幂等摘要归一用例；既有同步导入用例全部迁移到任务流）。
- `pytest tests/unit_tests/orchestration/test_jobs.py tests/unit_tests/web/test_ensure_dialect.py -q`：15 项通过。
- `python scripts/dw-ops/sync_schema.py`：DDL 同步（100 个 ddl 文件）；`python scripts/dataswarm/edke_contract.py --check`：[OK]。
- `ruff check` 改动文件、`mypy --follow-imports=silent` 改动文件：零新增告警。

## 已知遗留

1. **企业上传/下载目标传输**：个人版上传走 `/v1/tasks/{task_id}:upload` 服务代理，制品字节经内部 `verify_artifact_download` 供服务代理读取；企业预签名对象存储 URL/外部下载代理随 G11 企业传输与对象存储适配接入，授权语义不变。
2. **结构扫描等其它通用 Task**：任务框架与 `/v1/tasks` 查询已通用，数据源结构扫描仍走既有语义，未迁移成 Task。
3. **真实 MySQL 多副本集成**：`FOR UPDATE SKIP LOCKED` 与 fencing 已实现并有 SQLite 语义测试，真实 MySQL 双副本集成验证随企业部署阶段。
4. **对象引用计数持久化 manifest**：当前按 DB 引用扫描 + mtime 宽限期回收；企业大规模对象存储的 refcount/manifest 表与生命周期规则随运维批次评估。
