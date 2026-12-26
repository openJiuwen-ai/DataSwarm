# 知识提取模型设置迁为系统插件

## 元信息

| 项 | 值 |
|---|---|
| 日期 | 2026-12-26 |
| 范围 | `dataswarm/extension/knowledge_extraction_settings/`、`dataswarm/knowledge/service/v1/domains/settings.py`、`dataswarm/knowledge/engine/knowledge/extraction_llm.py`、基座 patch 前端设置项与 i18n、`scripts/dataswarm/build_dataswarm_dist.py` |
| 前序 | [F14](F_14_settings-plugin-pages.md)、[F17](F_17_workspace-plugins.md)、[F18](F_18_edke-v1-api-migration.md) |
| 关联规约 | [S17](../specs/S_17_edke-v1-api.md) |

## 背景

“设置 → 模型”里的知识提取模型配置原先是宿主前端 patch：新增 React 组件 `KnowledgeExtractionSettings.tsx`、API 封装 `knowledgeExtractionApi.ts`，并在 `models/definition.ts` 注册自定义 section/item；组件使用 `FormDialog`、`SettingsConfirmDialog` 等宿主内部组件，基座前端更新时需要反复合并。

宿主 Extensions V2 现已支持设置槽位贡献（`application.settings` 的 `menu`/`section`/`item`，`webui-tree` 渲染器）以及 `Modal`、`Form`、`Form.Item`、`Select`、`Input.Password`、`Switch` 等弹窗表单组件（工作空间切换器插件已在用）。知识提取模型设置因此可以迁到系统插件，不再保留宿主前端源码改动。

## 决策

- 新增系统插件 `dataswarm.knowledge-extraction.settings`：
  - manifest 在 `application.settings` 槽位贡献 `section`（`location: {"menu": "models"}`）与 `item`（`scope: "application"`、`renderer: {"kind": "webui-tree"}`、`location: {"menu": "models", "section": "dataswarm.knowledge-extraction.settings::extraction"}`），宿主设置页按原生 `models` 模块组装并渲染为一行。
  - `entry.py` 处理 `ui.ready` 与配置/保存/清除/测试连接动作；每个连接保存配置状态与弹窗状态；渲染模型名、地址与思考模式状态，提供配置/修改、测试连接、删除按钮，以及编辑表单 Modal 和清除确认 Modal。
  - 引擎调用走 `DATASWARM_ENGINE_URL`（缺省 `DATASWARM_ENGINE_PUBLIC_URL`、本机 `DATASWARM_ENGINE_PORT`/30003）下的 `/v1/settings/knowledge-extraction`（`GET`/`PUT`/`DELETE` 及 `:test`），在后端线程中执行，不经过网关 RPC。前端文案由插件以中英双语文案对象提供，不再占用宿主 i18n 键。
- 知识服务补连接测试接口 `POST /v1/settings/knowledge-extraction:test`：与图谱/向量设置的 `:test` 同形，接收同一份通道配置且不保存；`extraction_llm.test_extraction_connection` 构建该通道的 provider 并发起一次最小模型调用（`max_tokens=512`、20 秒超时），失败映射为 `CONFIG_CONNECTION_FAILED`。原实现经宿主 `config.validate_model` 测试，迁到插件后由知识服务直接承担。
- 从基座 patch 删除：`KnowledgeExtractionSettings.tsx`、`knowledgeExtractionApi.ts`、`models/definition.ts` 的注册项、`SettingsSection.tsx` 的 `testId` 透传、`SettingsPage.css` 的 `.settings-model-card__logo--icon`、宿主中英文 i18n 的 `knowledgeExtraction*` 键。同期为首次使用引导/插件菜单导航而加的 `settingsNavigation.ts` 两个插件设置目标与 `SettingsPageLayout.tsx` 的 `initialModuleId` 跟随切换 effect 在当前分支无调用方，一并还原。
- 产品构建静态文件清单加入新插件的 `manifest.json` 与 `entry.py`；系统插件部署由既有 `extension_runtime` 自动发现 `dataswarm/extension/*/manifest.json`。

## 拒绝的方案

- 继续保留宿主前端 React 组件：每次基座前端更新仍需合并，且无法复用 V2 设置贡献位。
- 插件使用 `assets/` HTML 页面：配置页是设置页内的一行，`webui-tree` 弹窗表单足够，不需要额外资源页。
- 测试连接继续调用宿主 `config.validate_model`：插件后端没有该 RPC 入口；由知识引擎自己的设置域提供 `:test` 与 graph/embedding 保持一致。
- 保留宿主 i18n 键供插件引用：插件应自给自足，文案随插件交付。

## 验证

- `tests/unit_tests/dataagent/test_knowledge_extraction_settings_extension.py`：manifest 贡献校验、已配置/未配置/环境变量覆盖与加载重试渲染、编辑弹窗保存与字段/错误处理、清除确认/取消、连接测试成功与失败，全部经宿主 `validate_request` 校验。
- `tests/unit_tests/knowledge_engine/v1/test_edke_v1_settings.py`：新增 `knowledge-extraction:test` 成功、协议/思考开关映射、缺字段 422 与连接失败 `CONFIG_CONNECTION_FAILED`。
- 真实 V2 运行时（Registry + WebUIRuntime）安装插件、`ui.ready` → 打开编辑弹窗 → 提交表单 → 引擎 `PUT` 的整链路验证。
- 契约产物经 `scripts/dataswarm/edke_contract.py` 重新生成，`S_17_edke-v1.openapi.json` 与 `S_17_edke-v1-api.md` 同步登记 165 个接口 / 136 个地址模板。
