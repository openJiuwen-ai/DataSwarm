# dwcli 独立安装与 HTTP 边界

## 元信息

| 项 | 值 |
|---|---|
| 日期 | 2026-12-05 |
| 范围 | `packages/dwcli/`、`jiuwenswarm/cli/dwcli.py`、数据源 HTTP 上下文、产品技能 |
| 测试基线 | 客户端/技能/引擎与取数回归 368 项通过；补充入口提示/身份契约/独立安装回归 123 项通过（两批有重叠）；最终独立 wheel 与四个技能调用方 11 项通过 |
| 关联 spec | S08、S12 |

## 背景

dwcli 大部分命令已经通过 HTTP 访问知识引擎，但与产品一起打包，`datasource current/meta`
和输出摘要仍导入引擎、读取本地配置与元库。技能写死基座模块路径，无法只安装客户端。

## 决策

- `packages/dwcli/` 独立发布 `dataswarm-cli`，导入包为 `dwcli`，提供 `dwcli` 和
  `python -m dwcli`；运行时仅依赖 Python 标准库。产品整包从同一目录打包客户端，避免两份实现。
- CLI 只处理参数、UTF-8 JSON、HTTP、退出码，不导入基座或知识引擎。`--base` /
  `DWAGENT_BASE` 可连接本机知识引擎或 Web API；显式地址不依赖端口探测。
- `datasource current/meta` 通过公共 HTTP 取得上下文；服务端只返回工作空间、源身份、
  方言、库名和脱敏摘要，不返回原始连接串、元库凭据和配置文件路径。原本只供本地进程
  消费的 `business_db_ref` / `metadata_db_ref` / `meta_db_ref` 等字段退出公开上下文，
  元库名称消费者改读 `metadata.database`。业务查询继续显式 `source_id`。
- 保留旧 `python -m jiuwenswarm.cli.dwcli` 薄转发入口。技能统一通过共享命令定位函数
  使用独立 CLI，保留原有命令参数、JSON 通道、工作空间上下文和错误传播。
- 不修改内部分析会话权限，不把模型票据、预算结算和交付确认开放为公共 CLI 动作。

## 拒绝的方案

- 只搬目录：仍然依赖引擎和本机配置，不能独立安装或连接另一个实例。
- CLI 携带数据库连接器：重复服务端权限、只读和方言逻辑，也使客户端安装依赖膨胀。
- 复制两份 CLI：版本和命令契约容易分叉。
- 强制加 MCP 包装：基座已有命令执行与 Skill 能力，HTTP CLI 可以直接复用。

## 验证

- 独立 wheel 在干净虚拟环境安装，确认没有 `jiuwenswarm` / `dataswarm`；wheel 无第三方运行依赖。
- 通过真实知识服务、两个工作空间和临时 SQLite 源验证上下文、中文 stdin/stdout、取数、只读拒绝、错误码、源目录故障、旧入口。
- `_dw_common`、分析、指标、看板四个脚本直接调用独立安装的命令，均通过。
- 增量 `ruff check`、新模块 `ruff format --check`、CLI 与新增上下文模块 `mypy` 通过。
- wheel 产物为 `dist/dwcli/dataswarm_cli-0.1.0-py3-none-any.whl`；运行目录的 11 个相关技能文件已同步并验证哈希。

## 已知遗留

独立客户端仍需可达的 DataSwarm 服务。知识引擎维持本机监听；独立安装不等于开放远程
引擎监听。已运行的服务不会因源码改变自动重载；本轮未启动或重启产品服务。
整包与独立发行包同时安装时都提供 `dwcli` 导入包，建议客户端单独环境安装，或在产品
环境直接使用整包内置版本；共享实现不代表两个发行包的安装记录互相管理。
