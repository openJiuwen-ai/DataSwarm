# DataSwarm CLI

独立 HTTP 客户端，仅依赖 Python 3.11+ 标准库，无需安装基座、引擎或数据库驱动。
命令执行需要已启动的 DataSwarm API。

```bash
pip install ./packages/dwcli
dwcli --version
dwcli --base http://127.0.0.1:30003 datasource current --workspace-id <workspace>
dwcli --base http://127.0.0.1:30003 databases tables --workspace-id <workspace> --source-id <source>
```

`DWAGENT_BASE` 可替代 `--base`；本机知识引擎地址也可直接指定。省略地址时兼容`DATASWARM_ENGINE_URL`、`DATASWARM_ENGINE_PORT` 和旧 API 端口变量，默认连接本机知识服务 30003。`--help` 不探测服务。
请求路径只用知识引擎的正式接口 `/v1/workspaces/{workspace_id}/...`（见 [S17](../../docs/specs/S_17_edke-v1-api.md)），响应按 `{request_id, trace_id, data}` / `{request_id, trace_id, error}` 信封解析；新增服务端查询参数须同步 `ROUTES` 白名单。
`--workspace-id` 优先于会话环境变量 `JIUWENSWARM_WORKSPACE_ID`。

Skill 默认从 PATH 定位 `dwcli`，再尝试当前 Python 的 `python -m dwcli`；
`DWCLI_BIN` 可指定独立环境中可执行文件的完整路径（单一路径，不附带参数）。

产品整包安装包含同一客户端。客户端在本仓库的唯一源码为 `src/dwcli/`。

结构化请求通过 `--json-file <file>` 或 `--json-file -`（UTF-8 stdin）传入；查询文本可用
`--sql-file <file>`。stdout 始终输出 UTF-8 JSON，参数帮助和参数解析错误遵循 argparse。
退出码：0 成功，1 服务端/业务失败，2 参数错误或服务不可达。

`datasource current/meta` 通过服务端解析上下文，只返回空间、源身份、方言、库名及脱敏
摘要。`metadata` 为 `{type, database, dialect}`，不提供原始连接串和本机配置路径。
业务读取使用显式 `source_id`，不会自动选择默认业务源。

独立构建：`python -m build --wheel packages/dwcli`。独立 wheel 不包含 `jiuwenswarm`、
`dataswarm`、技能或连接器。

建议独立客户端使用单独虚拟环境。DataSwarm 产品环境已内置相同模块，无需再安装
`dataswarm-cli`；避免两个发行包共同管理同一个 `dwcli` 导入目录。
