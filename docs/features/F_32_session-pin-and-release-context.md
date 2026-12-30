# 会话固定与请求上下文：Session 绑定 API 与 release pin 框架（G5 第一批）

## 元信息

| 项 | 值 |
|---|---|
| 日期 | 2026-12-25 |
| 范围 | `dataswarm/knowledge/engine/sessions/`（新增）、`dataswarm/knowledge/service/v1/pins.py`（新增）、`service/v1/domains/sessions.py`（新增）、`service/v1/{router,request,errors,openapi,registry}.py`、`deploy/schema/ddl/dw_product_sessions.ddl.*`（新增）、`docs/specs/S_17`、`docs/specs/S_19`（新增）、契约产物重导出、测试 |
| 测试基线 | `pytest tests/unit_tests/knowledge_engine/v1` 603 项通过（新增 14 项）；`tests/unit_tests/knowledge_engine` 785 项通过；ruff/mypy 新增代码零告警 |
| Refs | 设计 `docs/企业版v2/OntoNexus/02-EDKE接口与执行上下文.md` §3、`07-验收Pipeline与决策记录.md` G5；spec [S19](../specs/S_19_session-pin-and-request-context.md) |

## 背景

G5（请求上下文与安全）要求每个知识消费请求显式传 `release_id` 并核验与 Session 的持久绑定。用户确认两条范围决策：① 个人版没有 Release 不影响 agent 使用，只影响知识引擎使用（不自动发布、会话可不带 Release 创建）；② G5 一步到位覆盖全部接口与调用方。本特性是 G5 的第一批交付：先立「会话绑定」与「框架层统一 pin 校验」两块地基——没有它们，后续把 40+ 个消费接口逐个改传 `release_id` 时每个接口都要自己写一遍校验，且口径必然漂移。

## 决策

1. **会话可以不带 Release 创建（未绑定态）。** 设计原文「创建 Session 时必须显式指定 Release」按用户决策放宽为「可选」：未绑定会话满足纯对话场景；知识消费请求命中未绑定会话回新码 `SESSION_RELEASE_UNBOUND`（409），错误信息指引绑定或新建会话。这保持了「没有 Release 不影响 agent 使用」。
2. **一次性补绑而不是禁止补绑。** 未绑定 open 会话允许在创建请求带 `release_id` 时完成唯一一次绑定（`UPDATE ... WHERE release_id IS NULL AND status='open'` 的条件写保证并发下也只有一次）。已绑定后补绑通道即关闭（改绑是 `RELEASE_BINDING_MISMATCH`）。比起「必须新开会话」，个人用户先对话后发布的自然节奏不必丢会话；比起随意改绑，版本固定语义不受损。
3. **pin 校验放在框架层（`pins.py`），不放在各域处理函数。** 位置在请求体校验之后、幂等之前：`release_id` 可能在 query 或 body，必须等两处都校验完才能取；放在幂等之前则失败请求不占用幂等记录的重放语义（失败仍会按不可重试 ApiError 记录，语义不变）。通过后写 `request.release_id`，处理函数只读——上下文经显式参数传递，不引入进程级可变状态（设计 05 §3）。
4. **`release="required"` 是接口声明的一部分。** 与 capability/scope 同级登记；登记值只允许空串或 `"required"`；契约测试强制该类接口必须在 query 或 body 声明 `release_id` 参数，OpenAPI 导出 `x-release` 扩展并自动带上 `RELEASE_NOT_FOUND`/`RELEASE_INVALID` 两个错误码。
5. **新码 `RELEASE_REQUIRED`（400）留给「参数声明允许缺省但请求没带」的兜底。** 各消费接口应把 `release_id` 声明为必填（缺失走 422 的 `missing`）；`RELEASE_REQUIRED` 防御的是声明为可选或路径参数形态的漏网，两者都锁定「不静默回退 active」。
6. **会话能力独立成对：`session:read` / `session:manage`。** 创建/关闭是宿主侧动作；企业消费主体不需要 manage。

## 拒绝的方案

- **创建会话必须带 Release、无 Release 一律拒绝。** 与用户决策①直接冲突，且个人版首次使用（尚未发布）会被卡死在对话入口。
- **允许会话改绑（每次请求对版本）。** 违反设计「同一 Session 不可改绑」：中途换版本会让一轮对话从两个语义背景取材料。
- **pin 校验写进每个域的处理函数。** 40+ 接口各写一遍，顺序和错误码必然漂移；框架层一处实现 + 契约测试锁定声明完整性。
- **用内存态记录会话（像宿主分析会话的 `_SESSIONS`）。** 产品会话的绑定是必须跨进程重启存活的权威状态（迟到请求要能命中墓碑），必须落元库。
- **`session_id` 放请求头。** 设计要求 Session 与 Workspace/Release 一样是显式请求上下文字段；头字段不进 OpenAPI 的参数声明，契约测试锁不住。

## 验证

- `pytest tests/unit_tests/knowledge_engine/v1/test_edke_v1_sessions.py -q`：14 项通过——未绑定创建；固定创建；同绑定幂等（200+同 created_at）；改绑 409；一次性补绑及补绑后关闭通道；关闭幂等墓碑（重开 409、GET 见 closed_at）；未知/失效 Release 拒绝；SESSION_NOT_FOUND；能力 403；框架层：缺 `release_id` 400 `RELEASE_REQUIRED`、未知 404、失效 409、通过后 `request.release_id` 填充、未绑定/不一致/已关闭/不存在会话的四种拒绝且处理函数零执行；契约：`release="required"` 的接口必须声明 `release_id`。
- `pytest tests/unit_tests/knowledge_engine/v1 -q`：603 项通过（契约产物重导出后 `--check` 一致）。
- `pytest tests/unit_tests/knowledge_engine -q`：785 项通过。
- ruff / mypy：新增模块零告警。

## 已知遗留（G5 后续批次）

1. **尚无业务接口声明 `release="required"`。** 框架已就绪但没有消费接口接入——下一批把 semantic/metrics/glossary/knowledge 的消费读接口逐域声明并切读 Release 内容；在此之前 G5 阶段门不能算通过。
2. **分析链未接入。** analysis-sessions（宿主）与 analyses 的 pin 传播（创建分析实例时从会话拷贝、worker/恢复继承）属下一批。
3. **调用方未迁移。** engineApi/dwcli/技能/AnalysisClient 传 `release_id`、个人版建会话时解析 active 指针，随消费接口切换一起做。
4. **dw_product_sessions 无过期清理。** open 会话长期保留是当前语义（产品会话由上游管理生命周期）；若需要 idle 回收属运维策略，另行决策。
