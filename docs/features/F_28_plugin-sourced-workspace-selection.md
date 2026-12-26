# 工作空间选择改由插件提供摘要，移除宿主引擎请求

## 元信息

| 项 | 值 |
|---|---|
| 日期 | 2026-12-26 |
| 范围 | `dataswarm/extension/iframe_pages/workspaces.py`、基座 patch 前端 `datasourceWorkspaceStore.ts`、`WorkspaceSelector.tsx`、`useWorkspaceSelection.ts`、`DataswarmIframePage.tsx`、`utils/dataEngine*.ts`、i18n、测试 |
| 前序 | [F17](F_17_workspace-plugins.md) |
| 关联规约 | [S16](../specs/S_16_iframe-integration-contract.md) |

## 背景

工作空间的增删改查已由 `dataswarm.iframe.pages` 插件（`workspaces.py`）直接调用知识引擎 `/v1/workspaces` 完成；但宿主前端 `datasourceWorkspaceStore.ts` 仍会自己拉一次 `/v1/workspaces` 列表，仅用于校验当前空间与显示工具栏 `WorkspaceSelector` 的名称/摘要。这遗留了 `utils/dataEngineApi.ts`、`utils/dataEngineUrl.ts` 两个只在宿主 patch 存在的请求层文件。

## 决策

- 插件 `footer_root()` 的 `ds.workspace.menu` `ui.change` 动作参数新增当前空间摘要：`name`、`sources`、`metadata` 和列表数量 `count`（保留 `workspace_id`、`chosen`）。
- 宿主 `useWorkspaceSelection.ts` 读取这些参数：列表不可用（无参数或 `count` 为 0）时保留浏览器记住的空间；否则按既有逻辑先为记住的空间发出选择动作或采用插件的当前空间，并把 id 与摘要写进 `datasourceWorkspaceStore`。
- `datasourceWorkspaceStore.ts` 缩成“当前空间选择”store：只保留 `currentWorkspaceId`（localStorage `dw.workspace`）、`currentWorkspace` 摘要、`workspaceCount` 与 `setCurrentWorkspace`，删除 `/v1/workspaces` 请求、超时/分页/回退逻辑及列表缓存。
- `WorkspaceSelector.tsx` 从 store 读取插件提供的当前空间名称与摘要，不再主动加载列表；跨空间会话名称优先当前空间摘要，否则沿用原回退（非 `default` 显示 workspace id）。
- 删除 `utils/dataEngineApi.ts`（唯一调用方是旧 store）与 `utils/dataEngineUrl.ts`；`DataswarmIframePage.tsx` 内联它需要的引擎地址判断函数。移除不再使用的 `datasourceWorkspace.*` i18n 键（保留 `sessionOwnerTitle`、`unbound`）。
- 会话归属/创建/列表过滤等宿主会话逻辑不变（继续保留 patch）。

## 拒绝的方案

- 继续在宿主拉取 `/v1/workspaces`：与插件重复，且必须维护 host 请求层。
- 让插件在事件参数里携带全部工作空间列表：事件帧体积受限，且宿主只需要当前空间信息。

## 验证

- `node --test tests/unit_tests/dataagent/iframe_workspace.test.mjs`：宿主不再请求工作空间列表，记住的空间/插件选择/列表不可用三条链路通过。
- `tests/unit_tests/dataagent/test_workspace_switcher.py`：插件菜单动作参数扩展后仍通过宿主树校验。
- 基座 patch 重新生成后 `dev_workspace.py status` 无差异；基座前端 `npx tsc --noEmit`。
