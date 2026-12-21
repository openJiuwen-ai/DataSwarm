# 发布包内置 DuckDB excel 扩展

## 元信息

| 项 | 值 |
|---|---|
| 日期 | 2026-12-20 |
| 范围 | `dataswarm/knowledge/engine/access/connectors/duckdb_connector.py`、`pyproject.toml`、`uv.lock`、`scripts/dataswarm/build_dataswarm_dist.py` |
| 关联规约 | [S_15](../specs/S_15_build-delivery-and-archive.md) |
| 测试基线 | `tests/unit_tests/dataagent/test_duckdb_bundled_excel_extension.py` 6 项通过 |

## 背景

Excel 数据源通过 DuckDB 的 `excel` 扩展读取 `.xlsx`。扩展由 DuckDB 按需从官方仓库下载并缓存；离线或发布包运行的机器未预装时，`LOAD excel` 失败，只能整实例回退 pandas，性能与能力都不稳定。

## 决策

- `pyproject.toml` 将 DuckDB 精确锁定为 `duckdb==1.5.6`，`uv.lock` 同步；内置扩展必须与 DuckDB 版本严格匹配。
- `build_dataswarm_dist.py` 在构建 wheel 时按锁定的 DuckDB 版本，从 `extensions.duckdb.org` 下载 `excel.duckdb_extension.gz`（windows/linux/osx 的 amd64/arm64 共 6 个平台），解压校验后注入 `dataswarm/resources/duckdb-extensions/v<版本>/<平台>/excel.duckdb_extension`；下载失败或自检缺失都直接使构建失败。
- `duckdb_connector.py` 读取 `.xlsx` 时按顺序加载：先按当前连接的 DuckDB 版本与平台找包内扩展并用字面量路径 `LOAD`，失败或不存在时再尝试环境已装的 `LOAD excel`；仍不可用则保持原有 pandas 回退。
- [S_15](../specs/S_15_build-delivery-and-archive.md) 记录构建注入与运行时加载优先级。

## 拒绝的方案

- 运行时联网下载扩展：离线发布包仍会失败，且扩展版本随运行环境漂移。
- 只打包构建机当前平台扩展：跨平台 wheel/安装包会缺失扩展。
- 放宽 DuckDB 版本范围：扩展 ABI 与 DuckDB 版本绑定，版本不匹配时加载失败。
- 去掉 pandas 回退：扩展不可用时连原有兜底也丢失。

## 验证

- 单元测试覆盖：版本/平台路径匹配；优先加载包内扩展；包内扩展失败回退环境扩展；两者都失败回退 pandas；构建脚本读取精确版本、拒绝范围声明、为所有平台下载注入。
- `tests/unit_tests/dataagent/test_duckdb_bundled_excel_extension.py` 6 项通过。

## 已知遗留

- 构建机需要能访问 `extensions.duckdb.org`；升级 DuckDB 版本时须同步更新锁定版本与随包扩展。
