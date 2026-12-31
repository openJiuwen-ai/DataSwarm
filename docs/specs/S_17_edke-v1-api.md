# `/v1` 正式接口契约（数据知识引擎 EDKE）

## 元信息

| 项 | 值 |
|---|---|
| 类型 | spec |
| 关联模块 | `dataswarm/knowledge/service/v1/`、`dataswarm/knowledge/service/{__main__,handler_base,graph_settings,frontend_pages}.py`、`dataswarm/knowledge/client/engine_client.py`、`packages/dwcli/src/dwcli/main.py`、`dataswarm/frontend/src/utils/engineApi.ts`、`scripts/dataswarm/edke_contract.py` |
| 最近一次修订日期 | 2026-12-31 |
| 关联 feature | [F_18](../features/F_18_edke-v1-api-migration.md)、[F_31](../features/F_31_ontology-release-model.md)、[F_36](../features/F_36_capability-separation-readonly-consumer.md)、[F_37](../features/F_37_credential-provider-and-rotation.md)、[F_39](../features/F_39_storage-adapters-and-release-scoped-vectors.md)、[F_41](../features/F_41_release-import-export-async-tasks.md)、[F_42](../features/F_42_release-page-and-version-graph.md)、[F_43](../features/F_43_manual-release-activation-and-task-release-tag.md)、[F_44](../features/F_44_clear-active-and-unbound-live-consumption.md)、[F_46](../features/F_46_remove-workspace-change-notify.md) |
| 契约产物 | `docs/specs/S_17_edke-v1.openapi.json`、`docs/specs/S_17_edke-v1-legacy-mapping.md`（由脚本从接口登记生成，不手改，与本规约同目录同名前缀） |

## 先看流程（白话）

数据知识引擎（EDKE）是 DataSwarm 的独立知识服务进程。页面、命令行 `dwcli`、产品技能、插件和分析宿主都通过它读写工作空间、数据源、语义、指标、术语、知识、看板、分析和巡检数据。

**只看一件事：一个请求从进来到回去要过哪几道门。**

1. 请求到达引擎的监听端口。只有 `/v1` 开头的地址是正式接口；健康检查 `/healthz` 和业务页面托管（`/embed`、静态资产）是另外两件无关的事，其它任何地址一律 404。
2. 路由在全部登记过的接口里找到**唯一一个**方法加地址都匹配的接口。找不到就是 404 `NOT_FOUND`；地址存在但方法不对是 405 `METHOD_NOT_ALLOWED`，并在 `Allow` 头里列出允许的方法。没有「按前缀一把兜住」的接口。
3. 按登记声明检查调用方身份和能力（个人版本机默认全部允许；企业的 ExecutionGrant 留到后续阶段接入）。缺能力直接 403 `ACCESS_DENIED`，不进入后面的参数校验、工作空间解析或业务代码——只读消费主体直接调用编辑、发布、导入、写配置等隐藏接口同样被拒绝。标成「只给宿主用」的接口还要求调用来自本机回环地址并带对实例令牌。部分接口有自己的准入检查（例如设置页接口先看请求来自哪个页面）。
4. 校验查询参数：只接受接口声明过的参数，类型按声明解析，多一个或少一个必填项都是 422。列表接口自动有 `page_size` 和 `page_token`。
5. 地址里有 `{workspace_id}` 的接口，在这里把工作空间解析一次并设为这次请求的上下文；不存在就是 404 `WORKSPACE_NOT_FOUND`。后面的业务代码直接用这个上下文，不用再查；请求结束前一定恢复，不把「当前空间」留在进程里。
6. 校验请求体：必须是 JSON，只接受声明过的字段，未知写字段一律 422（不会悄悄丢掉）；空请求体按接口声明的缺省值处理。
7. 有副作用的 `POST` 必须带 `Idempotency-Key`：同一把键加同一个请求，直接重放上次的结果而不再执行；同一把键换了请求内容，409 冲突；上一条还在处理中，409 请稍后再试。
8. 接口声明了 `release="required"`（知识消费接口）时，先解析请求**显式携带**的 `release_id`（GET 在查询参数、带请求体的在请求体）：必须属于路径工作空间且状态为 active；带 `session_id` 时核验会话持久绑定一致（未绑定/已关闭/不一致分别回 `SESSION_RELEASE_UNBOUND`/`SESSION_CLOSED`/`RELEASE_BINDING_MISMATCH`）。失败发生在触碰任何数据源/对象存储之前；通过后 `request.release_id` 是本次请求的权威版本，处理函数不得再自行解析 active。缺 `release_id` 回 `400 RELEASE_REQUIRED`，不回退到默认版本。`release="optional"` 的接口（6 个知识消费接口，[F_44](../features/F_44_clear-active-and-unbound-live-consumption.md)）携带 `release_id` 时走同一套解析；缺失时不取任何版本（也不取 active），保持空进入处理函数、按 Working Copy 实时读；实例开启 `DATASWARM_REQUIRE_RELEASE` 时缺失回 `403 RELEASE_REQUIRED_STRICT`。
9. 执行处理函数，把返回值放进成功信封 `{request_id, trace_id, data}`。失败时统一放进错误信封 `{request_id, trace_id, error}`，业务语义只看稳定的 `error.code`，不看 `message` 的文字；说明和补充信息都经过脱敏。代码里没预料到的异常记日志后回 500 `INTERNAL_ERROR`，不把堆栈或内部细节给调用方。

