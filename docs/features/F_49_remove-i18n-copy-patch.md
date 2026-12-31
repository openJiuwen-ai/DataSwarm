# 还原基座 i18n 产品文案改动并移出 patch

## 元信息

| 项 | 值 |
|---|---|
| 日期 | 2026-12-28 |
| 范围 | `dataswarm/patch/dataswarm.patch`（基座 `en.json`、`zh.json`） |
| 测试基线 | `en.json`、`zh.json` JSON 解析通过；基座 patch 回放后与来源基座子树一致 |
| 前序 | [F_48](F_48_remove-analysis-report-copy.md) |

## 背景

基座 patch 的中英文 locale 里除了分析强度选择器的必需键，还保留了四处产品文案替换：`video_gen_protocol` / `visual_gen_protocol` 的 `Protocol` → `API protocol`（`协议` → `接入协议`）、`multiSession.title` 的 `Work` → `Data Tasks`（`工作` → `数据任务`）、`rsi.createDialog.webProxyTip` 的代理说明改写。它们没有功能或契约依赖：`multiSession.title` 在基座前端未找到静态调用方，`video_gen_protocol` 等只是设置页字段标题，`webProxyTip` 上游原文同样成立。

## 决策

- 四处文案全部还原到基线值，`en.json`、`zh.json` 的 locale patch 只保留分析强度选择器必需的键。
- 由基座快照重新生成 patch，不手工编辑 patch 文本。

## 拒绝的方案

- **继续保留文案调整**：为无功能收益的措辞维护基座 locale 冲突面，价值低。
- **整体替换 locale 文件**：会误删分析强度选择器需要的翻译键。

## 验证

- `en.json`、`zh.json` 均可 `json.loads` 解析，保持 LF。
- `dev_workspace.py status` 干净；patch 回放后基座子树一致。
- 基座 patch 从 47 个文件 / +1411/-141 降至 47 个文件 / +1403/-133（patch 文件 2559 → 2487 行，120,427 → 117,658 bytes）。
