# 会话固定与请求上下文（Session Pin）

## 元信息

| 项 | 值 |
|---|---|
| 类型 | spec |
| 关联模块 | `dataswarm/knowledge/engine/sessions/`、`dataswarm/knowledge/service/v1/pins.py`、`dataswarm/knowledge/service/v1/domains/sessions.py`、`deploy/schema/ddl/dw_product_sessions.ddl.*`、`dataswarm/knowledge/engine/glossary/release_view.py`、`dataswarm/knowledge/engine/metrics/{service.py,store/}`、`dataswarm/knowledge/engine/release/{reader,context}.py`、`dataswarm/knowledge/engine/analysis/` |
| 最近一次修订日期 | 2026-12-30 |
| 关联 feature | [F_32](../features/F_32_session-pin-and-release-context.md)、[F_33](../features/F_33_glossary-consumption-read-release.md)、[F_34](../features/F_34_semantic-metrics-consumption-read-release.md)、[F_35](../features/F_35_analysis-chain-release-pin.md)、[F_44](../features/F_44_clear-active-and-unbound-live-consumption.md) |

## 范围 / 边界

本规约管产品 Session 的固定绑定、请求上下文和 Release Binding 校验。编辑面、物理扫描面和 Agent 编排的其他契约由对应 spec 管理。

## 先看流程

产品 Session 固定的是 `workspace_id + release_id`，不固定 Binding、Snapshot 或物理 generation。创建/补绑时 Release 必须已安装到 Workspace 且 Binding 为 `ready`；未绑定 Session 仍可用于纯对话，但知识消费保持无版本活读规则。Binding 变为 `unbound` 时 Session 不迁移、不回退；重新 Bind 为 `ready` 后原 Session 自动恢复。

## 不变量

1. **绑定不可改。** 同 ID 同 Release 幂等，换 Release 返回 `RELEASE_BINDING_MISMATCH`。
2. **补绑只有一次。** 未绑定 open Session 可一次性补绑；closed Session 是墓碑，不复活。
3. **Release 必须可绑定。** 请求携带 Release 时必须命中 Workspace 安装记录和 `ready` Binding；缺失安装记录返回 `RELEASE_NOT_FOUND`，Binding 不可用返回 `RELEASE_BINDING_UNAVAILABLE`。
4. **无版本活读不回退 active。** optional 消费接口缺少 `release_id` 时按 Working Copy 实时读；企业 `DATASWARM_REQUIRE_RELEASE` 继续拒绝无版本请求。
5. **pin 核验先于数据面。** Release/Session/Binding 校验失败时不触碰数据源、对象存储或业务查询。
6. **Session 不保存物理版本。** `binding_id`、`binding_generation`、`snapshot_id` 不进入 Session 权威状态。

宿主 begin 在首次创建产品会话时才使用 active 指针。fork 原样继承来源会话的固定版本或实时状态；无来源产品会话才按当前选择。已选择或继承的版本无法绑定时拒绝创建，不切换版本。

## 接口契约

| 接口 | 能力 | 语义 |
|---|---|---|
| `POST /v1/workspaces/{workspace_id}/sessions` | `session:manage` | 创建（可带 ready Release）或对未绑定 open Session 一次性补绑 |
| `GET /v1/workspaces/{workspace_id}/sessions/{session_id}` | `session:read` | 返回权威 Session 绑定状态 |
| `POST /v1/workspaces/{workspace_id}/sessions/{session_id}:close` | `session:manage` | 幂等关闭并保留墓碑 |

`release="required"` 接口顺序：取显式 `release_id` → Workspace 安装记录 → Binding ready → Session 存在/open/固定一致。`release="optional"` 接口带版本时走相同校验，缺失时进入活读分支；实例严格模式拒绝无版本。

## 数据结构 / 状态机

- `dw_product_sessions`：`session_id`、`workspace_id`、`release_id`、`status`、关闭时间、展示元数据和审计时间。
- `release_id=NULL` 表示未绑定 Session；`open → closed` 是终态。
- Session 绑定不保存 Binding 和 Snapshot 身份；Binding 由 Workspace Release Binding 表独立维护。

## 与其它 spec 的关系

- S18 定义 Release v2、安装记录和 Binding 状态。
- S17 提供路由、错误信封和幂等框架。
- 消费域按本规约先完成 pin + Binding 校验，再进入统一语义读取层。