**为什么只有一个入口：** 浏览器走 HTTP、进程内调用不经过网络、测试直接调处理函数，这三条路都经过同一个 `router.dispatch`，所以身份、校验、幂等和信封只有一套实现。个人版和企业版共用同一套路由和业务核心，差别只在将来的传输方式、身份来源和存储形态，不复制业务实现。

## 术语

| 词 | 含义 |
|---|---|
| 接口（operation） | 一个「HTTP 方法 + 地址模板」，例如 `GET /v1/workspaces/{workspace_id}/metrics`，用 `@route` 显式登记，有全局唯一的 `operation_id` |
| 能力（capability） | 接口要求调用方持有的权限名（如 `metrics:read`、`release:publish`）；个人版本机的本机主体持有全部能力。企业只读消费主体持只读能力、`session:manage` 与 `analysis:run`，不含任何编辑、发布、导入或管理能力（见 F_36） |
| 作用域（scope） | `workspace` 表示地址里带 `{workspace_id}`，成功响应必须在 `data` 里回显实际生效的 `workspace_id`；`none` 是实例级接口 |
| 认证方式（security） | `local` 是普通接口（个人版本机不验凭据）；`instance` 只接受来自本机回环地址且带正确 `X-Jiuwen-Struct-Change-Token` 的调用 |
| 准入检查（guard） | 接口自己的检查，在参数校验之前执行，例如实例设置接口核对页面来源和 Host |
| envelope | 统一的响应外壳：成功是 `{request_id, trace_id, data}`，失败是 `{request_id, trace_id, error:{code, message, retryable, details}}` |
| 稳定错误码（error code） | 大写加下划线的字符串，用 `errors.define` 登记后固定对应一个 HTTP 状态和「能否重试」；同一个码在不同域登记时状态和重试性必须一致 |
| 游标分页（cursor pagination） | 列表请求带 `page_size`/`page_token`，响应带 `items`/`next_page_token`；`page_token` 对调用方不透明，为空串表示没有下一页 |
| 幂等键（Idempotency-Key） | 调用方为一次写操作生成的键，放进同名请求头；服务端按「主体 + 工作空间 + 接口 + 键」记下请求摘要和结果，用来重放或拒绝冲突 |
| 幂等记录的状态 | `in_progress`（已登记、还在执行）和 `done`（已有结果）；超过 15 分钟的 `in_progress` 视为登记它的进程已经不在了 |
| legacy / retired | 旧地址清单里的每条旧接口的归宿：被某个 `/v1` 接口接手（写在接口的 `legacy` 声明里），或明确退役（写在 `v1/retired.py`，不提供 `/v1` 版本） |

## 范围 / 边界

本规约管：`/v1` 的路由登记与匹配规则、请求分发固定顺序、工作空间上下文、成功/错误信封与错误码约束、查询参数和请求体校验、游标分页、幂等、HTTP/进程内两种传输的一致性、能力与实例令牌检查、旧地址映射与退役、契约文件导出与自动化核验、各类调用方的接入方式。

本规约不管：各业务域接口的具体业务语义（工作空间与数据源见 S08，分析见 S02，语义与指标见 S05，其它域见各自 spec/模块指南）；SQL 只读边界（S03）；页面托管路由与 iframe 契约（S16）；产品技能与 `dwcli` 的命令定义（S12）；构建交付（S15）。

