# 数据知识引擎的进程（dataswarm/knowledge/service/）

数据知识引擎以独立的进程运行，这个目录是它的进程部分：入口、请求分发、启动流程。业务代码在同级目录 `../engine/`。

## 怎样启动

开发和正式环境都用脚本启动，不直接运行模块：

```
./scripts/dev/start-knowledge-engine.sh start | stop | status
```

- 默认监听本机地址 `127.0.0.1`，端口默认 30003（环境变量 `DATASWARM_ENGINE_PORT` 可以改）。要让其他机器上的浏览器直接访问引擎，用环境变量 `DATASWARM_ENGINE_HOST` 改成对外的地址（例如 `0.0.0.0`），并在部署时开放端口。
- 页面直接访问引擎属于跨域请求。默认允许所有页面来源；需要限制时，用环境变量 `DATASWARM_ENGINE_CORS_ORIGINS` 指定允许的来源，多个用逗号分隔。
- 企业部署设置环境变量 `DATASWARM_REQUIRE_RELEASE=1`（个人实例不设）：本实例不允许无版本的语义消费——6 个可活读的知识消费接口缺 `release_id` 回 `403 RELEASE_REQUIRED_STRICT`，清空生效版本被拒，未绑定版本的任务不能开始分析。个人实例上未绑定即活读（Working Copy 实时）。引擎的每个请求都是本机主体，没有可区分个人/企业的身份，形态只能由实例自己声明。见 [F44](../../../docs/features/F_44_clear-active-and-unbound-live-consumption.md)。
- 向量和图谱设置页由各自插件交付。知识服务提供 `/v1/settings/embedding`、`/v1/settings/graph`（各自的 `:test`）和 `/v1/settings/knowledge-extraction`（含 `:test`）。设置接口单独处理宿主沙箱的跨域请求，保留 Host 校验，目前无管理令牌或用户身份校验。只在受控环境开放。远端使用时两端配置相同的 DATASWARM_ENGINE_PUBLIC_URL，使用浏览器可达的 HTTPS 地址并保留 Host。
- 业务 SPA 页面（7 个业务页）由知识服务同源托管：`frontend_pages.py` 提供 `/embed` 与 `/data-management`、`/data-source`、`/dataagent/*` 等 SPA 路由返回产品前端 `index.html`，以及发布产物静态资产（`/assets/*` 等）；dist 目录由 `DATASWARM_FRONTEND_DIST` 指定，未指定时读取包内 `dataswarm/frontend/dist`（源码在 `dataswarm/frontend/`）。系统插件 `dataswarm.iframe.pages` 只贡献菜单与受管 `Iframe` URL，不携带前端产物、不启动独立服务。7 个页面见 `dataswarm/extension/iframe_pages/entry.py` 的 `PAGES`。见 [F15](../../../docs/features/F_15_iframe-pages-extension.md)。
- 数据目录与基座共用：环境变量 `JIUWENSWARM_DATA_DIR`，没有设置时是 `~/.dataswarm`。
- 启动脚本先加载数据目录下的 `config/.env`（已经设置的变量优先）。引擎 Python 入口在服务就绪前自动调用 `dataswarm.skill_runtime` 部署产品技能，直接运行模块也执行相同准备。
- 进程号记录在 `<数据目录>/run/knowledge-engine.pid`，日志写在 `<数据目录>/logs/knowledge-engine.log`。
- 一键启动脚本 `scripts/dev/restart-dev.sh`（以及 `restart-dev-linux.sh`）会自动调用它，并导出引擎的地址 `DATASWARM_ENGINE_URL`。

## 模块构成

