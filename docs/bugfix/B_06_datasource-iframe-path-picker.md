# 数据接入迁移到 iframe 后浏览器无法选择本机文件和目录

## 元信息

| 项 | 值 |
|---|---|
| 日期 | 2026-12-22 |
| 严重程度 | 中，本机路径仍可手填 |
| 范围 | 产品前端路径选择器、宿主 `DataswarmIframePage` 和项目路径选择器 |
| 关联规约 | [S16](../specs/S_16_iframe-integration-contract.md) |
| 测试基线 | Node 4 项通过，pytest 32 项通过、1 项跳过 |

## 现象与根因

数据接入点击“选择文件”直接提示手动填写完整路径。迁移后，子页只查找自己窗口的 pywebview 接口。浏览器没有该接口，子页在请求 Gateway 之前就返回了 `unsupported`。选择文件夹也走同一分支。业务知识通过浏览器读取并上传文件内容，不需要本机路径。

## 决策

本机数据接入页优先使用直接可用的桌面接口，其次通过受管 iframe 向宿主请求选择。宿主在 `features/webui/react/DataswarmIframePage.tsx` 中只为 loopback 数据接入页追加 `picker_origin`，并校验窗口、来源、字段和并发，复用桌面接口或 Gateway 的 `path.select_file` 和 `path.select_directory`。文件选择传递扩展名，结果通过一次性端口送回请求文档。用户取消时保留原值。

## 拒绝的方案

浏览器文件输入框不能提供引擎可复用的绝对路径。上传副本会改变文件更新和目录接入语义。产品页也不应直接依赖宿主的 Web 客户端。

## 验证与限制

- `iframe_workspace.test.mjs` 修前复现原提示，修后覆盖请求来源、格式过滤、路径回填、取消、目录选择、独立页和桌面接口。测试模拟 Gateway 响应。
- 前端边界、Gateway、插件和页面托管测试通过。环境缺少 pywebview，桌面 Python 用例跳过。Windows 原生文件和目录对话框分别验证了打开与取消。
- 两个前端构建和改动文件 ESLint 通过。宿主全量 ESLint 仍有其他文件的错误和警告。
- 本机宿主与产品页面需配套更新。远端部署或直接打开独立页面时仍可手填路径。