**阶段边界：** Working Copy 摘要/校验与 Release 发布/导入接口已随 G4 开放（`releases` 域，业务契约见 [S18](S_18_ontology-release-model.md)）；`release_id` 显式传参与 Session/Release pin 已随 G5 接入；能力分离的服务端强制已随 G5 验证（F_36，按调用方能力拒绝写接口）。企业 ExecutionGrant 的签发/验签/过期与来源范围校验、凭据来源与共享存储/任务上传下载的企业传输后端属于后续阶段（G6/G11）；导入/导出通用异步 Task 与制品已随 G8/F_41 交付，对象存储端口与本地适配见 F_39。个人版与企业远程部署共用同一批接口定义，企业 transport 和认证在后续阶段接入，届时检查顺序和错误语义不变。

## 不变量

1. **正式接口只有 `/v1`。** 每条接口都必须显式登记方法、地址模板、`operation_id`、摘要、能力、作用域、请求/响应声明、是否有副作用、认证方式和取代的旧地址；没有通配符、没有前缀兜底、没有第二条语义相同的旧地址。包导入时不登记，服务绑定端口后在 `registry.load()` 里按固定域顺序导入完再开始服务；任一生产接口没声明能力时加载期直接失败，不带着无保护接口启动。
2. **地址模板规范。** 模板必须以 `/v1/` 开头、没有尾斜杠、没有连续斜杠；参数占满一整段（可以带 `:动作` 后缀）；`{workspace_id}` 只能出现在 `scope="workspace"` 的接口里；路径参数和查询参数不能同名；全局 `operation_id` 唯一；写方法（`POST/PATCH/PUT`）有副作用时必须声明请求体形状；会改状态的接口（`side_effects=True` 或 `PUT/PATCH/DELETE`）不能只挂只读能力（`*:read`、`*:metadata-read`）。匹配优先更具体的地址：路径参数更少的模板优先；参数个数相同时带 `:动作` 的优先于不带动作的（编号里允许出现冒号，`/{id}:probe` 不能输给 `/{id}`）。
3. **响应信封固定。** 成功固定是 `{"request_id","trace_id","data"}`，`data` 必须是对象；唯一例外是 `streaming=True` 的 SSE 流式接口（当前只有 `GET /v1/workspaces/{workspace_id}/analyses:events`）：匹配、能力、工作空间和参数校验仍走同一套分发，失败仍回错误信封；成功后直接返回 `text/event-stream`，事件帧为 `event: <事件名>\ndata: <JSON>\n\n`，心跳为 `: ping` 注释行，不使用 JSON 信封；工作空间作用域接口在 `data.workspace_id` 回显实际生效的工作空间（处理函数没写时由路由补上，声明为封闭对象的响应必须自己声明这个字段）。失败固定是 `{"request_id","trace_id","error"}`，`error` 至少含 `code/message/retryable`，有补充信息时才出现 `details`。`request_id` 每次请求新生成；`trace_id` 优先取合法的 W3C `traceparent` 第二段或 `X-Trace-Id`（字母数字、下划线、连字符，1–64 位），否则新生成。HTTP 响应带 `X-Request-Id` 与 `Cache-Control: no-store`。
4. **错误码是稳定契约。** 抛出的 `ApiError` 使用的码必须已登记，未登记直接是代码错误；每个码固定状态和 `retryable`，重复登记必须一致。错误 `message` 和递归的 `details` 字符串都经过 `mask_sensitive` 脱敏，不出现 SQL 参数、凭据、内部堆栈或上游原始响应；业务异常经 `mapping.py` 翻译成稳定码（含对象存储读写失败统一映射可重试的 `503 OBJECT_STORAGE_UNAVAILABLE`），翻译不了的是缺陷，记日志回 500。校验失败统一用 `422 VALIDATION_FAILED`，`details.fields` 每项是 `{name, reason, message}`，`reason` 取 `unknown_field/unknown_parameter/missing/type/enum/range/length/pattern/null/repeated`。
5. **请求体与查询参数严格按声明。** 查询参数同名出现多次是 `repeated`；未声明的参数是 `unknown_parameter`；查询参数值从文本按声明类型解析（整数/数值/布尔），解析不了是 `type`。请求体为空时：接口不接受请求体则视为 `{}`，对象形状按缺省值填充，必填字段缺了报 `missing`。不接受请求体的接口收到非空对象时，把每个顶层字段报成 `body.<字段>` 的 `unknown_field`。请求体不是合法 JSON 是 `400 INVALID_JSON`；`Content-Type` 去掉参数后不是 `application/json` 是 `415 UNSUPPORTED_MEDIA_TYPE`；`Content-Length` 非法是 `400 INVALID_CONTENT_LENGTH`。单接口默认请求体上限 1 MiB，显式声明 `max_body_bytes` 的可放宽，任何接口不超过 64 MiB；超过回 `413 PAYLOAD_TOO_LARGE`，`details.limit_bytes` 给上限，触发绝对上限时连接不读取请求体并关闭。
6. **游标分页。** 声明为列出的接口自动带 `page_size`（有默认值，超过上限按上限截断而不是拒绝）和 `page_token`。响应含 `items` 与 `next_page_token`；知道总数时含 `total`，还可带状态计数等附加字段。游标绑定下一页偏移、本轮每页条数和其余筛选参数的摘要；游标损坏、偏移非法或带着上一页游标换了筛选条件，回 `400 INVALID_PAGE_TOKEN`。
7. **幂等。** 只有「`POST` 且有副作用」的接口要求 `Idempotency-Key`（去空白后 1–200 个可打印字符，否则 `400 IDEMPOTENCY_KEY_REQUIRED`）。记录的存储键由调用主体、工作空间、`operation_id` 和键组成；请求摘要由 `operation_id`、路径参数、校验后的查询参数和校验后的请求体做规范 JSON 后取 SHA-256；二进制上传体（`binary_media_type` 路由）先归一成 `{binary_sha256, binary_bytes}` 再参与摘要，不把原始字节拼进 JSON——同样的 ZIP 字节得到同样的摘要，不同字节判冲突。没有记录时登记 `in_progress` 再执行；有记录且摘要相同、状态 `done` 时原样重放上次的状态码和响应体，换新的 `request_id`/`trace_id` 并带 `Idempotency-Replayed: true`；摘要不同回 `409 IDEMPOTENCY_CONFLICT`（`details.field = "Idempotency-Key"`）；摘要相同但还在处理中回 `409 IDEMPOTENCY_IN_PROGRESS`（可重试）。可重试的失败和意外异常不记为结果并释放登记，调用方原样重试会重新执行；不可重试的 `ApiError` 照常记为结果，重放得到同一个错误。幂等记录返回的后缀状态和响应体必须是纯 JSON 值（日期、小数、数值库标量等经 `json_safe` 转换后再存）。读不到或登记不了记录时不执行写操作，回 `503 IDEMPOTENCY_STORE_UNAVAILABLE`（可重试）；接口已经成功后写记录失败不改变返回给调用方的结果，只释放登记并记日志。记录至少保留 24 小时；超过 15 分钟的 `in_progress` 视为过期可重新登记。默认存储按数据目录的 `run/edke-idempotency` 一鍵一文件：用 `O_EXCL` 登记，原子写保存结果，定期清掉超过 24 小时的文件；进程内调用和测试用内存实现；企业多副本换成共享数据库实现时路由不变。
8. **分发顺序固定。** 依次为：地址匹配 → 能力检查 → 实例调用方检查 → 接口准入检查 → 查询参数校验 → 进入工作空间上下文 → 请求体校验 → Release/会话 pin 解析（声明了 `release` 的接口，见 `pins.py`）→ 幂等 → 处理函数。任何一步失败都不执行后面的步骤；工作空间上下文无论成功失败都在 `finally` 里恢复。工作空间不存在是 `404 WORKSPACE_NOT_FOUND`（不回显其它工作空间编号）；能读到登记表但空间上下文本身损坏（如登记表读不了）是 `500 INTERNAL_ERROR`，不能伪装成空间不存在。工作空间业务代码抛出的工作空间/连接器异常在域处理函数里经 `mapping.translated()` 翻译。`release` 只允许取空串、`"required"` 或 `"optional"`，声明了后两者的接口必须在查询参数或请求体里声明 `release_id`（契约测试核对；`optional` 的接口上它不能是必填）。
9. **两种传输给出同一个结果。** HTTP 层只负责把 `http.server` 请求读成 `V1Request`（保留重复的查询参数值和同名请求头拼接）、写回 `V1Response`；进程内的 `LocalTransport` 直接构造 `V1Request` 交给同一个 `dispatch`。同一主体对同一契约发同一个请求，HTTP 与进程内得到相同的业务结果和错误码。`LocalTransport` 只在引擎进程内使用，AgentServer 一侧不得导入引擎业务实现。
10. **实例与准入检查在参数校验之前。** 标 `security="instance"` 的接口只接受回环地址调用（否则 `403 ACCESS_DENIED`）且请求头 `X-Jiuwen-Struct-Change-Token` 必须等于本实例内部令牌（否则 `401 AUTHENTICATION_FAILED`）；带 `guard` 的接口（如设置页来源/Host 检查）先过准入再看参数是否合法。普通 `/v1` 数据接口目前没有登录校验，前提是监听地址只对可信网络开放。
11. **成功状态码有约定。** `create*` 接口成功回答 `201`；受理后转后台执行的回答 `202`，能当场同步完成的在 `also_returns` 里列 `200` 并可在该次响应用 `response_status` 改用 `200`；导入类接口允许 `200` 或 `201`；其余 `200`。成功码必须是 2xx。
12. **旧地址零注册、零调用。** 旧清单（`tests/unit_tests/knowledge_engine/v1/legacy_routes.txt`，146 条）里每条旧地址都必须被某个 `/v1` 接口在 `legacy` 里接手，或在 `v1/retired.py` 登记退役并写明原因；退役的没有 `/v1` 版本，将来需要时按本规约重新设计新接口，不恢复旧地址。旧地址不再登记在路由表里，按旧地址和方法调用得到 `NOT_FOUND`；进程入口对非 `/v1`、非页面、非健康检查的地址回 `{"error": "not_found"}` 的 404；产品代码、脚本、技能（含 SKILL.md）里不得再出现旧地址字面量（接口登记里的 `legacy` 说明和退役清单除外）。
13. **契约文件由登记生成。** `python scripts/dataswarm/edke_contract.py` 生成 OpenAPI 3.1 文档和「旧地址 → `/v1`」映射表；`--check` 模式只比对并在不一致时退出 1，用于提交前和流水线。OpenAPI 由每个 `Operation` 的声明推导：路径/查询参数、请求体与响应 schema、按声明自动推出该接口可能返回的通用错误码（有能力的带 `ACCESS_DENIED`、工作空间作用域带 `WORKSPACE_NOT_FOUND`、带请求体的带 413/415/400、有副作用 `POST` 带幂等三码、实例接口带 `AUTHENTICATION_FAILED`）再加域声明的 `errors`；不登记的码在生成时报错。规范命令 `dwcli` 的 `ROUTES` 必须与真实登记的接口和查询参数一一对应。
14. **能力分离在服务端强制。** 调用方持有的能力按登记在分发第 2 步核验，缺能力统一 `403 ACCESS_DENIED`（`details.operation` 为接口 ID），先于参数校验、工作空间上下文、请求体校验、Release pin 解析、幂等和业务处理，因此未授权调用不触碰任何数据面；只读消费主体调用任何编辑、发布、导入、写配置、管理接口都走这条拒绝路径。能力名在加载期与契约测试中分类核对，写接口不能复用只读能力。

