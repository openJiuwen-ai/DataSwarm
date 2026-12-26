# 插件用 ops.state 持久化工作空间，F5 后 Iframe 直接恢复

## 元信息

| 项 | 值 |
|---|---|
| 日期 | 2026-12-26 |
| 范围 | `dataswarm/extension/iframe_pages/entry.py`、相关测试与文档 |
| 前序 | [F28](F_28_plugin-sourced-workspace-selection.md)、[F29](F_29_remove-workspace-toolbar-indicator.md) |
| 关联规约 | [S16](../specs/S_16_iframe-integration-contract.md) |

## 背景

F29 之后，插件切换器仍按连接把当前工作空间保存在内存 `FooterState`，F5/重连依赖宿主前端 localStorage `dw.workspace` 的“记住空间 → 隐藏行发出 `ds.workspace.select`”握手来恢复；Iframe 首次渲染可能短暂按默认空间。

上游 Extensions V2 已为后端插件提供 `ops.state.get/set`（`StateRef(package, key, scope)`，`JsonState` 落盘、按插件包隔离；`application` scope 跨连接/重启持久；渲染期间的读取参与 WebUI 状态依赖）。`dataswarm.iframe.pages` 是 agentserver 后端插件，已具备该能力。

## 决策

- 新增应用级状态 `StateRef(package="dataswarm.iframe.pages", key="selected_workspace", scope="application")`，值 `{"workspace_id": "<id>"}`。
- `entry.py`：
  - `ui.ready`（footer/main）在 `footer.lock` 内先 `_restore_workspace`：每连接一次读取持久状态，存在非空 `workspace_id` 时设为当前空间并置 `chosen=True`，再 `reload` 列表；因此 F5/重连后 `application.menu.main` 的 Iframe URL 与 footer 切换器直接带持久空间，不再依赖宿主 localStorage 握手。
  - `on_workspace_action` 处理后在 `footer.chosen` 且 `current` 变化时 `_persist_workspace` 写入当前 id（`state.set` 不在 render build 内调用）；同一连接内继续显式重绘所有已挂载 Iframe 的 `src`。
  - `ops.state` 不可用（轻量测试宿主或无 state 配置）时静默跳过，不阻塞渲染；状态读写异常只告警、保留默认选择行为。
- 宿主 `useWorkspaceSelection.ts` 与 `datasourceWorkspaceStore` 不改；插件恢复时 `chosen=True`，宿主据此采用插件当前空间并更新 `dw.workspace`；无持久状态时仍走原有 `chosen=False → 发出记住空间选择动作` 逻辑。
- 说明：`application` scope 为实例级共享状态（单实例内所有连接共享当前空间）；多浏览器/多用户需要各自独立记住时暂不支持。

## 拒绝的方案

- 在宿主前端继续维护 `dw.workspace` 并在 F5 后靠隐藏行动作恢复插件状态：存在闪烁与竞态，且 Iframe 首个渲染帧可能带默认空间。
- 用 `session` scope 存工作空间：工作空间选择是应用级而非聊天会话级，且聊天空白页尚无 session_id。

## 验证

- `tests/unit_tests/dataagent/test_iframe_pages_extension.py` 新增 `test_selected_workspace_persisted_in_ops_state_survives_refresh`：新连接（模拟 F5）恢复持久空间、切换后写回 `ops.state`、再次刷新按新空间渲染 Iframe；原有渲染/切换/URL 用例通过（5 项）。
- `tests/unit_tests/dataagent/test_workspace_switcher.py`、`tests/unit_tests/dataagent/iframe_workspace.test.mjs` 通过。
- Ruff 通过；基座 patch 未变（`dev_workspace.py status` 无差异）。
