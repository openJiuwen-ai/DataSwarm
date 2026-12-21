# 数据知识引擎的进程（dataswarm/knowledge/service/）

数据知识引擎以独立的进程运行，这个目录是它的进程部分：入口、请求分发、启动流程。业务代码在同级目录 `../engine/`。

## 怎样启动

开发和正式环境都用脚本启动，不直接运行模块：

```
./scripts/dev/start-knowledge-engine.sh start | stop | status
```

- 默认监听本机地址 `127.0.0.1`，端口默认 30003（环境变量 `DATASWARM_ENGINE_PORT` 可以改）。要让其他机器上的浏览器直接访问引擎，用环境变量 `DATASWARM_ENGINE_HOST` 改成对外的地址（例如 `0.0.0.0`），并在部署时开放端口。
- 页面直接访问引擎属于跨域请求。默认允许所有页面来源；需要限制时，用环境变量 `DATASWARM_ENGINE_CORS_ORIGINS` 指定允许的来源，多个用逗号分隔。
- 向量和图谱设置页由各自插件交付。知识服务仅提供 /api/dataagent/metrics/embedding-config 和 /api/dataagent/semantic/graph-config 及各自的 /test。配置接口单独处理宿主沙箱的跨域请求，保留 Host 校验，目前无管理令牌或用户身份校验。只在受控环境开放。远端使用时两端配置相同的 DATASWARM_ENGINE_PUBLIC_URL，使用浏览器可达的 HTTPS 地址并保留 Host。
- 业务 SPA 页面（6 个业务页）由知识服务同源托管：`frontend_pages.py` 提供 `/embed` 与 `/data-management`、`/data-source`、`/dataagent/*` 等 SPA 路由返回产品前端 `index.html`，以及发布产物静态资产（`/assets/*` 等）；dist 目录由 `DATASWARM_FRONTEND_DIST` 指定，未指定时读取包内 `dataswarm/frontend/dist`（源码在 `dataswarm/frontend/`）。系统插件 `dataswarm.iframe.pages` 只贡献菜单与受管 `Iframe` URL，不携带前端产物、不启动独立服务。见 [F15](../../../docs/features/F_15_iframe-pages-extension.md)。
- 数据目录与基座共用：环境变量 `JIUWENSWARM_DATA_DIR`，没有设置时是 `~/.dataswarm`。
- 启动脚本先加载数据目录下的 `config/.env`（已经设置的变量优先）。引擎 Python 入口在服务就绪前自动调用 `dataswarm.skill_runtime` 部署产品技能，直接运行模块也执行相同准备。
- 进程号记录在 `<数据目录>/run/knowledge-engine.pid`，日志写在 `<数据目录>/logs/knowledge-engine.log`。
- 一键启动脚本 `scripts/dev/restart-dev.sh`（以及 `restart-dev-linux.sh`）会自动调用它，并导出引擎的地址 `DATASWARM_ENGINE_URL`。

## 模块构成

| 文件 | 职责 |
|---|---|
| `__main__.py` | 进程入口：先绑定端口，再加载业务模块；提供健康检查 `/healthz`（引擎只监听本机时，只允许本机访问），为名单里的页面来源带上跨域响应头并回应浏览器的预检请求，把请求分发给各个模块 |
| `handler_base.py` | 请求处理器的基类：JSON 的读入和写出、查询参数的解析。数据域的各个接口模块只用到这里的四个成员 |
| `dispatch.py` | 请求分发：把 `/api/dataagent/*` 按前缀交给引擎里对应的模块，并为每个请求设置和恢复工作空间上下文 |
| `bootstrap.py` | 启动流程：读取引擎的配置、校验工作空间配置、逐个工作空间建表、迁移数据源引用、启动后台定时循环 |
| `logging_setup.py` | 引擎自己的日志：输出到控制台和一个按大小轮转的文件，隐去密钥和令牌 |
| `internal_auth.py` | 实例内部令牌：按实例生成和读取，进程之间校验用 |
| `graph_settings.py` | 先于通用工作空间分发处理图谱和向量配置 JSON API 及预检。见 [F14](../../../docs/features/F_14_settings-plugin-pages.md) |
| `frontend_pages.py` | 同源托管业务 SPA 的 `/embed` 入口与发布产物静态资产。见 [F15](../../../docs/features/F_15_iframe-pages-extension.md) |
| `analysis_session.py` | `/internal/analysis/session` 校验空间、会话及分析归属，校验主管提交的请求摘要与 token 估算，处理插件派发、动作、用量与报告交付确认。无插件时保留计划，不启动本地推理 |

## 本地铁律

1. 请求的地址（URL）保持不变，接入方不需要改地址。
2. 工作空间内的数据请求自带工作空间标识；分发前设置上下文，结束后恢复，不把「当前空间」留作进程里的状态。
3. 产品对用户的数据库只读：这里不提供任何修改用户数据库的入口。巡检的「执行修复」接口返回拒绝（见 `../engine/governance/http.py`）。
4. 引擎默认只监听本机地址；数据域的接口由页面直接请求引擎，web 入口不转发。页面能直接访问的前提是监听地址浏览器能访问到（见「怎样启动」）。普通数据接口没有登录校验，把监听地址改成对外的地址之前，要先确认只有可信的网络能访问到这个端口。内部分析会话接口另要求实例令牌，不能经模型可调用的公共 runtime 动作提交预算结算或交付确认。

## 改哪里，验证哪里

- `tests/unit_tests/knowledge_engine/`：进程入口（`test_engine_process.py`）、浏览器直接访问（`test_engine_direct_access.py`）、日志（`test_engine_logging.py`）、守护测试和请求分发的测试。
- 服务层面的验证用评测 skill 里的 ST 用例 `st-knowledge-engine-process`（它必须单独运行）。
- 改了启动脚本之后，实际执行一次 `start`、`status`、`stop`。

## 文档同步

改接口或启动方式时同步修订 `docs/specs/S_08`；提交方式见 `docs/AGENTS.md`。