## 接口契约

### 地址与命名

- 实例级接口在 `/v1` 下直接命名：`/v1/workspaces`（列表/新建）、`/v1/workspaces:current`、`/v1/workspaces/{workspace_id}:context`、`/v1/workspaces/{workspace_id}:probe`、`/v1/settings/...`、`/v1/data-source-types` 等。
- 工作空间内业务接口：`/v1/workspaces/{workspace_id}/<资源>...`。资源路径用复数 kebab-case；非 CRUD 命令写成 `/<资源或编号>:动作`，例如 `POST /v1/workspaces/{workspace_id}/metrics:query`、`POST /v1/workspaces/{workspace_id}/metrics:import-ossie`、`GET /v1/workspaces/{workspace_id}/glossary:resolve`、`POST /v1/workspaces/{workspace_id}/dashboards/{dashboard_id}/cards:reorder`、`POST /v1/workspaces/{workspace_id}/analysis-sessions/{session_id}:invoke`。编号参数本身可以含冒号，所以动作是这一段里最后一个 `:动作`。
- JSON 字段一律 `snake_case`；查询参数只用接口声明的名字；工作空间只出现在路径和响应回显里，不在查询参数或请求体里传，也不再用 `X-Workspace-Id` 之类的请求头。

### 域与规模（2026-12-29 登记快照）

