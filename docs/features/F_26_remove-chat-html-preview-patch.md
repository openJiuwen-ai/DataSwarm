# 移除聊天卡片 HTML 预览与交互输入框自适应补丁

## 元信息

| 项 | 值 |
|---|---|
| 日期 | 2026-12-26 |
| 范围 | 基座 patch 中 `MediaRenderer.tsx`、`InteractionPrompt.tsx`、`InteractionSlot.css` 及宿主 i18n 的 `chat.previewHtmlReport`、`interactionPrompt.customPlaceholder*` |
| 前序 | [F25](F_25_remove-base-misc-and-theme-patch.md) |

## 背景

基座已具备文档预览链路：聊天消息里的文档卡片由 `FileDownloadList` 渲染，点击触发 `onPreview` → 打开右侧 `ArtifactsPanel` 的 `FilePreview`，HTML（`/file-api/raw-file?...&inline=1` + sandbox iframe）与 Markdown（TextPreview）均可直接预览。

原 patch 额外修改 `MediaRenderer.tsx`（另一条 `mediaItems` 媒体卡片路径），为 `.html` 卡片旁增加“预览报告”按钮和自绘 `HtmlReportOverlay`：
- 属于与基座 `FilePreview` 重复的实现；
- 本地路径生成 `/file-api/raw-file?path=...` 缺少 `inline=1`，后端不会按内联 HTML 返回；
- 业务文档卡片实际走的是 `FileDownloadList`，不经过该入口。

## 决策

- 还原 `MediaRenderer.tsx` 到基线，移除 `chat.previewHtmlReport` 中英文 i18n 键。文档卡片预览继续使用基座 `FileDownloadList → ArtifactsPanel/FilePreview`。
- 还原 `InteractionPrompt.tsx` 与 `InteractionSlot.css` 到基线，移除 `interactionPrompt.customPlaceholderFree`、`customPlaceholderSupplement` 两个 i18n 键，`customPlaceholder` 文案恢复为上游原文（不再自定义输入框自适应高度、自动聚焦与场景占位符）。

## 拒绝的方案

- 修正 `inline=1` 后保留：与基座 `FilePreview` 功能重复，无需自绘 overlay。

## 验证

- 全仓检索 `previewHtmlReport` / `chat-msg-html-preview` / `HtmlReportOverlay` / `customPlaceholderFree` / `customPlaceholderSupplement` 无残留引用。
- 基座 patch 重新生成后 `dev_workspace.py status` 无差异；基座前端 `npx tsc --noEmit`。
