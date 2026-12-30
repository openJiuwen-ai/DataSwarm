# 业务页面以标准 extension V2 插件 + 知识引擎同源托管交付

| 项 | 值 |
|---|---|
| 日期 | 2026-12-18 |
| 范围 | `dataswarm/extension/iframe_pages/`、`dataswarm/knowledge/service/frontend_pages.py`、知识引擎路由、插件部署（6 个业务页） |
| 关联规约 | S01、S08、S15 |
| 前序 | [F08](F_08_iframe-integration.md)（旧 `iframe-integration/` 集成层，已废弃） |

## 背景

旧 `iframe-integration/` 在插件包之外自建 `:8399` Node sidecar，复制完整 SPA 构建产物（`ds-dist/`）、自带 mock 与反代，并通过 `host-bridge.js` / `embed-boot.js` 在运行时修改宿主与 iframe DOM。它功能上能跑通，但把页面托管、插件生命周期和应用部署混在一起，还把大量基座前端补丁/构建产物带进交付。

## 决策

- 系统插件按常规目录放到 `dataswarm/extension/iframe_pages/`，只包含 `manifest.json`、`entry.py` 与 `workspaces.py`，不携带前端构建产物、服务脚本或宿主注入脚本。
- `manifest.json` 只使用宿主已有槽位与组件：
  - `application.menu`：贡献每页一个 `MenuItem` 菜单实例，实例键 `ds.page.<page_id>`，`order` 从 110 起按 10 递增，`icon` 取宿主图标白名单；`menuPolicy` 开启“更多”，常驻对话（“任务”）、业务页、技能和设置，其余原生入口进入溢出菜单，由宿主侧栏与内置入口统一排序、渲染；
  - `application.menu.main`：复用宿主上报的实例键渲染宿主受管 `Iframe`；
  - `application.sidebar.footer`：工作空间切换器，见 [F17](F_17_workspace-plugins.md)。
- 6 个业务 SPA（数据资产、数据接入、指标语义、业务术语、业务知识、本体工作台）的前端源码作为产品正常源码放在 `dataswarm/frontend/`，不再放在基座 patch 中；由知识引擎 runtime（`dataswarm/knowledge/service/frontend_pages.py`）同源托管构建产物：
  - `GET /embed` 与 `/data-management`、`/data-source`、`/dataagent/*` 等 SPA 路由返回 `index.html`；
  - 静态资产（`/assets/*` 等）来自 `dataswarm/frontend/dist`（`DATASWARM_FRONTEND_DIST` 可覆盖）；
  - 页面与业务 API 同源，调用 `/api/dataagent/*` 不需要 CORS；与宿主 `app_web` 不同来源，满足宿主 `Iframe` 来源隔离和 `allow-same-origin` 条件；
  - 不托管 `ds-dist` 构建拷贝，不新增独立前端进程；前端 dist 由应用构建/发布流程提供并注入 wheel 的 `dataswarm/frontend/dist`。
- `dataswarm/frontend/src/EmbedApp.tsx` 在正式前端构建内实现 embed 模式：读取 `page` / `workspace_id` / `embed=1` / `lang`，按页映射渲染 6 个页面并初始化工作空间；不注入宿主脚本。
- 插件 URL 参数：
  - `DATASWARM_ENGINE_PUBLIC_URL`：浏览器可达的知识引擎地址，用于生成 iframe URL；未设置时回落到 `DATASWARM_ENGINE_URL`；
  - `DATASWARM_ENGINE_URL`：Handler 服务端读取工作空间列表的内部地址；
  - 默认 `http://127.0.0.1:30003`（`DATASWARM_ENGINE_PORT` 可覆盖端口）。
  - iframe URL：`{engine_public_base}/embed?page=<id>&workspace_id=<ws>&embed=1&lang=<zh|en>`。插件按中文和英文各给一个地址，宿主选用当前界面语言的那个；切换界面语言后页面用新地址重新加载。
- 每个浏览器连接各自保存当前工作空间。切换后插件重新生成已打开页面的 iframe URL，页面在新空间里重新加载。
- 宿主会话跟随同一个工作空间：新建会话写入所选空间，切换空间时刷新会话列表，并离开不属于新空间的前台会话。逻辑在宿主前端 `multi-session/state/createWorkspaceSession.ts` 和 `useWorkspaceSessions.ts`，`App.tsx` 只负责接入。
- 插件不启动/依赖任何本地服务，不修改宿主 `index.html`，不注入 DOM/CSS；`embed` 模式由前端构建实现（前端按 `page`/`workspace_id`/`embed=1` 直达业务页）。

