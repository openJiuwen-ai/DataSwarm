# 基座会话到知识服务的客户端适配

本目录运行在 AgentServer，负责工具/模型回调/消息历史和文件发送的 SDK 适配。
它可以引用基座 SDK 及纯输入 schema；`engine/` 和 `service/` 保持不引用基座。

- 所有分析执行、预算及报告状态修改经 `analysis_client.py` 的内部 HTTP；不可直接 import task_store、budget_service、worker、session_runtime 或服务处理器。
- 不能在客户端创建分析线程池；`asyncio.to_thread` 只用于等待 HTTP。
- 工作空间、强度和 session_id 来自可信会话 metadata，不接受模型覆盖。
- 保留稳定工具定义和消息追加语义；网络失败不重放结果未知的动作，不回落本地执行。
- `tests/unit_tests/knowledge_engine/test_analysis_session_process.py` 验证真实进程归属、鉴权及预算，基座装配测试保留旧导入入口。
