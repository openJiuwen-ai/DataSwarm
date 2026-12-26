# 清理基座 patch 的零碎文档注释、上游 typo 与主题视觉改动

## 元信息

| 项 | 值 |
|---|---|
| 日期 | 2026-12-26 |
| 范围 | 基座 patch 中 `interface_deep.py`、`evaluate_stage.py`、`rails/project_memory/files.py`、`light.css`、`SettingsPage.css`、`index.css`、`Input.css`、`FileViewer.tsx`、`EditGoalModal.tsx`、`Subagent.css`、`vite.config.ts` 与 `Feedback.css` |
| 前序 | [F21](F_21_knowledge-extraction-settings-plugin.md)、[F23](F_23_reduce-base-shell-patch.md) |

## 背景

审查剩余基座 patch 时发现两类非必要改动：

- 无功能价值的零碎项：`interface_deep.py` 只改动一句中文 docstring；`evaluate_stage.py`、`rails/project_memory/files.py` 在已有 `from __future__ import annotations` 的文件里补 `Any` 导入（上游 typo，运行期无影响）。
- 主题/视觉改动：`light.css`（`--color-border-focus` 改灰、新增 `--color-workspace-delete-action`）、`SettingsPage.css`（焦点/禁用配色 token）、`index.css`（全局焦点/弹层/时间线/tooltip 规则）、`Input.css`、`FileViewer.tsx`、`EditGoalModal.tsx`、`Subagent.css`、`vite.config.ts` 默认端口调整。确认产品不再需要这些视觉改动。

## 决策

- 上述 11 个文件全部还原到基线（移出 patch）。
- 保留的共享反馈组件 `Feedback.css` 原先引用被还原的 `--color-workspace-delete-action`，改为复用基座既有 `--color-feedback-danger`。
- `DataSwarm` 自身的 `dataswarm/frontend` 主题变量不受影响。

## 拒绝的方案

- 保留主题改动：产品确认不需要，且增加基座前端跟进冲突面。
- 为 `Feedback.css` 保留 `light.css` 的一行变量定义：直接复用基座已有 danger token 更简洁。

## 验证

- 基座前端 `npx tsc --noEmit`；基座 patch 重新生成后 `dev_workspace.py status` 无差异；patch 中无 `color-workspace-delete-action` 引用。