当前登记 13 个业务域模块，共 183 个接口、154 个不同地址模板；每个接口的完整形状以生成的 OpenAPI 为准。按 OpenAPI tag 统计：

| tag | 接口数 | 主要地址前缀 | 业务模块（`service/v1/domains/`） |
|---|---|---|---|
| `workspaces` | 8 | `/v1/workspaces...` | `workspaces.py` |
| `settings` | 10 | `/v1/settings/{graph,embedding,knowledge-extraction}`（及 `:test`） | `settings.py` |
| `data-sources` | 22 | `/v1/data-source-types`、`/v1/workspaces/{workspace_id}/data-sources...` | `data_sources.py` |
| `sql` | 4 | `/v1/workspaces/{workspace_id}/data-sources/{source_id}/sql:execute|preview`、`/metadata-sql:execute|preview` | `data_sources.py` |
| `releases` | 11 | `/v1/workspaces/{workspace_id}/working-copy...`、`/v1/workspaces/{workspace_id}/releases...`（含 `:export`、`/{release_id}:activate`、`/active:clear`、`/{release_id}/graph`） | `releases.py` |
| `tasks` | 4 | `/v1/tasks/{task_id}`（含 `:upload`/`:finalize`）、`/v1/artifacts/{artifact_id}` | `tasks.py` |
| `sessions` | 3 | `/v1/workspaces/{workspace_id}/sessions...` | `sessions.py` |
| `semantic` | 14 | `/v1/workspaces/{workspace_id}/semantic/...` | `semantic.py` |
| `metrics` | 20 | `/v1/workspaces/{workspace_id}/metrics...` | `metrics.py` |
| `glossary` | 8 | `/v1/workspaces/{workspace_id}/glossary...` | `glossary.py` |
| `knowledge` | 17 | `/v1/workspaces/{workspace_id}/knowledge...` | `knowledge.py` |
| `dashboards` | 19 | `/v1/workspaces/{workspace_id}/dashboards...`、`/dimensions...` | `dashboards.py` |
| `analyses` | 27 | `/v1/workspaces/{workspace_id}/analyses...`、`/analysis-sessions/...` | `analysis.py` |
| `inspection` | 16 | `/v1/workspaces/{workspace_id}/inspection-...` | `inspection.py` |

