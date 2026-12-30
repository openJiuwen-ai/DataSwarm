# 产品会话绑定（dataswarm/knowledge/engine/sessions/）

`session_id → workspace_id + release_id` 的持久固定。契约与状态机见
[specs/S_19](../../../../docs/specs/S_19_session-pin-and-request-context.md)；本页只写导航与注意事项。

## 模块构成

| 文件 | 职责 |
|---|---|
| `store.py` | dw_product_sessions 台账 DAO：条件写（补绑 `WHERE release_id IS NULL AND status='open'`、关闭 `WHERE status='open'`）保证并发下的一次性与幂等 |
| `service.py` | `bind_session`（创建/一次性补绑/冲突判定）、`verify_pin`（消费请求核验）、`close_session`；类型化异常由 `service/v1` 侧翻译成稳定错误码 |

## 铁律

1. 绑定不可改：`bind_session` 对已绑定会话只允许幂等返回，换绑定抛 `BindingMismatchError`。
2. 墓碑是终态：closed 行不删除；closed 会话上的任何创建/补绑都抛 `SessionClosedError`。
3. `verify_pin` 是消费请求的唯一核验入口（`service/v1/pins.py` 调用）；新增消费路径不要绕过它自己查表。请求不带 `release_id` 的活读路径没有版本可核，不经 `verify_pin`：由 `pins.enter_optional` 按实例开关 `DATASWARM_REQUIRE_RELEASE` 放行或拒绝（F_44）。
4. `client_metadata` 只做展示，任何授权判断不得读取它。

## 验证

`tests/unit_tests/knowledge_engine/v1/test_edke_v1_sessions.py`（14 项）。改 DDL 后跑 `python scripts/dw-ops/sync_schema.py`。
