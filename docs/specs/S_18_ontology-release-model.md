# 语义 Release 模型（Ontology Release）

## 元信息

| 项 | 值 |
|---|---|
| 类型 | spec |
| 关联模块 | `dataswarm/knowledge/engine/release/`、`dataswarm/knowledge/service/v1/domains/releases.py`、`deploy/schema/ddl/dw_workspace_releases.ddl.*`、`deploy/schema/ddl/dw_workspace_release_bindings.ddl.*`、`deploy/schema/ddl/dw_workspace_release_binding_refs.ddl.*`、`deploy/schema/ddl/dw_workspace_release_binding_jobs.ddl.*`、`deploy/schema/ddl/dw_workspace_release_state.ddl.*` |
| 最近一次修订日期 | 2026-12-30 |
| 关联 feature | [F_31](../features/F_31_ontology-release-model.md)、[F_38](../features/F_38_physical-source-compatibility-and-release-invalidation.md)、[F_39](../features/F_39_storage-adapters-and-release-scoped-vectors.md)、[F_40](../features/F_40_release-scoped-graph-and-vector-isolation.md)、[F_41](../features/F_41_release-import-export-async-tasks.md)、[F_42](../features/F_42_release-page-and-version-graph.md)、[F_43](../features/F_43_manual-release-activation-and-task-release-tag.md)、[F_44](../features/F_44_clear-active-and-unbound-live-consumption.md)、[F_45](../features/F_45_release-semantic-protocol-and-workspace-binding.md) |

## 范围 / 边界

本规约管 Release 的内容模型、发布/导入事务、digest 幂等、active 指针和本地绑定状态，以及 `/v1` 上 Working Copy 与 Release 接口的业务契约（路由框架本身见 S17）。

本规约不管：消费读路径如何固定 Release（Session pin 与 `release_id` 传参见 S19）；物理源对账何时生成事件；任务调度运维面与企业传输/对象存储后端部署（导入/导出任务模型见 F_41；凭据与对象存储端口/本地适配见 F_37/F_39）。

## 先看流程（白话）

Release 是独立于 Workspace 的不可变语义制品。Working Copy 继续承载当前 Workspace 的编辑态语义；Publish 生成 canonical semantic content，并按内容摘要得到稳定 `release_id`。目标 Workspace 通过 Binding 解析同名物理环境；Import 只安装内容并尝试绑定，不移动 active。active 指针表示用户选择，Binding 状态单独表示是否可消费。

## 内容模型

内容文档使用 `format_version=2` / `dataswarm.semantic-release.v2`，顶层对象为 `terms`、`entities`、`relations`、`joins`、`metrics`、`knowledge`、`views` 和 `physical_contract`。只收当前正式语义资产，不收 Workspace、连接地址、物理 ID、Snapshot、generation、凭据、原始知识文档或 Verified SQL。

- 逻辑 digest = SHA-256(canonical semantic content)，`release_id = rel_<digest>`；同一内容跨 Workspace 使用同一 Release ID。
- 业务语义 ID 在 Release 内部保留；表/列 ID、Join ID、association ID 和图投影 ID 不作为包内权威身份。
- 物理引用统一为 `source/database/table/column/logical_type`，由 `physical_contract` 汇总，Binding 只读取该契约。
- ZIP 固定为 `manifest.json` + `content.json`，公开导入只接受当前内容协议；manifest 仅含 `package_kind`、`format_version`、`content_digest`、`release_id`。安装时间、操作者与物理解析结果不参与内容摘要。资产引用必须被 `physical_contract` 覆盖，不能通过删空契约绕过绑定。

## 不变量

