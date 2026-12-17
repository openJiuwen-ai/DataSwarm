# 取数子 Agent 按任务领取模型额度

## 元信息

| 项 | 值 |
|---|---|
| 日期 | 2026-12-17 |
| 范围 | `dataswarm/extension/analysis_worker/`、`dataswarm/extension_runtime.py`、分析会话客户端、知识服务及分析引擎 |
| 测试基线 | 376 个相关用例通过，包含扩展包安装、模型请求、进程协议、原有分析及依赖边界验证 |
| Refs | [F_02](F_02_analysis-session-in-knowledge-service.md)、[S_02](../specs/S_02_analysis-runtime-and-task-orchestration.md)、[S_08](../specs/S_08_workspace-and-multi-source.md)、[S_13](../specs/S_13_model-context-and-prefix-cache.md) |

## 背景

知识服务内的 worker 每次模型请求都在进程内预占和结算。把推理移到原生 SubAgent 后，逐次跨进程记账会给每次推理增加两个服务请求。

## 决策

插件只在主管的 `analysis_task` 事件内接入。服务在派发事务中为每个任务发放一次模型额度。先从全局剩余量中扣除在途额度和现有主管交付预留（4 次调用及 12000 token），再按本批任务、尚在计划中的任务和主管各一份分配，向下取整。任务完成后随结果确认累计用量，未使用的额度回到可分配余额。模型用量缺失时保留估算。

每个原生子 Agent 只暴露 `fetch_action`，通过内部 `worker-step` 复用服务的取数执行和证据验收。插件分别等待每个子任务，先返回已完成的一组。结果确认使用 `worker-results`，主管决定提前交付时用 `worker-closing` 先停止新增探索。业务动作、预算和结果均绑定主管的会话及工作空间。

打包时将 `dataswarm/extension/analysis_worker/` 中的 `manifest.json`、`entry.py`、`batch.py` 放在 ZIP 根目录。`dataswarm-start` 启动服务前，`dataswarm/boot.py` 调用 `dataswarm/extension_runtime.py`， 将内置版本一次性部署到基座扩展目录，尊重已有版本、显式关闭的子任务运行时和之后的卸载。AgentServer 通过 V2 发现并激活，后续可在系统插件管理中升级。插件停用时沿用原服务执行路径。

## 拒绝的方案

- 让模型调用预算工具会增加推理轮次。插件 Rail 可以直接读取本地计数。
- 对一组 ID 只调用一次 `subagent_wait` 会延迟较快任务的结果，影响依赖补位。

## 验证

`test_analysis_worker_extension.py` 使用真实扩展加载器和模拟模型验证 ZIP 加载、两个连续请求的前缀与工具、取数动作及预算回收。该链路只经过一次派发、两次业务动作和一次结果确认。另测并发收取、取消和未知用量。`test_analysis_session_process.py` 使用独立 HTTP 进程验证会话归属和重复结算。Windows 测试进程使用 `JIUWENSWARM_DATA_LAYOUT=legacy` 和 `PYTHONUTF8=1`。

## 已知遗留

插件批次句柄保存在当前会话，暂不支持进程中断后的恢复。首期不自动追加额度，复杂任务可能提前停止。真实模型已通过 WebSocket 完成按州查询、生成报告与文件发送。按全部支付记录复算与报告一致，采用五种有效订单状态的参考口径会得到不同合计。另用脚本模型验证三任务依赖补位。