巡检的「执行修复」入口恒返回 `403 ACCESS_DENIED`（产品对业务数据库只读）；图谱和向量设置接口（`/v1/settings/graph`、`/v1/settings/embedding` 及各自 `:test`）带准入检查（`guard`），只接受本机回环地址或已配置的 HTTPS 公共地址、且 `Origin` 为空/`null`/同源的请求；知识提取模型设置接口（`/v1/settings/knowledge-extraction` 及 `:test`）沿用普通跨域策略，不设该准入检查；宿主内部的分析会话动作接口标为 `instance`，只接受带实例令牌的本机调用。

### 信封

成功：

```json
{
  "request_id": "req_0f3a...",
  "trace_id": "tr_9c1b...",
  "data": {"workspace_id": "ws-1", "items": [], "next_page_token": ""}
}
```

失败：

```json
{
  "request_id": "req_0f3a...",
  "trace_id": "tr_9c1b...",
  "error": {
    "code": "VALIDATION_FAILED",
    "message": "请求体校验失败",
    "retryable": false,
    "details": {"fields": [{"name": "body.foo", "reason": "unknown_field", "message": "接口不接受这个字段"}]}
  }
}
```

通用错误码登记在 `service/v1/errors.py`（固定状态与是否可重试）：`400`（`BAD_REQUEST`、`IDEMPOTENCY_KEY_REQUIRED`、`INVALID_PAGE_TOKEN`、`INVALID_CONTENT_LENGTH`、`INVALID_JSON`、`RELEASE_REQUIRED`）、`401`（`AUTHENTICATION_FAILED`、`GRANT_INVALID`）、`403`（`ACCESS_DENIED`、`RELEASE_REQUIRED_STRICT`）、`404`（`NOT_FOUND`、`WORKSPACE_NOT_FOUND`、`SOURCE_NOT_FOUND`、`RELEASE_NOT_FOUND`、`SESSION_NOT_FOUND`、`TASK_NOT_FOUND`、`ARTIFACT_NOT_FOUND`）、`405`（`METHOD_NOT_ALLOWED`）、`408`（`REQUEST_TIMEOUT`）、`409`（幂等冲突/处理中及业务冲突码，含 `SESSION_CLOSED`、`SESSION_RELEASE_UNBOUND`、`RELEASE_BINDING_MISMATCH`、`TASK_NOT_FINALIZABLE`、`TASK_CONFLICT`）、`410`（`ARTIFACT_EXPIRED`）、`413`（`PAYLOAD_TOO_LARGE`）、`415`（`UNSUPPORTED_MEDIA_TYPE`）、`422`（`VALIDATION_FAILED` 等）、`429`（`RATE_LIMITED`）、`500`（`INTERNAL_ERROR`）、`503`（`SOURCE_UNAVAILABLE`、`CREDENTIAL_UNAVAILABLE`、`GRAPH_UNAVAILABLE`、`OBJECT_STORAGE_UNAVAILABLE`、`METADATA_UNAVAILABLE`、`IDEMPOTENCY_STORE_UNAVAILABLE`、`SERVICE_UNAVAILABLE`）、`504`（`UPSTREAM_TIMEOUT`）。各业务域在自身模块里用 `errors.define` 追加具体错误码（当前共登记 123 个），OpenAPI 的 `ErrorEnvelope.x-error-codes` 按状态汇总全部已登记码。

