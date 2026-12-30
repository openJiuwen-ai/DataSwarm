# DataSwarm 业务前端（iframe 页面）

本目录是知识引擎同源托管的 DataSwarm 业务 SPA 源码，包含 7 个业务页：数据资产、数据接入、指标语义、业务术语、业务知识、本体工作台、语义版本。页面由知识引擎 `GET /embed` 入口加载，不再通过基座 `jiuwenswarm/channels/web/frontend` 的 patch 交付。语义版本页见 `features/release/` 与 [F42](../../docs/features/F_42_release-page-and-version-graph.md)；页面上可以把选中的版本设为生效版本（只影响之后新开的任务），见 [F43](../../docs/features/F_43_manual-release-activation-and-task-release-tag.md)；也可以清空生效版本（之后新开的任务不再绑定版本，对话使用当前草稿的实时语义），见 [F44](../../docs/features/F_44_clear-active-and-unbound-live-consumption.md)。

绑定状态与指针分开：版本页的“无法绑定”展示原因、允许导出和重新绑定；已选择的版本仍能清空，但不能激活无法绑定的版本。工作台发布后按返回值区分是否生效。见 [F45](../../docs/features/F_45_release-semantic-protocol-and-workspace-binding.md)。

## 结构

- `src/EmbedApp.tsx`：读取 `page` / `workspace_id` / `embed=1`，映射 7 个页面、处理页内导航事件、初始化工作空间。
- `src/features/`：从原产品页面迁入的业务源码（按页组织），只保留页面实际使用的共享符号；不引用 `jiuwenswarm` 或宿主 `features/webui`、`services/webClient`、`stores/sessionStore` 等模块。
- `src/shared/`、`src/components/`、`src/stores/`、`src/utils/`：页面实际使用的本地共享层；宿主无关实现优先在这里补齐。
- `src/i18n/locales/{zh,en}.json`：只保留各页使用的 namespace。

## 开发与构建

```bash
cd dataswarm/frontend
npm ci
npm run dev      # 本地开发（可用 VITE_DATASWARM_ENGINE_URL 指向知识引擎）
npm run build    # 输出 dist/，不进 Git
```

- 构建产物 `dist/` 由发布流程注入到包内 `dataswarm/frontend/dist`，知识引擎 `dataswarm/knowledge/service/frontend_pages.py` 默认读取；可用 `DATASWARM_FRONTEND_DIST` 覆盖。
- API 经 `utils/dataEngineUrl.ts` 指向页面同源知识服务，Vite 开发模式默认使用 30003，显式 `VITE_DATASWARM_ENGINE_URL` 优先。入口挂载业务页前从 URL 初始化工作空间并校验目录，防止首个请求使用旧缓存。
- 所有接口请求走 `utils/engineApi.ts`（`engineRequest`/`fetchAllPages`/`pickDeclared`），只调用正式接口 `/v1/workspaces/{workspace_id}/...`，按统一信封解析并自动带 `Idempotency-Key`；响应字段变化先改后端契约与 `docs/specs/S_17_edke-v1.openapi.json`。契约见 [S17](../../docs/specs/S_17_edke-v1-api.md)。
- 纯逻辑单测用 `node --test`（Node 26 可直接导入 `.ts`）：`npm run test:engine-api`、`npm run test:glossary-disambiguation`、`npm run test:release-model`，测试文件在 `tests/`。
- 禁止在 `src/` 中引入宿主前端路径（见 `tests/unit_tests/dataagent/test_frontend_boundary.py`）；新增能力先放本目录本地实现。
- 旧 `dataswarm/patch/dataswarm.patch` 不再包含这些业务页源码；后续如页面改动需同步更新本目录与构建产物注入流程。
