# iframe 业务页面集成契约（标准 extension V2）

## 元信息

| 项 | 值 |
|---|---|
| 类型 | spec |
| 关联模块 | `dataswarm/extension/iframe_pages/`、`dataswarm/knowledge/service/frontend_pages.py` |
| 最近一次修订日期 | 2026-12-24 |
| 关联 feature | [F_15_iframe-pages-extension.md](../features/F_15_iframe-pages-extension.md)（取代旧 `iframe-integration/` 契约） |

## 范围 / 边界

本规约管：6 个业务页面 iframe 的插件包、知识引擎页面托管路由、Iframe URL 参数、工作空间上下文与来源边界。

本规约不管：宿主扩展槽位/组件实现、知识引擎业务接口语义（S08）、字体/产品前端业务页面内部状态、构建归档流程（S15）。

## 不变量

1. **插件自包含且仅贡献 UI**：`dataswarm/extension/iframe_pages/` 只包含 `manifest.json` 与 `entry.py`；不携带前端构建产物、mock、反代、安装脚本或宿主注入脚本。插件通过 `dataswarm/extension_runtime.py` 的 `manifest.json` 自动发现逻辑首次部署。
2. **槽位契约**：`manifest.json` 声明 `application.menu`（每页一个实例）、`application.menu.main`（`Iframe` 根）和 `application.sidebar.footer`；实例键固定为 `ds.page.<page_id>`，`menu.main` 的 `ui.ready` 复用宿主传入的 `instance_key`。菜单实例的根组件是 `MenuItem`，带中英文 `title`、`icon` 和 `order`；内置入口的 `order` 为 100 的倍数，6 个业务页取 110–160，紧跟"任务"（100）显示，不声明 `menuPolicy`。
3. **6 个页面固定**：`data-management`（数据资产）、`data-source`（数据接入）、`metrics-v2`（指标语义）、`glossary`（业务术语）、`business-knowledge`（业务知识）、`semantic-browser`（本体工作台），不动态扩展。
4. **页面由知识引擎同源托管**：产品前端源码位于 `dataswarm/frontend/`；知识引擎（默认 `127.0.0.1:30003`）提供 `GET /embed` 及 `/data-management`、`/data-source`、`/dataagent/*` 等 SPA 路由返回产品前端 `index.html`，静态资产（`/assets/*` 等）来自 `DATASWARM_FRONTEND_DIST` 或包内 `dataswarm/frontend/dist`；不遮蔽 `/api/*`、`/internal/*`、`/healthz`、`/ws`；路径拒绝目录穿越。
5. **Iframe URL 契约**：`{DATASWARM_ENGINE_PUBLIC_URL 或 DATASWARM_ENGINE_URL}/embed?page=<page_id>&workspace_id=<workspace_id>&embed=1`；默认引擎地址 `http://127.0.0.1:30003`。`embed` 模式（按 `page` 直达业务页、隐藏自身外壳、读取 `workspace_id`）由 `dataswarm/frontend/src/EmbedApp.tsx` 实现，不在服务或插件中注入运行时脚本。
6. **同源 API / 来源隔离**：iframe 页面与知识引擎 API 同源，页面直接请求 `/api/dataagent/*`（无需 CORS）；引擎 origin 必须与宿主 `app_web` 不同来源，确保宿主 `Iframe` 保留页面存储来源（`allow-same-origin`）。
7. **工作空间上下文**：DataSwarm 宿主在本插件的 `application.sidebar.footer` 复用工作空间选择器。按宿主 `dw.workspace`、配置默认、系统默认、唯一空间解析，无有效选择时等待用户选择。新建成功自动选中。主区用确认后的 ID 更新受管 iframe 的 `workspace_id`，子页面在首次请求前读取该参数。其他插件不受影响。普通 V2 宿主在选项数不超过协议上限时使用 `Select` 和 `ui.change`，超限时只显示文字。
8. **会话跟随工作空间**：从宿主新建的会话写入当前所选空间，分叉会话继承源会话的空间，归属在创建后保持不变。切换空间时，宿主重新加载会话列表；前台会话不属于新空间时进入新建任务页，停在数据页时保持当前数据页，回到任务页再处理。没有归属的会话和定时任务的会话以打开时的空间为准。
9. **宿主零注入**：不修改宿主 `index.html`，不注入 `host-bridge.js`/`embed-boot.js`，不依赖宿主 DOM testid/class/图标/样式重写；宿主菜单按插件组件默认外观渲染。
10. **进程与生命周期**：不新增插件 sidecar 进程；知识引擎作为独立 runtime 随 DataSwarm 应用启动/停止，宿主扩展 V2 负责插件安装/卸载/重载；不再存在 `:8399` 服务。
11. **旧集成层移除**：`iframe-integration/` 及其 `ds-dist/`、`service.mjs`、`host/` 交付整体删除；历史基座前端补丁残留另行审计清理。
