# 分析交付结果不再附带报告副本并移除基座遍历预算补丁

## 元信息

| 项 | 值 |
|---|---|
| 日期 | 2026-12-28 |
| 范围 | `dataswarm/knowledge/client/analysis_rail.py`、`dataswarm/patch/dataswarm.patch`、`docs/bugfix/B_07_analysis-reply-visibility.md` |
| 测试基线 | `test_analysis_task_execution.py`、`test_analysis_panel_extension.py`、`test_analysis_rail_tool_guard.py` 共 295 项通过（UTF-8 环境） |
| 前序 | [F_47](F_47_cleanup-base-patch-noise.md) |

## 背景

分析交付结束时，`analysis_rail.py` 原本三次把整份 `state["report"]` 作为 `analysis` 字段附在 `ctx.request_force_finish` 的结果对象上。报告状态本身保存在分析引擎，面板、校验和追踪都从引擎读取；宿主只消费最终回复文本 `output`，仓库内没有读取该结果字段的消费方。

附带的报告记录包含 `evidence` 的证据预览行、列清单、视角覆盖、假设等嵌套结构。基座 `StreamEventRail` 在每轮结束后遍历结果查找权限审批标记，旧预算为 128 个节点；正常分析的两条证据即超过上限，预算耗尽后被保守判定为权限交互，触发 `chat.retract` 并隐藏最终回复。此前通过放宽基座遍历预算到 4096 规避。

## 决策

- 分析交付结束对话时只传递最终回复文本，不再附带整份报告副本；报告状态继续由分析引擎持久化，不受影响。
- 还原基座 `permission_interaction.py` 的遍历预算补丁，由基座快照重新生成 patch；移除仅覆盖该补丁的 `test_reply_permission_projection.py`。
- 在分析交付测试中断言结束结果只包含 `output`。
- 移除非模型输入字段不改变模型请求前缀，对 LLM 前缀缓存无影响。

## 拒绝的方案

- **保留基座遍历预算补丁**：对 DataSwarm 没有权限审批需求，问题来自结果对象携带了宿主不消费的大副本，应消除副本而非扩大通用安全检查预算。
- **删除报告状态中的证据信息**：证据被报告校验、追踪视图和分析面板使用，必须保留。

## 验证

- 相关 `test_analysis_task_execution.py`、`test_analysis_panel_extension.py`、`test_analysis_rail_tool_guard.py` 共 295 项通过。
- `dev_workspace.py status` 干净；patch 回放后与来源基座子树一致。
- 基座 patch 从 48 个文件 / +1422/-142 降至 47 个文件 / +1411/-141（patch 文件 2582 → 2559 行，121,626 → 120,427 bytes）。
