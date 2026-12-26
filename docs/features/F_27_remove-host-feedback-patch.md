# 移除宿主前端共享反馈层补丁

## 元信息

| 项 | 值 |
|---|---|
| 日期 | 2026-12-26 |
| 范围 | 基座 patch 中 `features/_shared/ui/Feedback.tsx`、`Feedback.css` 及 6 个 `confirmDialog` 调用方 |
| 前序 | [F26](F_26_remove-chat-html-preview-patch.md) |

## 背景

原 patch 在宿主前端新增共享反馈层（`ToastHost` / `ConfirmHost` / `toast` / `confirmDialog`），并把 `SessionsPanel`、`SkillPanel`、`ClawHubSearchModal`、`OnlineSkillSearchPanel`、`SkillEvolutionModal`、`SkillNetSearchModal` 六处的 `window.confirm` 换成 `await confirmDialog({ title, danger })`。

审查发现宿主前端没有挂载 `ConfirmHost` / `ToastHost`（只有 `Feedback.tsx` 自身定义；产品页的 `dataswarm/frontend/src/EmbedApp.tsx` 挂的是产品页自己的那份）。因此 `confirmListener` 为空，`confirmDialog` 走兜底 `window.confirm(opts.title)`，实际表现与改动前完全一致；且六处调用都只传 `title`/`danger`，没有 `message` 会丢失。自绘确认框和样式从未在宿主渲染。

## 决策

- 删除 `Feedback.tsx`、`Feedback.css`；6 个调用方还原为上游 `window.confirm(...)` 写法并移出 patch。
- 产品页 `dataswarm/frontend` 的 `feedback` 组件（EmbedApp 挂载）不受影响，保留。

## 拒绝的方案

- 在宿主 App 挂载 `ConfirmHost`：需求未提出，且需要额外维护自绘弹窗层。

## 验证

- 全仓检索 `_shared/ui/Feedback` / `confirmDialog` 在宿主前端无残留引用。
- 基座 patch 重新生成后 `dev_workspace.py status` 无差异；基座前端 `npx tsc --noEmit`。