1. **Release 不可变。** 内容对象和 digest 创建后不修改；物理变化不修改 Release。
2. **Release 身份跨 Workspace 稳定。** 同一 canonical 内容必得同一 `release_id`；Workspace 只保存安装记录。
3. **安装与 Binding 分离。** 合法内容即使无法绑定也保留安装记录；Binding 只有 `ready|unbound`。
4. **Binding fail-closed。** 缺少同名数据源、Snapshot、表列或类型不兼容时为 `unbound`，不回退 Working Copy。
5. **active 只表示选择。** active 可以指向 `unbound` Release；不自动清空、不自动回退、不自动迁移 Session。
6. **激活只接受 ready。** `unbound` Release 可以查看、导出和重新绑定，但不能激活或消费。
7. **物理变化只影响 Binding。** 数据源删除/改址、确认的引用表列删除或不兼容类型变化使命中的 Binding 为 `unbound`；新增字段、无关变化、兼容类型变化和暂时不可达不直接置为 unbound。
8. **物理变化发现受限。** 复用现有采集和 ChangeEvent；周期性对账保持默认关闭，不承诺感知未经采集确认的外部 DDL。
9. **消费读先校验 Binding。** Release 语义固定，当前 Snapshot、画像、维值和业务数据按目标 Workspace 实时读取；不允许跨 Release 或 Working Copy 回退。
10. **Session 只固定 Release。** 不保存 binding/snapshot generation；Binding 恢复后已有 Session 自动恢复。

## 接口契约

| 接口 | 语义 |
|---|---|
| `GET /v1/workspaces/{workspace_id}/working-copy` | 正式分节计数、最后修改时间和当前选择 |
| `GET /v1/workspaces/{workspace_id}/releases` | 安装列表，支持按绑定状态过滤后分页 |
| `GET /v1/workspaces/{workspace_id}/releases/{release_id}`、`GET …/validation` | 详情和绑定校验摘要 |
| `POST /v1/workspaces/{workspace_id}/working-copy:validate` | 只做 v2 语义协议校验，不连接业务数据库 |
| `POST /v1/workspaces/{workspace_id}/releases:publish` | 语义转换 → 内容对象 → 安装 → Bind；ready 才激活 |
| `POST /v1/workspaces/{workspace_id}/releases:import` | 任务化导入 v2 包；合法但无法绑定时 task succeeded + unbound；不激活 |
| `POST /v1/workspaces/{workspace_id}/releases/{release_id}:export` | 异步导出，支持 unbound，不写入本地环境信息 |
| `POST /v1/workspaces/{workspace_id}/releases/active:clear` | 删除选择指针；严格实例拒绝 |
| `POST /v1/workspaces/{workspace_id}/releases/{release_id}:bind` | 同步重算当前 Workspace Binding |
| `POST /v1/workspaces/{workspace_id}/releases/{release_id}:activate` | 只激活 ready Binding |
| `GET /v1/workspaces/{workspace_id}/releases/{release_id}/graph` | 业务语义读 Release，物理底座读当前 Snapshot；Neo4j Release 拓展暂不实现 |

安装与初次绑定在同一元库事务内；导入还要在同一事务内按租约 owner 和 fencing_generation 提交任务成功。重复安装复用原 Binding，不自动恢复。对象先写；清理前跨空间检查安装和任务引用。导入导出任务、上传凭证、下载和过期见 F_41。

公开消费错误使用 `RELEASE_BINDING_UNAVAILABLE`，不再使用 `RELEASE_INVALID`。

## 数据结构 / 状态机

- `dw_workspace_releases`：Workspace 安装记录，主键 `(workspace_id, release_id)`。
- `dw_workspace_release_bindings`：Binding 状态、reason 和检查时间，主键 `(workspace_id, release_id)`。
- `dw_workspace_release_binding_refs`：逻辑 physical_contract 与本地解析结果的索引。
- `dw_workspace_release_binding_jobs`：Binding 更新失败的持久化重试任务。
- `dw_workspace_release_state`：Workspace active 指针；指针只表示选择，不表示 Binding ready。

状态机：`（合法包）→ 安装记录 + unbound/ready`；`unbound → ready` 只能通过显式 Bind；`ready → unbound` 只能由确认的物理变化或 Bind 结果触发。

## 历史修订说明

本规约已在 2026-12-30 切换为 Release v2；本节后不再重复维护旧 v1 行快照模型。