| 文件 | 职责 |
|---|---|
| `__main__.py` | 进程入口：先绑定端口，再加载 `/v1` 的业务域；提供健康检查 `/healthz`（引擎只监听本机时，只允许本机访问），为名单里的页面来源带上跨域响应头并回应浏览器的预检请求，把 `/v1` 请求交给 `v1/http.py`；没有登记的地址一律 404 |
| `handler_base.py` | 请求处理器的基类：只提供写出 JSON（健康检查、未登记地址的 404、预检被拒绝时的 403 共用）和 `json_safe` |
| `v1/` | 正式接口 `/v1`：路由登记与分发（`router.py`）、成功/错误信封与错误码（`errors.py`）、请求体与查询参数校验（`schema.py`）、幂等（`idempotency.py`）、游标分页（`paging.py`）、Release/会话 pin 解析（`pins.py`，见 [S19](../../../docs/specs/S_19_session-pin-and-request-context.md)）、HTTP 适配（`http.py`）、进程内适配（`local.py`）、OpenAPI 导出（`openapi.py`）、旧地址翻译（`mapping.py`）和退役清单（`retired.py`）；`pins.py` 的 `release="required"` 缺版本即拒绝，`release="optional"`（6 个可活读的消费接口）缺版本保持空、处理函数按 Working Copy 实时读，实例开启 `DATASWARM_REQUIRE_RELEASE` 时拒绝；各业务域在 `v1/domains/`（含 `tasks.py` 的通用任务/制品接口；`router.py` 支持 `binary_media_type` 的 ZIP 上传请求体）。契约见 [S17](../../../docs/specs/S_17_edke-v1-api.md) |
| `bootstrap.py` | 启动流程：读取引擎的配置、校验工作空间配置、逐个工作空间建表、迁移数据源引用、启动后台定时循环 |
| `logging_setup.py` | 引擎自己的日志：输出到控制台和一个按大小轮转的文件，隐去密钥和令牌 |
| `internal_auth.py` | 实例内部令牌：按实例生成和读取，进程之间校验用 |
| `graph_settings.py` | 设置页的跨域处理：核对页面来源、给沙箱页面带响应头、回应预检（接口本身在 `/v1/settings`）。见 [F14](../../../docs/features/F_14_settings-plugin-pages.md) |
| `frontend_pages.py` | 同源托管业务 SPA 的 `/embed` 入口与发布产物静态资产；SPA 路由清单 `_SPA_PREFIXES` 与前端 `EmbedApp.tsx` 的 `PATH_PAGES` 是两份清单，新增页面必须同时改两处（否则深链/刷新 404）。见 [F15](../../../docs/features/F_15_iframe-pages-extension.md)、[F42](../../../docs/features/F_42_release-page-and-version-graph.md) |
| `artifact_download.py` | Release 导出制品的受控下载通道：`GET /download/artifacts/{artifact_id}?token=...`（非 `/v1`，HMAC 短期凭证即鉴权），ZIP 字节直写不暴露对象存储地址。见 [F42](../../../docs/features/F_42_release-page-and-version-graph.md) |
| `analysis_session.py` | 宿主分析会话的业务实现：校验空间、会话及分析归属，校验主管提交的请求摘要与 token 估算，处理插件派发、动作、用量与报告交付确认。`begin` 创建/复用产品会话并建立版本绑定（fork 出的会话经 rail 传入 `forked_from`，接管来源会话的绑定，来源未绑定时也保持未绑定；其余按 active Release）；动作按分析账本 pin 进入 Release 固定上下文。无插件时保留计划，不启动本地推理。接口是 `/v1/workspaces/{workspace_id}/analysis-sessions/{session_id}:动作`（只接受带实例令牌的本机调用） |

## 本地铁律

1. 正式接口只有 `/v1`（`/v1/workspaces/{workspace_id}/...`）；旧的未版本化地址（`/api/dataagent/*`、`/api/inspection/*`、`/internal/analysis/session`）已经下线，不保留兼容入口。改接口按 [S17](../../../docs/specs/S_17_edke-v1-api.md) 的规范改 `/v1` 并同步调用方（页面、`dwcli`、技能、插件、基座 patch）。
2. 工作空间写在地址里；路由在分发前解析一次并设置上下文，结束后恢复，不把「当前空间」留作进程里的状态。响应在 `data.workspace_id` 回显实际生效的工作空间。
3. 产品对用户的数据库只读：这里不提供任何修改用户数据库的入口。巡检的「执行修复」接口（`/v1/workspaces/{workspace_id}/inspection-fix-plans/{run_id}:execute`）恒返回 403。
4. 引擎默认只监听本机地址；`/v1` 接口由页面直接请求引擎，web 入口不转发。页面能直接访问的前提是监听地址浏览器能访问到（见「怎样启动」）。普通数据接口没有登录校验，把监听地址改成对外的地址之前，要先确认只有可信的网络能访问到这个端口。宿主分析会话和 `:test` 之类的实例接口另要求实例令牌或本机来源，不能经模型可调用的公共 runtime 动作提交预算结算或交付确认。
5. 能力分离在服务端强制：生产接口必须声明能力（加载期校验），会改状态的接口不能只挂只读能力；缺能力在分发第 2 步统一 403，先于参数校验、工作空间/Release 上下文、幂等和业务处理，企业只读消费主体调用编辑/发布/导入/管理接口也被拒绝（见 [F36](../../../docs/features/F_36_capability-separation-readonly-consumer.md)）。

## 改哪里，验证哪里

- `tests/unit_tests/knowledge_engine/`：进程入口（`test_engine_process.py`）、浏览器直接访问（`test_engine_direct_access.py`）、日志（`test_engine_logging.py`）、守护测试。
- `tests/unit_tests/knowledge_engine/v1/`：`/v1` 框架（`test_edke_v1_framework.py`）、HTTP 适配（`test_edke_v1_http.py`，含二进制上传）、导入/导出任务（`test_release_import_export_tasks.py`）、进程内客户端（`test_edke_v1_client.py`）、契约（`test_edke_v1_contract.py`：登记表、旧地址清单、OpenAPI 与映射表、命令行路由表、旧地址已下线）和各业务域。改了接口登记之后运行 `python scripts/dataswarm/edke_contract.py` 重新导出 `docs/specs/` 的 S_17 契约产物。
- 服务层面的验证用评测 skill 里的 ST 用例 `st-knowledge-engine-process`（它必须单独运行）。
- 改了启动脚本之后，实际执行一次 `start`、`status`、`stop`。

## 文档同步

改接口时同步修订 `docs/specs/S_17`（`/v1` 契约）和相关业务域的 spec；改启动方式时同步修订 `docs/specs/S_08`；提交方式见 `docs/AGENTS.md`。