### 分页、幂等与校验的调用约定

- 列表接口：第一页不传 `page_token`，之后把上一页的 `next_page_token` 原样传回，直到它为空串。
- 写操作：调用方为一次逻辑写生成一把 `Idempotency-Key`，超时或网络失败后用同一把键原样重试；换了请求内容必须换键。页面侧 `engineApi.ts` 为每个 POST 自动生成一把新键；`KnowledgeEngineClient` 和 `dwcli` 也显式传键。
- 校验失败时按 `error.details.fields` 逐项修正，不要解析 `message` 文字；遇到 `WORKSPACE_NOT_FOUND` 应重新读取空间列表；遇到可重试的 409 `IDEMPOTENCY_IN_PROGRESS` 或 503 可以退避后原样重试。

### 统一客户端与调用方

- Python：`dataswarm/knowledge/client/engine_client.py` 的 `KnowledgeEngineClient` + `HttpTransport`（经 `EngineError` 暴露 `code/status/retryable/details`），只允许调用 `/v1/` 开头的路径；引擎进程内测试与进程内调用用 `service/v1/local.py` 的 `LocalTransport`。Agent 客户端、宿主分析会话、插件、技能脚本都经 `/v1` 调用，不再有旧地址分支。
- 浏览器 SPA（`dataswarm/frontend/`）：所有请求走 `src/utils/engineApi.ts`（`engineRequest`、`fetchAllPages`、`pickDeclared`、`EngineApiError`、`setWorkspaceSource`）。`{workspace_id}` 未显式给定时取数据源工作空间 store 的当前空间；成功只把 `data` 交给调用方，失败转成 `EngineApiError`；查询参数过滤空值且只发接口声明过的参数；POST 自动带 `Idempotency-Key`；响应回显的 `workspace_id` 与请求时不一致或等待期间用户切换了空间时抛 `workspace_changed`，防止跨空间写入。各业务 api 模块（数据源、元数据、看板、术语、知识、指标、语义浏览、本体工作台）只经这一层发请求。
- 宿主 Web 前端（`jiuwenswarm/channels/web/frontend`，经基座 patch 维护）：工作空间 store（`stores/datasourceWorkspaceStore.ts`）经 `utils/dataEngineApi.ts` 调用 `/v1/workspaces`（`GET` 分页列表、`POST` 新建带幂等键、`PATCH`/`DELETE`）；`utils/dataEngineUrl.ts` 只把 `/v1/` 开头的相对地址指向知识引擎。知识提取模型设置由系统插件 `dataswarm.knowledge-extraction.settings` 的后端调用 `/v1/settings/knowledge-extraction`（`GET`/`PUT`/`DELETE`，及 `:test`）。
- 命令行 `dwcli`：`ROUTES` 是纯字典字面量，每条命令写「方法 + 地址模板 + 查询参数白名单」；服务端新增查询参数必须同步白名单；契约测试逐条核对命令指向真实登记的接口且参数名一致。
- 产品技能与插件：技能脚本经 `dwcli` 或 `dw_common/scripts/dw_client.py` 调用 `/v1`；`dw-bi-dashboard` 直接调用 `POST /v1/workspaces/{workspace_id}/dashboards:import-from-report`；设置插件调用 `/v1/settings/{embedding,graph}` 及 `:test`，知识提取模型设置插件调用 `/v1/settings/knowledge-extraction` 及 `:test`；`iframe_pages` 调用 `GET /v1/workspaces`；分析依据面板插件与页面调用 `GET /v1/workspaces/{workspace_id}/analyses?session_id=...` 并订阅 `GET /v1/workspaces/{workspace_id}/analyses:events` 的 SSE 流（`sync` 给出当前分析编号与 revision，`invalidate` 提示刷新）。
- 非 `/v1` 的入口：进程入口只额外回答 `/healthz`（引擎只监听本机时仅本机可访问）、页面托管的 `/embed` 与 SPA 路由/静态资产（S16），以及 CORS 预检；它们不套用 `/v1` 信封。引擎入口对 `/v1` 之外的其它业务地址一律回 `{"error": "not_found"}` 的 404；`/v1` 地址上不属于 `GET/POST/PATCH/PUT/DELETE` 的方法由入口直接回 405 `{"error": "method_not_allowed"}`。

