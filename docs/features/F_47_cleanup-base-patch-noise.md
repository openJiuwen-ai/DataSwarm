# 清理基座补丁中的无价值改动并还原中文文案键

## 元信息

| 项 | 值 |
|---|---|
| 日期 | 2026-12-28 |
| 范围 | `dataswarm/patch/dataswarm.patch`（基座 `desktop_app.py`、`project_adapter.py`、`session_info.py`、`session_metadata.py`、`zh.json`） |
| 测试基线 | JSON 可解析；基座 patch 回放后与来源基座子树差异 0；基座 patch 48 个文件（+1422/-142） |
| 前序 | [F_46](F_46_remove-workspace-change-notify.md) |

## 背景

同步新基线 `develop-7afd54261` 后，基座 patch 中仍有与功能无关的纯噪声改动：四个文件顶部多出的版权头、`desktop_app.py` 的一处空行，以及 `zh.json` 中被删掉的中文文案键。其中 `browser.downloads.minutesAgo/hoursAgo/daysAgo` 仍被 `DownloadPanel` 使用；英文对应键为 `_one/_other`，中文使用基础键，删除后中文相对时间会回退。`reaSetup.enhancedTitle` 与 `stage` 也是未被引用的存量翻译键。

## 决策

- 还原四个文件顶部的版权头与 `desktop_app.py` 的无意义空行，保留实际的 `extensions` 文件选择过滤逻辑。
- 还原 `zh.json` 中被删除的 `minutesAgo/hoursAgo/daysAgo`、`enhancedTitle`、`stage` 文案键，保留分析强度文案、`multiSession.title` 与既有产品文案调整。
- 由基座快照重新生成 patch，不手工编辑 patch 文本。

## 拒绝的方案

- **保留版权头和空行**：没有功能收益，只会扩大基座 patch 的维护面。
- **保留 zh.json 删除键**：`minutesAgo` 等键仍被下载面板使用，删除可能造成中文相对时间回退；且属于无关改动。

## 验证

- `json.loads` 校验 `zh.json` 通过。
- `dev_workspace.py snapshot` 后由 `build_archive_set` 重生成 patch；patch 回放结果与来源基座子树差异 0 项。
- 基座 patch 从 48 个文件 / +1427/-147 降至 48 个文件 / +1422/-142（patch 文件 2636 → 2582 行，124,014 → 121,626 bytes）。

## 已知遗留

- `AnalysisEffortSelector` 等剩余补丁项的简化/插件化与上游化候选见后续分析；本轮只处理零风险噪声。
