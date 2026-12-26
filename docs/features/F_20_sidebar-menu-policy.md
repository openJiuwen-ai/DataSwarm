# 业务页侧栏图标与“更多”收敛

| 项 | 值 |
|---|---|
| 日期 | 2026-12-24 |
| 范围 | `dataswarm/extension/iframe_pages/entry.py`、`manifest.json` |
| 关联规约 | [S16](../specs/S_16_iframe-integration-contract.md) |
| 前序 | [F15](F_15_iframe-pages-extension.md) |

## 背景

业务页菜单改用 `MenuItem` 后，侧栏同时显示全部业务页和全部原生入口，没有“更多”折叠；部分业务页图标语义不够贴近。宿主已提供 `menuPolicy`（溢出、最大可见数、原生项排序覆盖）与 lucide 图标白名单。

## 决策

- 从宿主白名单挑选近似图标：数据资产 `database`、数据接入 `server`、指标语义 `chart-column`、业务术语 `file-text`、业务知识 `folder-open`、本体工作台 `share-2`。所有图标必须存在于 `whitelist.json`，不在白名单的图标会被宿主跳过。
- `MenuItem` 统一声明 `menuPolicy`：`enableOverflow: true`，`maxVisible = len(PAGES) + 3`（上限 20），`orderOverrides` 将原生 `chat`（“任务”）排在首位，`skills`、`settings` 排在业务页之后；`priority: 10`。结果侧栏常驻对话、6 个业务页、技能、设置，其余原生入口（智能体、工作空间、团队、连接器市场、应用市场、实验、个人上下文、记忆、更新、审批等）进入“更多”。
- 开发模式每次 `./scripts/dev/restart-dev.sh` 重启都会以仓库当前源码覆盖内置插件副本（含 `iframe_pages` 与本改动），不依赖修改 manifest 版本号；正式发布升级按 F15 流程处理。

## 拒绝的方案

- 使用自定义 SVG/品牌图标：`MenuItem.icon` 只接受宿主白名单 token，扩展图标协议不在本次范围。
- 隐藏原生侧栏项：宿主 `menuPolicy` 不提供隐藏字段，只能通过排序把项挤出可见区；依赖原生项 id 的排序在宿主隐藏该平台项时自然失效，不影响剩余项。

## 验证

- `tests/unit_tests/dataagent/test_iframe_pages_extension.py`：菜单渲染断言图标取自白名单、每个 `MenuItem` 携带 `menuPolicy`、业务页 order 小于 `skills`/`settings` 且 `chat` 排在首位。
- `tests/unit_tests/dataagent/test_extension_runtime_refresh.py`：开发刷新覆盖同版本插件代码，并在仓库版本前进时替换整包目录。
- 开发模式由 `scripts/dev/restart-dev.sh`、`restart-dev-linux.sh` 在启动前调用 `ensure_product_extensions(..., refresh=True)` 刷新内置插件副本（不改 manifest 版本号）；相关 dataagent 测试通过，基座前端无需改动。

## 已知遗留

- `maxVisible` 上限 20；业务页增加到 8 个时需重新评估排序，以免设置与原生智能体的顺序值 200 重叠。
- 若宿主新增原生入口且默认 order 落在可见区内，需要补充 `orderOverrides`。
