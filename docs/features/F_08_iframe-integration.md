# iframe 集成层（历史，已由标准 extension V2 方案取代）

> 旧 `iframe-integration/`（插件 sidecar、`ds-dist` 拷贝、宿主注入脚本）已删除；
> 当前实现见 [F_15](F_15_iframe-pages-extension.md) 与
> `dataswarm/extension/iframe_pages/`、`dataswarm/knowledge/service/frontend_pages.py`。
> 下文仅保留历史决策记录。

## 元信息

| 项 | 值 |
|---|---|
| 日期 | 2026-12-16 |
| 范围 | `iframe-integration/`（plugin / service / host / README） |
| 状态 | 已在宿主上跑通并验证；基座源码未改，本次以独立增量目录交付，等待普通 MR 合入 |

## 背景

宿主已有一套原生导航与侧栏；需要把 DataSwarm 的数据页面接进来，同时不改动宿主业务源码、
不产生第二套菜单或第二套侧栏。宿主提供 `application.menu` / `application.menu.main` 插槽与
官方 `Iframe.tsx` 渲染适配器，具备以系统插件方式承载 iframe 的条件。

## 决策

- 走系统插件机制生成 iframe 页面，宿主前端业务源码、基座 `jiuwenswarm/` 一律不改。
- 只保留宿主原生一套侧栏：iframe 内隐藏 `app-shell` 的 rail、`session-sidebar-rail`、
  `app-connection-toast`，并把布局收成单列，让业务内容铺满；宿主官方 iframe 控件条也隐藏。
- 宿主 `dist/index.html` 只加一行 `host-bridge.js` 接线：隐藏插件注入的重复菜单但保留触发锚点，
  在捕获阶段拦截宿主原生 5 个数据菜单点击，转发给隐藏的插件菜单实例触发 iframe。
- 页面范围收口为 5 个数据页：数据资产、数据接入、指标语义、业务术语、业务知识；
  任务、技能、逆向工程、知识、设置等保持宿主原生，不 iframe 化。
- 工作空间显式化：iframe src 带 `page`、`workspace_id`、`embed=1`；
  `embed-boot.js` 在运行时给同源 `/api/` 请求补 `workspace_id` 并对齐 URL；
  前端 bundle 自带直连知识引擎的改写，`:8399` 保留 `DS_BACKEND_BASE` 反代兜底。
- 剪贴板：宿主 sandbox 未授予 `allow-clipboard-write`，`embed-boot.js` 把
  `clipboard.writeText` 包装成原生失败即回落 `document.execCommand('copy')`，
  使「复制全部连接信息」等按钮在 iframe 内可用。
- 交付自包含：安装脚本不猜任何开发机绝对路径，宿主 `index.html` 用显式参数或 `DS_DIST_INDEX`；
  随附网关 WS 适配器；ZIP 固定时间戳可复现、同版本重复安装优雅跳过；
  验证脚本截图输出到 `host/proof/`。
- 基座升级不随本次交付：直接改基座源码的变更按 patch 归档 MR 单独走，
  本次全部内容属普通源码 MR。

## 拒绝的方案

- 直接在宿主上改前端源码、为每个侧边栏开发 iframe 页面：会把基座更新与 iframe 增量混在一起，撤回。
- 插件注入一整套菜单形成重复入口：会出现两套导航，撤回；改为转发原生点击。
- 保留 develop-refactor 前端完整外壳做「1:1」：会出现两套侧栏，改为只留纯业务页面。
- 把 DataSwarm 基座源码、dist 或补丁复制进交付：不属于 iframe 增量，不纳入。
- 在交付里写死开发机路径、依赖外部未随附的适配器：改为安装脚本自包含。

## 验证基线

前提：已有 DataSwarm 基座（`:30003` 知识引擎、`:30000` 网关）、`:30002` 宿主，Node 18+。
启动 :8399 插件服务后执行 `host/install-plugin.mjs`、`host/install-host-bridge.mjs install`，
在真实宿主逐个点 5 个原生菜单。

| 验证 | 结果 |
|---|---|
| `verify-single-5pages.mjs` | 25 PASS / 0 FAIL |
| `verify-native-nav.py` | 63 PASS / 0 FAIL |
| `verify-copy-fix.py` | PASS |
| `verify-hidden-controls.py` | PASS |
| `verify-functional-calls.py` | 30 PASS / 0 FAIL |

安装链路：`install-plugin.mjs` 重复执行 exit=0、ZIP 可复现；
`install-host-bridge.mjs` 在外部宿主路径下 status/install/uninstall 通过。

## 已知遗留与边界

- 交付不含基座，运行需先启动 DataSwarm 服务栈；基座升级走 patch 归档 MR，与本 MR 声明合入顺序。
- `:8399` 未做 WebSocket 升级，`/ws` 由 SPA fallback 处理；不影响已验证的 5 页 iframe 与 API 调用。
