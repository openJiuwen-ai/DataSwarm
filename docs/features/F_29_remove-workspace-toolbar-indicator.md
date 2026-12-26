# 移除输入框工具栏工作空间标识并简化插件动作参数

## 元信息

| 项 | 值 |
|---|---|
| 日期 | 2026-12-26 |
| 范围 | 基座 patch 中 `WorkspaceSelector.tsx`、`InputArea.tsx`、`ChatPanel.css`、`datasourceWorkspaceStore.ts`、`useWorkspaceSelection.ts`、i18n；插件 `iframe_pages/workspaces.py` 动作参数与测试 |
| 前序 | [F28](F_28_plugin-sourced-workspace-selection.md) |
| 关联规约 | [S16](../specs/S_16_iframe-integration-contract.md) |

## 背景

F28 让插件在 `ds.workspace.menu` 动作里附带当前空间摘要（`name`/`sources`/`metadata`/`count`），供宿主保留输入框工具栏的 `WorkspaceSelector` 静态标识。界面复核发现该标识在常见场景（新对话页、单工作空间等）不显示，产品确认不需要保留；它也是唯一消费这些摘要字段的组件。

## 决策

- 删除 `WorkspaceSelector.tsx` 及 `InputArea.tsx` 中对应 import/渲染；`ChatPanel.css` 整体还原到基线（含只有该文件里的工作空间选择器样式与其它视觉微调）。
- `datasourceWorkspaceStore.ts` 进一步简化为仅保存 `currentWorkspaceId`（localStorage `dw.workspace`）与 `setCurrentWorkspace`，移除 `currentWorkspace` 摘要与 `workspaceCount`；删除宿主 i18n 中已无消费者的 `datasourceWorkspace.*` 整块。
- 插件 `workspaces.py` 菜单动作参数恢复为 `workspace_id` 与 `chosen`（其他环节仍由插件直接对引擎 `/v1/workspaces` 完成）；`useWorkspaceSelection.ts` 恢复只读取这两个参数并按原有“记住空间发选择动作/采用插件当前空间”逻辑同步，不请求引擎列表。
- F28 中移除宿主引擎请求层（`utils/dataEngineApi.ts`、`utils/dataEngineUrl.ts`）的结论不变。

## 拒绝的方案

- 保留工具栏标识并迁到插件 slot：位置会变化，产品确认不需要。
- 为未使用的摘要字段保留 store 与 i18n：属死代码。

## 验证

- `node --test tests/unit_tests/dataagent/iframe_workspace.test.mjs`：7 项通过（不再请求工作空间列表，记住空间/插件选择/列表不可用链路正常）。
- `tests/unit_tests/dataagent/test_workspace_switcher.py`：5 项通过。
- 基座前端 `npx tsc --noEmit` 通过；基座 patch 重新生成后 `dev_workspace.py status` 无差异。