### 契约产物与自动化核验

- `python scripts/dataswarm/edke_contract.py` 写入 `docs/specs/S_17_edke-v1.openapi.json` 和 `docs/specs/S_17_edke-v1-legacy-mapping.md`；`--check` 只核对。当前映射表有 172 条旧地址→新接口映射（一条旧接口拆成多个 `/v1` 接口时旧地址出现多行）和 13 条退役。
- 自动化核验在 `tests/unit_tests/knowledge_engine/v1/`：`test_edke_v1_contract.py` 覆盖无兜底路由、每个接口能被自己的地址按方法找到、地址模板与动作优先级、操作 ID 规范、OpenAPI 与登记一致、每条登记接口的错误码都已登记且状态一致、工作空间作用域响应声明 `workspace_id`、旧地址清单全部有归宿且不再登记、产品代码和技能不含旧地址、`create*` 成功状态码约定、`dwcli` 路由表与真实接口对齐；`test_edke_v1_framework.py` 覆盖分发顺序、信封、错误脱敏、校验、分页、幂等（含存储异常与并发登记）、工作空间上下文恢复和写接口能力约束；`test_edke_v1_capabilities.py` 核对能力分类并以企业只读消费主体遍历全部禁止接口确认 403 且不进入数据面；`test_edke_v1_http.py`、`test_edke_v1_client.py` 覆盖 HTTP 适配与两种传输一致性；各业务域各有对应测试文件。

## 数据结构 / 状态机

- **接口登记（`Operation`）**：方法、地址模板、`operation_id`、摘要、处理函数、tag、能力、作用域、查询参数声明、请求体声明（含 `OneOf` 按判别字段选形状）、是否有副作用、成功状态码与 `also_returns`、准入检查、响应声明、旧地址列表、域错误码、是否列表及每页条数范围、请求体上限、认证方式、是否 SSE 流式（仅 GET）、补充说明。登记不合法（重复路由/ID、`{workspace_id}` 越界、缺失请求体声明、状态码或旧地址写法非法、错误码未登记、生产接口未声明能力、会改状态的接口使用只读能力）在加载期直接报错。
- **一次请求（`V1Request`）**：方法、路径、原始查询参数、小写请求头、原始请求体、调用主体、`request_id`、`trace_id`、调用方地址、本机监听端口、匹配到的接口、路径参数、校验后的参数与请求体、工作空间编号、分页器、本次响应状态码覆盖。响应（`V1Response`）是状态码、JSON 对象体、额外响应头；流式接口的响应体为空对象，另带 `EventStream`（迭代 `(事件名, JSON 对象)` 帧，`None` 为心跳），HTTP 层写完或客户端断开时关闭生产者以释放订阅，进程内 `LocalTransport` 不支持流式接口。
- **工作空间上下文**：每个请求进入作用域时用 `workspace_context.set_current(workspace_id)` 解析并设置一次，得到恢复令牌；请求结束时 `reset`。解析不到抛 `WorkspaceNotFound`，映射为 `WORKSPACE_NOT_FOUND`。
- **幂等记录**：`in_progress`（摘要、登记时间）→ `done`（摘要、状态码、响应体、登记时间），或释放删除；`in_progress` 超过 15 分钟视为过期；`done` 记录保留至少 24 小时（文件实现按修改时间清理）。
- **错误码登记表**：`code → {code, status, retryable, message}`，进程内只增不改（重复登记必须状态和重试性相同）。
- **旧地址台账**：旧地址清单（基线盘点结果）→ 每条被 `/v1` 接口的 `legacy` 接手，或进入 `retired.py` 并带原因；映射表由脚本导出，契约测试保证三者不漂移。
- **契约文件**：接口登记 → `openapi.build_document` / `openapi.legacy_mapping` → `docs/specs/` 的 S_17 契约产物；`--check` 比对，不通过以退出码 1 阻断。

## 与其它 spec 的关系

- 上游：S01 决定入口与能力路由；S02（分析）、S05（语义与指标）、S08（工作空间与数据源）等业务域规约定义 `/v1` 接口背后的业务语义和不变量；S11 定义元库；S16 定义页面托管与 iframe。
- 下游：S12 的产品技能与 `dwcli` 调用本规约；S14 前端工作台和 S15 构建交付消费 `/v1` 契约和 OpenAPI 产物。
- 横切：S03 的 SQL 只读边界、S10 的调度与 S17 的实例/准入检查共同保证对外入口的权限与只读约束；S13 约束本轮不新增面向模型的提示或上下文语义。
