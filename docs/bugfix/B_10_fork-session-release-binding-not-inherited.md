# fork 出的任务不继承来源任务固定的语义版本

## 元信息

| 项 | 值 |
|---|---|
| 日期 | 2026-12-28 |
| 严重程度 | 中（fork 出的任务与来源任务语义背景不一致；用户实测发现） |
| 范围 | `dataswarm/knowledge/client/{analysis_rail.py,analysis_client.py}`（begin 传入 `forked_from`）、`dataswarm/knowledge/service/analysis_session.py`（绑定取值） |
| 测试基线 | `uv run pytest tests/unit_tests/dataagent/test_analysis_fork_binding.py -q`（9 项：继承绑定/失效回退/未绑定回退/无来源/未知来源/绑定不可改 + rail 传参/无来源不传/空值过滤）；回归 `test_analysis_session_process.py`、`test_analysis_worker_extension.py`、`test_analysis_runtime_extension.py`、`test_edke_v1_sessions.py` |
| 关联 spec | [S_19](../specs/S_19_session-pin-and-request-context.md)（分析链 pin 传播段已修订）；关联 [F_43](../features/F_43_manual-release-activation-and-task-release-tag.md)（任务界面的版本文字使不一致可见） |

## 现象

用户 fork 当前任务后，新任务标题栏显示的语义版本与来源任务不一致：新任务按 fork 时刻工作空间的生效版本（active 指针）重新取值，而不是沿用来源任务固定的版本。当两个版本内容不同时，fork 出的对话与被复制的历史使用不同的语义背景。

## 根因

版本绑定在任务第一轮对话开始时由引擎建立（`analysis_session._ensure_product_session`），取值规则只有一条「当时的工作空间 active」。fork 是基座行为（`session_provisioner.prepare_session_fork`），它复制会话元数据时写入了 `forked_from`（来源会话编号）与 `workspace_id`，但引擎不引用基座代码、读不到宿主的会话元数据——`forked_from` 从没有任何通道到达引擎。于是 fork 出的新任务走普通路径：第一轮对话时按当时的 active 绑定。

## 决策

- **`forked_from` 随 `begin` 传入引擎**：rail 在 begin 时读会话元数据，把 `forked_from` 作为 begin 的请求字段传给引擎——与 `workspace_id` 同一条「客户端读可信元数据、经内部 HTTP 传引擎」的通道；空值不发送（客户端构造请求体时过滤）。
- **绑定取值规则改为「来源绑定（可消费时）> active」**：来源任务有绑定且该 Release 未失效时继承（fork 复制的历史就是那个版本的语义背景）；无来源、来源未绑定、来源绑定的版本已失效、或来源会话不在本工作空间时，按当时的 active 绑定（原规则）。S19 不变量不变：绑定一旦建立仍不可改，换版本仍须新开任务。
- **标题栏显示对 fork 任务回退到来源绑定**（用户实测的第二个现象：fork 后新任务标题栏不显示版本）。绑定建立发生在新任务第一轮对话开始时，而标题栏在 fork 完成打开页面时就渲染——此刻引擎里还没有新任务的产品会话。标签查询遇「任务不存在」时，若会话元数据带 `forked_from`，改查来源任务的绑定并显示：来源绑定正是新任务届时将继承的值（同一规则在引擎侧），显示与实际绑定一致；来源未绑定时显示「未绑定版本」（新任务的当下真实状态）；来源也没有绑定行时不显示。

> **2026-12-29 修订（[F_44](../features/F_44_clear-active-and-unbound-live-consumption.md)）**：上面「来源未绑定按 active 绑定」一条不再成立。F_44 之后未绑定是终态（实时语义），未绑定任务可以长期存在，工作空间的生效版本也可以清空后再设；fork 复制的历史是实时语义下产生的，再按 active 绑定会让新任务与来源的语义背景不一致，标题栏显示的也是另一个值。现规则：fork 原样接管来源的绑定，**包括「未绑定」**；只有无来源、来源没有产品会话、或来源固定的版本已失效时才按 active。标题栏在来源未绑定时的文字由「未绑定版本」改为「实时语义」。

> **2026-12-29 追补（通道缺陷）**：上面的通道在真实链路上曾不成立。`begin` 路由的请求体声明只接受 `analysis_id`（`additional=False`），rail 带上的 `forked_from` 在请求体校验就被拒（`422 VALIDATION_FAILED`，`body.forked_from: unknown_field`），fork 任务的第一轮对话无法开始。当时没有测出来，是因为 rail 的用例用假客户端、引擎的用例直接调 `handle`，没有一条穿过路由。已把 `forked_from` 声明进 `begin` 的请求体（`_BEGIN_BODY`），并在 `test_analysis_release_pin.py` 增加穿过真实路由的回归用例。跨进程通道的改动要有一条穿过路由的测试。

## 拒绝的方案

- **引擎直接读宿主会话元数据（import 基座的 `get_session_metadata`）**。引擎与基座不共享代码（`test_guard_layout.py` 守护进程边界）；`workspace_id` 早已按「插件读元数据、经 HTTP 传引擎」的模式实现，`forked_from` 沿用同一模式即可。
- **fork 时在宿主侧直接创建产品会话绑定**。绑定时机的设计语义是任务第一轮对话开始时（turn.start → begin）；fork 复制完成时对话尚未开始，且产品没有挂在基座 fork 流程上的事件。
- **继承已失效的绑定（把 invalid 版本固定给新任务）**。绑定状态机会拒绝新任务固定失效版本，begin 将失败并破坏整轮对话；失效时回退 active 是可消费的最近语义。

## 验证

- 单测 9 项全过（见测试基线）；回归含 begin 的进程级验证、插件装配与会话域。
- 运行实例重启后由用户在浏览器里 fork 一个已绑定版本的任务核对标题栏版本。

## 已知遗留

- 链式 fork（fork 的 fork）只继承一层：中间任务未发过消息时，最终任务查不到链头的绑定，按 active 绑定与显示。按需再扩展递归解析。
- 显示的是查询时刻的来源绑定；若来源绑定的版本在显示之后、新任务第一轮之前失效，显示值与届时实际绑定（回退 active）会有一次性的偏差，任务切走再回来即恢复一致。