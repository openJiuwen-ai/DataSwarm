# DataSwarm 系统插件

每个插件独占一个目录，入口由目录内 `manifest.json` 声明。目录内只放随插件部署的文件，ZIP 根目录直接包含清单。扩展代码通过产品宿主的公开适配调用知识服务，不能直接操作分析元库。

- `analysis_runtime/` 在主管的 `turn.start` 通过 SDK 注册会话 Rail，按技能可见性提供路由文案。工作模式替换标准身份，代码与自定义角色原样保留。无在途任务的终态释放 Rail 和工具。需要同时安装匹配的产品包。
- 向量模型（embedding_settings）和知识图谱（graph_settings）1.1.0 各自提供应用设置入口及 assets 下的 HTML、JS、CSS。ZIP 根目录含 manifest.json、entry.py 和 assets/。插件通过 V2 资源目录发布页面，按连接复用。浏览器自动读取配置，直接向知识服务提交测试和保存，不经过网关 RPC。仅在受控环境使用。见 [F14](../../docs/features/F_14_settings-plugin-pages.md)、test_graph_settings.py 和 test_embedding_settings.py。
- `analysis_worker/entry.py` 在主管的 `analysis_task` 事件内绑定插件。1.2.0 使用当前会话已绑定的主管 Rail 的 `worker_scope`，包内不导入 DataSwarm 实现。
- `analysis_worker/worker_context.py` 在插件内组装稳定指令、首轮材料和增量反馈。1.2.0 ZIP 根目录包含 `manifest.json`、`entry.py`、`batch.py`、`worker_context.py` 和 `fetch_action.json`。修改 FetchAction 时按其 model_json_schema() 刷新包内契约并运行一致性测试。旧版 1.0.0 通过宿主适配使用同一组装逻辑。
- `analysis_worker/batch.py` 管理原生子 Agent、任务额度和并发收取。子模型逐次本地计数，随任务结果上报。
- `iframe_pages/` 声明 `application.menu`、`application.menu.main`、`application.sidebar.footer` 三个槽位贡献，渲染 6 个业务页菜单、宿主受管 `Iframe` 与工作空间切换器。业务 SPA 与 API 由知识引擎服务同源托管（`/embed` + `/assets` + `/api/dataagent/*`）；插件通过 `DATASWARM_ENGINE_PUBLIC_URL`（浏览器可达的引擎地址）生成 Iframe URL，通过 `DATASWARM_ENGINE_URL` 读取 `/api/dataagent/workspaces`；默认均指向本机 30003。DataSwarm 宿主通过 `WebUIInstanceView` 为本插件接回 `WorkspaceSwitcher`，以宿主选择更新受管 iframe。插件不携带前端构建产物、不启动独立服务。见 [F15](../../docs/features/F_15_iframe-pages-extension.md)。
- `../boot.py` 调用 `../extension_runtime.py` 为目标实例首次部署内置插件。JiuwenSwarm Extensions V2 发现和激活安装副本。已有版本的升级、禁用及卸载由基座管理，重新启动不会覆盖。
- 主管与向量配置验证见 `test_analysis_runtime_extension.py`、`test_embedding_settings.py` 和 [F13](../../docs/features/F_13_backend-system-extensions.md)。
- 验证见 `tests/unit_tests/dataagent/test_analysis_worker_extension.py`，接口契约见 [S_02](../../docs/specs/S_02_analysis-runtime-and-task-orchestration.md)。
