# DataSwarm 系统插件

每个插件独占一个目录，入口由目录内 `manifest.json` 声明。目录内只放随插件部署的文件，ZIP 根目录直接包含清单。扩展代码通过产品宿主的公开适配调用知识服务，不能直接操作分析元库。

- `analysis_runtime/` 在主管的 `turn.start` 通过 SDK 注册会话 Rail，按技能可见性提供路由文案。工作模式替换标准身份，代码与自定义角色原样保留。无在途任务的终态释放 Rail 和工具。需要同时安装匹配的产品包。
- 向量模型（embedding_settings）和知识图谱（graph_settings）1.1.0 各自提供应用设置入口及 assets 下的 HTML、JS、CSS。ZIP 根目录含 manifest.json、entry.py 和 assets/。插件通过 V2 资源目录发布页面，按连接复用。浏览器自动读取配置，直接向知识服务 `/v1/settings/embedding`、`/v1/settings/graph`（及各自 `:test`）提交测试和保存，不经过网关 RPC。仅在受控环境使用。见 [F14](../../docs/features/F_14_settings-plugin-pages.md)、test_graph_settings.py 和 test_embedding_settings.py。
- `analysis_worker/entry.py` 在主管的 `analysis_task` 事件内绑定插件。1.2.0 使用当前会话已绑定的主管 Rail 的 `worker_scope`，包内不导入 DataSwarm 实现。
- `analysis_worker/worker_context.py` 在插件内组装稳定指令、首轮材料和增量反馈。1.2.0 ZIP 根目录包含 `manifest.json`、`entry.py`、`batch.py`、`worker_context.py` 和 `fetch_action.json`。修改 FetchAction 时按其 model_json_schema() 刷新包内契约并运行一致性测试。旧版 1.0.0 通过宿主适配使用同一组装逻辑。
- `analysis_worker/batch.py` 管理原生子 Agent、任务额度和并发收取。子模型逐次本地计数，随任务结果上报。
- `iframe_pages/` 声明 `application.menu`、`application.menu.main`、`application.sidebar.footer` 三个槽位贡献，渲染 6 个业务页菜单、宿主受管 `Iframe` 与工作空间切换器。业务 SPA 与 API 由知识引擎服务同源托管（`/embed` + `/assets` + `/v1/*`）；插件通过 `DATASWARM_ENGINE_PUBLIC_URL`（浏览器可达的引擎地址）生成 Iframe URL，`workspaces.py` 经 `DATASWARM_ENGINE_URL` 调用正式接口 `/v1/workspaces`（列表/新建/改名/删除，新建带 `Idempotency-Key`，失败按稳定错误码提示）；默认均指向本机 30003。`workspaces.py` 用宿主的 Popover、Modal 和 Form 绘制工作空间切换器，每次重绘整棵树，打开状态、页码和表单初值都保存在 `FooterState`。宿主前端 `useWorkspaceSelection.ts` 依赖动作 `ds.workspace.menu` 和 `ds.workspace.select` 的参数，改名要两边一起改。数据接入页的本机路径选择由宿主 `DataswarmIframePage` 追加 `picker_origin` 并承接 `dataswarm.pick-path` 消息。插件不携带前端构建产物、不启动独立服务；菜单通过 `menuPolicy` 开启“更多”，常驻对话（“任务”）、业务页、技能和设置，其余原生入口进入溢出菜单。见 [F15](../../docs/features/F_15_iframe-pages-extension.md)、[F17](../../docs/features/F_17_workspace-plugins.md) 和 test_workspace_switcher.py。
- `branding/` 是 `domain: webui` 的外观包（无后端 `extensions`、无前端入口），`manifest.json` 的 `appearance` 声明品牌名、欢迎语后缀、欢迎区配图与助手头像，资源在 `assets/`。不进入基座前端源码，不使用 `config/branding` 注入层；品牌点以宿主 WebUI 外观部件为准，见 [F19](../../docs/features/F_19_branding-appearance-extension.md)。验证见 `tests/unit_tests/dataagent/test_branding_appearance_extension.py`。
- `workspace_prompt/` 在 `rail.register` 事件里为主管加入 `WorkspacePromptRail`，告诉智能体会话属于哪个工作空间。实现位于 `dataswarm/knowledge/client/workspace_prompt.py`，随产品包更新。见 [F17](../../docs/features/F_17_workspace-plugins.md) 和 test_workspace_prompt_extension.py。
- `cron_workspace/` 是网关插件，应答任务页的 `dataswarm.cron.bind_workspace`，记录任务所属的工作空间，执行时由 `jiuwenswarm/runtime/session_provisioner.py` 读取。见 [F17](../../docs/features/F_17_workspace-plugins.md) 和 test_cron_workspace_extension.py。
- `../boot.py` 调用 `../extension_runtime.py` 为目标实例首次部署内置插件。JiuwenSwarm Extensions V2 发现和激活安装副本。已有版本的升级、禁用及卸载由基座管理，重新启动不会覆盖；开发模式 `scripts/dev/restart-dev*.sh` 会以 `refresh=True` 每次重启覆盖仓库内的插件副本，不改 manifest 版本号。
- 主管与向量配置验证见 `test_analysis_runtime_extension.py`、`test_embedding_settings.py` 和 [F13](../../docs/features/F_13_backend-system-extensions.md)。
- 验证见 `tests/unit_tests/dataagent/test_analysis_worker_extension.py`，接口契约见 [S_02](../../docs/specs/S_02_analysis-runtime-and-task-orchestration.md)。
