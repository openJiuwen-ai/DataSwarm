# DataSwarm 系统插件

每个插件独占一个目录，入口由目录内 `manifest.json` 声明。目录内只放随插件部署的文件，ZIP 根目录直接包含清单。扩展代码通过产品宿主的公开适配调用知识服务，不能直接操作分析元库。

- `analysis_runtime/` 在主管的 `turn.start` 通过 SDK 注册会话 Rail，按技能可见性提供路由文案。工作模式替换标准身份，代码与自定义角色原样保留。无在途任务的终态释放 Rail 和工具。需要同时安装匹配的产品包。
- `embedding_settings/` 提供应用级向量模型设置入口。配置、连通性测试与密钥在知识服务中处理，不走网关 RPC。
- `graph_settings/` 是独立的 AgentServer V2 设置插件。`manifest.json` 声明应用级菜单，`entry.py` 只渲染管理入口。知识服务从产品包中提供同目录的 HTML、JS 和 CSS。更新页面须同步更新知识服务。见 [F12](../../docs/features/F_12_graph-settings-extension.md) 和 `tests/unit_tests/dataagent/test_graph_settings.py`。
- `analysis_worker/entry.py` 在主管的 `analysis_task` 事件内绑定插件。1.2.0 使用当前会话已绑定的主管 Rail 的 `worker_scope`，包内不导入 DataSwarm 实现。
- `analysis_worker/worker_context.py` 在插件内组装稳定指令、首轮材料和增量反馈。1.2.0 ZIP 根目录包含 `manifest.json`、`entry.py`、`batch.py`、`worker_context.py` 和 `fetch_action.json`。修改 FetchAction 时按其 model_json_schema() 刷新包内契约并运行一致性测试。旧版 1.0.0 通过宿主适配使用同一组装逻辑。
- `analysis_worker/batch.py` 管理原生子 Agent、任务额度和并发收取。子模型逐次本地计数，随任务结果上报。
- `../boot.py` 调用 `../extension_runtime.py` 为目标实例首次部署内置插件。JiuwenSwarm Extensions V2 发现和激活安装副本。已有版本的升级、禁用及卸载由基座管理，重新启动不会覆盖。
- 主管与向量配置验证见 `test_analysis_runtime_extension.py`、`test_embedding_settings.py` 和 [F13](../../docs/features/F_13_backend-system-extensions.md)。
- 验证见 `tests/unit_tests/dataagent/test_analysis_worker_extension.py`，接口契约见 [S_02](../../docs/specs/S_02_analysis-runtime-and-task-orchestration.md)。
