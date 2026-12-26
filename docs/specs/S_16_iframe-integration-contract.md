# iframe 业务页面集成契约（标准 extension V2）

## 元信息

| 项 | 值 |
|---|---|
| 类型 | spec |
| 关联模块 | `dataswarm/extension/iframe_pages/`、`dataswarm/knowledge/service/frontend_pages.py` |
| 最近一次修订日期 | 2026-12-25 |
| 关联 feature | [F_15_iframe-pages-extension.md](../features/F_15_iframe-pages-extension.md)（取代旧 `iframe-integration/` 契约）、[F_17_workspace-plugins.md](../features/F_17_workspace-plugins.md) |

## 范围 / 边界

本规约管：6 个业务页面 iframe 的插件包、知识引擎页面托管路由、Iframe URL 参数、工作空间上下文与来源边界。

本规约不管：宿主扩展槽位/组件实现、知识引擎业务接口语义（S08）、字体/产品前端业务页面内部状态、构建归档流程（S15）。

## 不变量

1. **插件自包含且仅贡献 UI**：`dataswarm/extension/iframe_pages/` 只包含 `manifest.json`、`entry.py` 与 `workspaces.py`；不携带前端构建产物、mock、反代、安装脚本或宿主注入脚本。插件通过 `dataswarm/extension_runtime.py` 的 `manifest.json` 自动发现逻辑首次部署。
2. **槽位契约**：`manifest.json` 声明 `application.menu`（每页一个实例）、`application.menu.main`（`Iframe` 根）和 `application.sidebar.footer`；实例键固定为 `ds.page.<page_id>`，`menu.main` 的 `ui.ready` 复用宿主传入的 `instance_key`。菜单实例的根组件是 `MenuItem`，带中英文 `title`、`icon`、`order` 和 `menuPolicy`；`icon` 取宿主图标白名单名字；内置入口的 `order` 为 100 的倍数，业务页从 110 起按 10 递增；`menuPolicy` 开启 `enableOverflow`、`maxVisible` 为业务页数加 3，用 `orderOverrides` 将原生 `chat`（“任务”）排在首位，6 个业务页之后常驻 `skills` 和 `settings`，其他入口进入“更多”。
3. **6 个页面固定**：`data-management`（数据资产）、`data-source`（数据接入）、`metrics-v2`（指标语义）、`glossary`（业务术语）、`business-knowledge`（业务知识）、`semantic-browser`（本体工作台），不动态扩展。
4. **页面由知识引擎同源托管**：产品前端源码位于 `dataswarm/frontend/`；知识引擎（默认 `127.0.0.1:30003`）提供 `GET /embed` 及 `/data-management`、`/data-source`、`/dataagent/*` 等 SPA 路由返回产品前端 `index.html`，静态资产（`/assets/*` 等）来自 `DATASWARM_FRONTEND_DIST` 或包内 `dataswarm/frontend/dist`；不遮蔽 `/api/*`、`/internal/*`、`/healthz`、`/ws`；路径拒绝目录穿越。
5. **Iframe URL 契约**：`{DATASWARM_ENGINE_PUBLIC_URL 或 DATASWARM_ENGINE_URL}/embed?page=<page_id>&workspace_id=<workspace_id>&embed=1&lang=<zh|en>`；`src` 按 `zh`、`en` 各给一个地址，由宿主按界面语言选用，页面以 `lang` 为准；默认引擎地址 `http://127.0.0.1:30003`。`embed` 模式（按 `page` 直达业务页、隐藏自身外壳、读取 `workspace_id`）由 `dataswarm/frontend/src/EmbedApp.tsx` 实现，不在服务或插件中注入运行时脚本。本机 loopback 数据接入页由宿主追加 `picker_origin=<宿主 origin>`，并通过一次性端口承接 `dataswarm.pick-path` 请求；宿主校验来源、字段与并发后复用桌面或 Gateway 路径选择接口。
6. **同源 API / 来源隔离**：iframe 页面与知识引擎 API 同源，页面直接请求 `/api/dataagent/*`（无需 CORS）；引擎 origin 必须与宿主 `app_web` 不同来源，确保宿主 `Iframe` 保留页面存储来源（`allow-same-origin`）。
7. **工作空间上下文**：切换器由本插件用宿主组件绘制在 `application.sidebar.footer`，经知识引擎正式接口 `/v1/workspaces` 读写。插件按浏览器连接保存当前空间；当前空间不存在时依次选 `default`、`default-ws`、列表第一项。`Popover` 的 `ui.change` 动作 `ds.workspace.menu` 带 `workspace_id`（当前空间）和 `chosen`（本连接是否已选过）；每个空间提供动作 `ds.workspace.select`，参数为 `workspace_id`。插件把当前空间保存在扩展持久状态 `ops.state`（`StateRef(package="dataswarm.iframe.pages", key="selected_workspace", scope="application")`，值 `{workspace_id}`）：切换/新建/删除后写入，`ui.ready` 时读出并作为本连接当前空间（`chosen=True`）；页面 F5 刷新或重新连接后，Footer 与所有 Iframe URL 直接使用持久空间。宿主前端 `useWorkspaceSelection.ts` 只依赖上述两个动作并据此维护当前空间选择，不再自行请求工作空间列表：`chosen` 为假时发出浏览器记住的空间（`dw.workspace`）的选择动作，其余情况把插件的当前空间写入会话状态；没有选择动作表示列表暂时不可用，宿主保留记住的空间。宿主输入区不保留常驻工作空间静态标识。
8. **会话跟随工作空间**：从宿主新建的会话写入当前所选空间，分叉会话继承源会话的空间，归属在创建后保持不变。切换空间时，宿主重新加载会话列表；前台会话不属于新空间时进入新建任务页，停在数据页时保持当前数据页，回到任务页再处理。没有归属的会话列在默认空间（`default` 或 `default-ws`），打开时以当前空间为准，用户继续对话时写入当前空间。
9. **定时任务不归属工作空间**：定时任务不记录「任务 → 数据工作空间」绑定；任务执行会话按没有归属的会话处理（`workspace_id` 为空，列在默认空间）。
10. **宿主零注入**：不修改宿主 `index.html`，不注入 `host-bridge.js`/`embed-boot.js`，不依赖宿主 DOM testid/class/图标/样式重写；宿主菜单按插件组件默认外观渲染。
11. **进程与生命周期**：不新增插件 sidecar 进程；知识引擎作为独立 runtime 随 DataSwarm 应用启动/停止，宿主扩展 V2 负责插件安装/卸载/重载；不再存在 `:8399` 服务。
12. **旧集成层移除**：`iframe-integration/` 及其 `ds-dist/`、`service.mjs`、`host/` 交付整体删除；历史基座前端补丁残留另行审计清理。
