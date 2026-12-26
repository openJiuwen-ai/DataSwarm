# 基座启动壳层小项迁移与还原

## 元信息

| 项 | 值 |
|---|---|
| 日期 | 2026-12-26 |
| 范围 | `dataswarm/python_alias.py`、`dataswarm/boot.py`、基座 patch 中 `common/utils.py`、`desktop_app.py`、`config_set_handlers.py`、`config_service.py`；测试 `tests/unit_tests/test_python_alias.py`、`tests/unit_tests/common/test_dataswarm_config_panel_items.py` |
| 测试基线 | 18 项相关 pytest 通过（`test_python_alias.py`、`test_dataswarm_config_panel_items.py`、`test_dataswarm_boot_config.py`） |

## 背景

基座 patch 里有三项启动壳层小改动：

- 冻结形态 `python`/`python3` 别名 shim（`common/utils.py` 新增 140+ 行、`desktop_app.py` 启动调用）；
- 首次使用引导完成标记 `dw_onboarding_done` 的环境变量映射（`config_set_handlers.py`、`config_service.py`）；
- `enable_free_models` 的配置读取默认值由 `false` 改为 `true`。

## 决策

- **别名 shim 移到产品入口**：新增 `dataswarm/python_alias.py`，实现原样迁入（按 `JIUWENSWARM_DATA_DIR`/`JIUWENSWARM_HOME` 定位 `runtime/bin`，写 `python`/`python3` 的 `.cmd` 与无扩展名 shim 并前插 `PATH`）；由 `dataswarm/boot.py::_apply_defaults()` 在冻结形态统一调用，覆盖 `dataswarm-desktop` 等所有产品入口，且在拉起任何子进程之前生效。基座 `common/utils.py` 与 `desktop_app.py` 的对应改动还原（`common/utils.py` 中 URL 凭据脱敏的独立改动保留）。单测迁到 `tests/unit_tests/test_python_alias.py`。
- **删除 `dw_onboarding_done`**：全仓无消费者，还原 `config_set_handlers.py`、`config_service.py` 的映射，删除 `test_dataswarm_config_panel_items.py` 中的共享键断言。
- **还原 `enable_free_models` 默认值**：产品 `dataswarm/instance_defaults.py` 已在实例配置播种时写入 `enable_free_models: true`，基座 fallback 恢复为上游的 `false`。

## 拒绝的方案

- 在基座保留别名 shim：入口产品启动前就需要 PATH，放产品入口即可，减少基座文件跟进冲突。
- 保留 `dw_onboarding_done` 映射待后续引导：无当前消费者，等引导真正落地再加。

## 验证

- `tests/unit_tests/test_python_alias.py`：非冻结返回 None、POSIX/Windows shim 内容与可执行位、exe 路径变化重写、PATH 幂等、`.cmd` 编码/行尾与中文路径。
- `tests/unit_tests/common/test_dataswarm_config_panel_items.py`：图谱凭据仍不由基座 config 面板管理。
- `tests/unit_tests/test_dataswarm_boot_config.py`：实例配置默认值（含 `enable_free_models`）与内嵌扩展部署通过。
- 基座 patch 重新生成后 `dev_workspace.py status` 无差异，文件数 78 → 76（`config_set_handlers.py`、`config_service.py` 退出 patch，`common/utils.py` 只剩 13 行 URL 凭据脱敏，`desktop_app.py` 只剩 11/1 行文件选择器改动）。
