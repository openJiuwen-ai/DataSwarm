# 工作空间切换器、智能体提示与定时任务归属由系统插件提供

## 元信息

| 项 | 值 |
|---|---|
| 日期 | 2026-12-24 |
| 范围 | `dataswarm/extension/iframe_pages/workspaces.py`、`dataswarm/extension/workspace_prompt/`、`dataswarm/extension/cron_workspace/`、`dataswarm/knowledge/client/workspace_prompt.py`、宿主前端 `features/webui/react/useWorkspaceSelection.ts` |
| 前序 | [F15](F_15_iframe-pages-extension.md) |
| 关联规约 | [S08](../specs/S_08_workspace-and-multi-source.md)、[S16](../specs/S_16_iframe-integration-contract.md) |

## 背景

工作空间有两处直接面向用户和智能体：左下角的切换器，以及告诉智能体"本会话属于哪个空间"的提示。两处都写在基座源码里时，基座每次更新都要重新合并。宿主的 Extensions V2 提供弹窗、表单组件和 `rail.register` 事件，两处都可以放进系统插件。

## 决策

### 切换器

- `dataswarm.iframe.pages` 1.2.0 在 `application.sidebar.footer` 绘制"切换空间"入口。点击后列出全部空间，显示名称、数据源和元库，可以新建、修改、删除和切换。
- 列表和修改都经过知识引擎的 `/api/dataagent/workspaces`，每次打开菜单重新读取。`default` 和 YAML 声明的空间不提供修改和删除。
- 新建后自动切换到新空间；删除当前空间后回到默认空间。接口拒绝时弹窗保持打开，保留填写的内容并显示原因。
- 每页 50 个空间，打开菜单时停在当前空间所在的页。
- footer 槽位每次重建整棵组件树，因此菜单是否打开、页码和弹窗都由插件按连接保存。

### 会话跟随

会话列表和新会话属于宿主前端，插件没有接口可以写入。宿主保留 `useWorkspaceSelection.ts`，读取切换器两个动作的参数，在插件和 `datasourceWorkspaceStore` 之间同步当前空间。约定见 [S16](../specs/S_16_iframe-integration-contract.md) 第 7 条。

### 智能体提示

- `dataswarm.workspace.prompt` 1.0.0 在 `rail.register` 事件里为工作、代码和团队模式的主管加一个 Rail，在每次模型调用前更新提示段。
- 通用子 Agent 继承主管的 Rail 列表，但列表在插件加入之前已经确定，所以由主管的 Rail 给它们加一份，使用主会话的空间。
- 提示文字随请求语言选择中文或英文。

### 定时任务归属

- 任务页创建的任务不经过会话。宿主前端创建任务后，把任务编号和当前空间发给网关方法 `dataswarm.cron.bind_workspace`。
- `dataswarm.cron.workspace` 1.0.0 是网关插件，在 `gateway.request` 事件里应答这个方法，写入 `cron_workspaces.json`，请求不再转发。会话里创建的任务用的是同一份记录。
- 记录失败时任务照常保留，在默认空间执行。没有记录的任务也在默认空间执行。
- 默认空间由引擎配置决定，AgentServer 启动时经 `dataswarm/upstream_patches/cron_workspace.py` 提供给宿主；宿主代码不引用引擎。

### 没有归属的会话

没有记录空间的会话列在默认空间。用户在里面继续对话时，宿主前端在消息里带上当前空间，服务端只在归属为空时写入。

## 拒绝的方案

- 用页内浏览器插件绘制切换器：需要另外声明和部署一种包，而现有数据页插件已经保存了当前空间并负责重绘页面。
- 行内用"…"下拉菜单：宿主 `Dropdown` 的菜单文字只接受单一语言，改用带双语无障碍名称的图标按钮。
- 执行命令时把空的归属当作默认空间：子 Agent 的会话本来就没有归属，这样会让它们查到默认空间的数据，而不是报错。
- 由插件记住上次的选择：多人使用同一实例时会互相影响，记忆留在各自的浏览器里。

## 升级

已有实例升级数据页插件的步骤见 [F15](F_15_iframe-pages-extension.md) 的"升级已安装的插件"。`dataswarm.workspace.prompt` 和 `dataswarm.cron.workspace` 是新包，已有实例重启后自动安装。

## 验证

- `tests/unit_tests/dataagent/test_workspace_switcher.py`：用真实的工作空间接口和临时存储执行新建、修改、删除、分页、接口拒绝和引擎不可用，每一步的组件树都经过宿主校验。
- `node --test tests/unit_tests/dataagent/iframe_workspace.test.mjs`：真实宿主运行时里的空间恢复和同步。
- `tests/unit_tests/dataagent/test_workspace_prompt_extension.py`：安装插件后，工作和团队模式的真实主管在模型请求里各有一段工作空间提示，通用子 Agent 使用主会话的空间。
- `tests/unit_tests/dataagent/test_cron_workspace_extension.py`：插件安装到真实的网关事件链，记录任务的空间，拒绝不完整的请求，其他请求照常转发。
- `tests/unit_tests/server/test_session_workspace_isolation.py`：会话列表按空间过滤，定时任务的会话进入记录的空间或默认空间。
