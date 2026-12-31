# 移除基座统一 bash 偏好、PowerShell cmdlet 识别与 shell_discovery

## 元信息

| 项 | 值 |
|---|---|
| 日期 | 2026-12-28 |
| 范围 | `dataswarm/patch/dataswarm.patch`（基座 `shell_environment.py`、`command_tools.py`、`shell_discovery.py`）及对应产品运行时补丁 |
| 测试基线 | `tests/unit_tests/test_dataswarm_boot.py`、`tests/unit_tests/common/test_shell_env_patch.py`、`tests/unit_tests/common/test_import_leaves_stdio_alone.py`、`tests/unit_tests/agents/test_dataswarm_shell_timeout.py` |
| 前序 | [F_49](F_49_remove-i18n-copy-patch.md) |

## 背景

基座 patch 为 Windows 上的 shell 选择带了三组额外改动：`shell_discovery.py` 共享 Git Bash 发现逻辑、`JIUWENSWARM_SHELL_PREFERENCE=bash` 统一 bash 路由与系统提示词分支、PowerShell Verb-Noun cmdlet 识别。产品侧另有两个 openjiuwen 运行时补丁依赖上述基座函数，启动引导还注入偏好环境变量。

这些能力不改变分析、知识引擎契约，但持续占用基座 patch 与产品自研补丁；本次决定整体移除，恢复上游 shell 发现、路由与提示词行为。

## 决策

- 基座 `shell_environment.py`、`command_tools.py` 的 shell 发现与路由代码还原基线；删除 `shell_discovery.py`。
- 保留 `command_tools.py` 的会话/工作空间环境变量注入（`JIUWENSWARM_SESSION_ID`、`JIUWENSWARM_WORKSPACE_ID`），仅去掉子进程 `PYTHONUTF8` / `PYTHONIOENCODING` 注入。
- 删除产品侧 `powershell_routing.py`、`preferred_shell_routing.py` 运行时补丁及启动引导、开发脚本中的 `JIUWENSWARM_SHELL_PREFERENCE` 注入。
- 删除仅覆盖上述能力的四个测试文件；`openjiuwen` 命令执行层的 UTF-8 注入由既有 `shell_env.py` 保留。

## 拒绝的方案

- **只移除基座 patch 而保留产品侧 openjiuwen 补丁**：补丁依赖被删除的 `prefer_bash` / `_has_cmdlet_segment`，且失去系统提示词配套后统一路由会把 PowerShell 命令送进 bash。
- **保留 shell_discovery 共享发现模块**：只服务已移除的统一 bash 路由与提示词分支，无独立消费方。

## 验证

- `dev_workspace.py status` 干净；patch 回放一致，基座与 patch 均保持 LF。
- 相关单测 19 passed；`tests/unit_tests/agents` 与 `tests/unit_tests/common` 其余用例通过（`test_context_offload.py` 2 例与本次改动无关，为既有失败）。
- 基座 patch 从 47 个文件 / +1403/-133 降至 45 个文件 / +1262/-37（patch 文件 2487 → 2174 行，117,658 → 104,544 bytes）。