## 目录

```text
dataswarm/extension/iframe_pages/
├── manifest.json
├── entry.py        # 菜单、主区页面和槽位接入
└── workspaces.py   # 工作空间切换器

dataswarm/frontend/
├── package.json / package-lock.json / vite.config.ts / tailwind.config.js
└── src/
    ├── main.tsx / EmbedApp.tsx
    ├── features/{data-management,datasource,metricsV2,dashboard,semanticBrowser}
    ├── shared/、components/、stores/、utils/、i18n/、styles/、assets/
    └── ...

dataswarm/knowledge/service/frontend_pages.py
```

## 升级已安装的插件

插件在每个实例上只自动安装一次，安装后的副本由宿主管理，重启时保持实例里的版本。`manifest.json` 的版本提高后，已有实例按下面的步骤换成产品包里的版本：

1. 停止实例。
2. 删除数据目录（默认 `~/.dataswarm`，由 `JIUWENSWARM_DATA_DIR` 指定）下的 `extension_pkgs/dataswarm.iframe.pages/` 和 `.dataswarm-iframe-pages-installed`。配置了 `extensions.install_dir` 或 `EXTENSION_INSTALL_DIR` 时，插件目录在对应的安装目录下。
3. 启动实例，插件按产品包里的版本重新安装。

1.0.0 的菜单不是 `MenuItem`，`application.menu` 不显示它。实例里装的是 1.0.0 时，左侧栏没有 6 个业务页入口，按上述步骤升级到 1.1.0 后恢复。实例里装的是 1.1.0 时，左下角是只能切换的下拉框，数据页切换空间后会话列表仍留在原空间，按同样的步骤升级到 1.2.0。1.2.0 同时为业务页菜单增加图标与侧栏 `menuPolicy`（常驻对话（“任务”）、业务页、技能和设置，其余原生入口进入“更多”）；开发模式每次 `restart-dev.sh` 重启由脚本刷新已安装副本，不依赖修改版本号，发布实例升级仍按上述流程重装。实例里装的是 1.2.0 时，左侧栏没有语义版本页入口（页面本体、发布跳转与 `/embed?page=releases` 都已可用，只是菜单缺这一项），按同样的步骤升级到 1.3.0 后恢复。新实例首次启动直接安装产品包里的版本。

## 验证

- `tests/unit_tests/dataagent/test_iframe_pages_extension.py`：manifest 三槽位加载、ZIP 真实 V2 包安装、菜单/Iframe/footer 渲染、工作空间切换重渲染、引擎 URL 默认值/环境变量校验。
- `tests/unit_tests/knowledge_engine/test_frontend_pages.py`：`/embed` 返回 SPA shell、SPA 路由 fallback、静态资产 MIME、路径穿越与缺失文件拒绝、dist 缺失 503、不遮蔽 `/api` 与 `/healthz`。
- `node --test tests/unit_tests/dataagent/iframe_workspace.test.mjs`：新连接恢复浏览器记住的空间、会话跟随插件的选择、列表不可用时保留选择、iframe 首次数据请求、页面按地址里的 `lang` 选择语言，以及数据接入页经宿主选择本机文件和目录。
- `node --test tests/unit_tests/dataagent/workspace_sessions.test.mjs`：新建会话写入所选空间，切换空间时刷新会话列表、离开或保留前台会话，没有归属的会话列在默认空间。
- `tests/unit_tests/dataagent/test_frontend_boundary.py`：产品前端无宿主前端 import、包含 6 个页面与 embed 路由、基座 patch 不包含 6 页前端文件且只触及基座源码。
- `tests/unit_tests/dataagent/test_analysis_worker_extension.py`：内置插件首次部署集合包含 `dataswarm.iframe.pages`。
- `dataswarm/frontend`：`tsc --noEmit` 与 `vite build` 通过；构建产物 dist 注入 wheel（`build_dataswarm_dist.py` 双前端构建）。
- 旧 `iframe-integration/` 与基座 patch 中旧数据页前端源码已清理（当前 patch 不含 6 页源码，保留宿主工作空间接入）。

## 后续

- 2026-12-24：业务接口统一迁到正式 `/v1` 接口后，页面调用的地址从 `/api/dataagent/*` 改为 `/v1/*`，页面托管不遮蔽的前缀同步改为 `/v1/*`（见 [F_17](../features/F_18_edke-v1-api-migration.md)、[S_17](../specs/S_17_edke-v1-api.md)）。本文其余历史描述保持原样。
