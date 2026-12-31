# EDKE 接口重构：存量接口迁到正式 `/v1` 并删除旧未版本化 API（G0–G3）

## 元信息

| 项 | 值 |
|---|---|
| 日期 | 2026-12-24 |
| 范围 | `dataswarm/knowledge/service/v1/`（新增）、`dataswarm/knowledge/service/{__main__,handler_base,graph_settings,frontend_pages}.py`、`dataswarm/knowledge/engine/common/workspace_context.py`、`dataswarm/knowledge/engine/knowledge/review_projection.py`（新增）、`engine/governance/inspection_api.py`（新增）、`dataswarm/knowledge/client/engine_client.py`、`packages/dwcli/`、`dataswarm/frontend/src/`、`dataswarm/extension/{iframe_pages,graph_settings,embedding_settings}`、`dataswarm/skills/{dw-metrics,dw-db-connector,dw-bi-dashboard}`、`docs/specs/S_17`（含 S_17 前缀的 OpenAPI 与映射表产物）及相关 spec/AGENTS、测试与验收脚本；用户授权后追加：`jiuwenswarm/channels/web/frontend/src/{utils,stores,features/settings/services}`（基座 patch 维护）、`dataswarm/patch/dataswarm.patch` |
| 测试基线 | `/v1` 套件 `tests/unit_tests/knowledge_engine/v1` 568 项通过；契约导出 `--check` 通过；全量单元测试对比 G0 基线见「验证」 |
| Refs | 设计 `docs/企业版v2/OntoNexus/02-EDKE接口与执行上下文.md`、`07-验收Pipeline与决策记录.md` G0–G3；阶段门记录见本文「验证」 |

## 背景

DataSwarm 的数据知识引擎（EDKE）原先通过一组未版本化的地址对外提供服务：`/api/dataagent/*`（由 `service/dispatch.py` 按路径前缀分发给 `engine/*/{api,controller}.py`）、`/api/inspection/*`（`engine/governance/http.py` 的 Handler mixin）和宿主分析会话的 `/internal/analysis/session`。每个处理函数各自读查询参数、拼响应、决定状态码和错误格式，没有统一的字段校验、错误码、分页和幂等约定；调用方散布在业务 SPA、`dwcli`、技能脚本、插件、分析客户端和约 36 个测试文件里。

v2 设计（OntoNexus 设计文档 02）要求正式业务 API 只有 `/v1`，个人本机与企业远程部署暴露同一套路由、字段和错误语义；07 文档把落地分成阶段门：

- **G0 干净基线与保护**：确认分支、HEAD、工作区；不带入 v1 分支提交；禁止改动基座 Agent Core / Runtime / Gateway。
- **G1 EDKE API 盘点与契约冻结**：盘点全部旧入口与调用方；建立「旧地址 → `/v1` operation」映射；逐 operation 定义 schema、安全/能力、错误码、分页、幂等与限制；契约测试可运行；不用 catch-all 代替具体接口。
- **G2 EDKE 接口重构与调用方迁移**：`/v1` 路由与统一客户端；所有内部调用方迁移；统一信封、游标分页、未知写字段 422、幂等均有测试；删除旧 API 和兼容入口；grep/路由枚举证明无旧地址。
- **G3 语义核心回归**：经新 `/v1` 调用 Workspace、source、semantic、metrics、analysis 原有功能与测试全绿；共用核心不分叉。

用户明确本轮只做 G0–G3，**先改存量接口**；Release / Working Copy 等特性等 G4 实现 Release 之后再新增或修改 `/v1` 接口。因此本轮 `/v1` 覆盖的是全部既有业务能力，不包含设计中的 Release、Working Copy、Session/Release pin、企业 Grant 等后续阶段内容。

## 决策

### 1. 一个登记表，生成校验、路由、OpenAPI 和映射表

新建 `dataswarm/knowledge/service/v1/`。每个接口用 `@route(method, path, operation_id=..., summary=..., ...)` 显式登记，同时声明查询参数、请求体、响应、能力、作用域、是否有副作用、认证方式、准入检查、错误码和取代的旧地址。同一份字段声明（`schema.py`）既用来校验请求（未知字段拒绝、类型强制、缺省值填充），又用来生成 OpenAPI 3.1 文档（`openapi.py`），所以文档和服务端行为不会各说各话。

- `router.dispatch(V1Request)` 是正式接口的唯一入口：HTTP 适配（`http.py`）把 `http.server` 请求读成 `V1Request`；进程内适配（`local.py` 的 `LocalTransport`）直接构造 `V1Request`。两者走同一套身份、校验、幂等和信封逻辑。
- 检查顺序固定为：地址匹配 → 能力 → 实例令牌（仅 `instance` 接口）→ 接口准入检查（有 `guard` 的接口）→ 查询参数校验 → 进入工作空间上下文 → 请求体校验 → 幂等 → 处理函数；任何一步失败都不执行后面的步骤。工作空间在进入时解析一次（`workspace_context.set_current`），请求结束在 `finally` 里恢复，不把「当前空间」留成进程状态；成功响应在 `data.workspace_id` 回显实际生效的工作空间（路由补默认值，封闭响应声明必须带这个字段，由契约测试检查）。
- 错误只走稳定错误码：`errors.define(code, status, message, retryable=...)` 登记，重复登记必须状态与重试性一致；`ApiError` 使用未登记的码直接报错。`mapping.py` 把业务层的工作空间上下文异常、连接器异常、`PermissionError` 统一翻译成稳定码，并把 `{"ok": false, "error_code": ...}` 形式的结果转成异常（未登记的业务码放进 `details.business_code`，不凭空造错误码）。错误 `message` 和递归的 `details` 字符串经 `mask_sensitive` 脱敏。
- 分页（`paging.py`）：列表接口自动带 `page_size`/`page_token`，响应 `items`/`next_page_token`（空串表示末页），可带 `total` 和状态计数；游标绑定偏移、每页条数和筛选条件摘要，换筛选或损坏游标回 `400 INVALID_PAGE_TOKEN`；`page_size` 超上限按上限截断。
- 幂等（`idempotency.py`）：只有「`POST` 且有副作用」的接口要求 `Idempotency-Key`。记录键是 `[主体, 工作空间, operation_id, 键]`，摘要覆盖 operation、路径参数、校验后的查询参数与请求体。同键同摘要重放上次状态码和响应体（新的 `request_id`/`trace_id`、响应头 `Idempotency-Replayed: true`）；同键不同摘要 `409 IDEMPOTENCY_CONFLICT`；处理中 `409 IDEMPOTENCY_IN_PROGRESS`。可重试失败和意外异常释放登记、不记为结果；不可重试的 `ApiError` 记为结果；记录存储异常时拒绝执行写操作并回 `503 IDEMPOTENCY_STORE_UNAVAILABLE`；成功之后写记录失败不影响本次结果，只释放登记。默认文件存储按 `O_EXCL` 登记、原子写落盘、保留 24 小时、超过 15 分钟的 `in_progress` 视为过期；进程内与测试用内存存储；企业共享存储后续替换实现，路由不变。
- 工作空间不存在单独用 `WorkspaceNotFound(WorkspaceContextError)`（引擎 `common/workspace_context.py`），路由映射为 `404 WORKSPACE_NOT_FOUND`；登记表本身读不了是 `500 INTERNAL_ERROR`，不会伪装成空间不存在，也不会回显其它空间编号。
- 契约产物由 `scripts/dataswarm/edke_contract.py` 生成到 `docs/specs/S_17_edke-v1.openapi.json` 和 `docs/specs/S_17_edke-v1-legacy-mapping.md`，`--check` 用于提交前和流水线比对；当前映射 173 行（一条旧地址拆成多个 `/v1` 接口时重复出现）、退役 12 条。

### 2. 路由与命名按设计落地，不是简单加前缀

- 资源路径用复数 kebab-case，非 CRUD 命令用 `:<动作>`：`/v1/workspaces/{workspace_id}/metrics:query`、`metrics:import-ossie`、`glossary:resolve`、`dashboards:import-from-report`、`dashboards/{dashboard_id}/cards:reorder`、`data-sources/{source_id}/catalog/tables:schema-snapshot`、`analyses/{analysis_id}:submit-plan`、`analysis-sessions/{session_id}:invoke`、`inspection-fix-plans/{run_id}:execute` 等。编号参数允许含冒号，动作取该段最后一个 `:动作`。
- 工作空间只出现在路径和响应回显里，不再出现在请求体/查询参数或 `X-Workspace-Id` 头里；实例级接口（`/v1/workspaces`、`/v1/workspaces:current`、`/v1/settings/*`、`/v1/data-source-types`）不带 `{workspace_id}`。
- 匹配优先更具体的地址：路径参数少者优先；参数个数相同时带动作的优先（`/{id}:probe` 先于 `/{id}`）。没有任何前缀兜底或通配路由，`operation_id` 全局唯一。
- 成功状态码统一：`create*` 答 201；受理后转后台的答 202（能当场同步完成的在 `also_returns` 里列 200）；导入类允许 201；其余 200。契约测试按此约束全部登记接口。
- 运行期只保留 10 个域模块按固定顺序加载（workspaces、settings、data_sources、semantic、knowledge、metrics、glossary、dashboards、analysis、inspection），共 163 个接口、134 个地址模板；域模块只做参数适配与调用既有 `engine/` 业务服务，不复制业务核心。

### 3. 旧 API 全部删除，不留兼容入口

- 删除 13 个旧入口文件：`service/dispatch.py`、`engine/workspace/controller.py`、`engine/datasource/controller.py`、`engine/sql/controller.py`、`engine/databases/controller.py`、`engine/analysis/api.py`、`engine/semantic/api.py`、`engine/dashboard/api.py`、`engine/glossary/api.py`、`engine/knowledge/api.py`、`engine/metrics/api.py`、`engine/metrics/api_v2.py`、`engine/governance/http.py`；同时删除只服务旧 controller 单测的 `tests/unit/channel/_dataagent_test_helpers.py`。其中知识评审投影的纯计算函数原样提取到 `engine/knowledge/review_projection.py`（相对导入深度按新位置调整），巡检业务实现提取到 `engine/governance/inspection_api.py`，供 `/v1` 域模块直接调用。
- `service/__main__.py` 只保留页面托管、`/healthz`、`/v1` 三种分支；CORS 允许的方法随 `/v1` 方法表；其它地址一律 `{"error": "not_found"}` 的 404。`handler_base.py` 收缩为 JSON 写出与 `json_safe`；`graph_settings.py` 只保留设置页跨域处理与预检，设置接口本身在 `/v1/settings`。
- `service/frontend_pages.py` 的 SPA 托管不再遮蔽 `/v1/*`（原 `/api/*`），文档说明同步更新。
- 旧地址清单里每条旧接口都有归宿：被某条 `/v1` 接口的 `legacy` 声明接手（输出到映射表），或进入 `v1/retired.py` 并写明原因（无调用方或功能已下线，不提供 `/v1` 版本）。当前退役 12 条：`workspaces/sources`、`datasource/databases`、`datasource/bind`、`metrics/v2/reprojects`、`semantic/changes`、`semantic/alerts`、`semantic/graph/search`、`glossary/reconcile`、旧 `knowledge/{id}`、`knowledge/schema-candidates/derive`、`knowledge/resolve`、`analysis/efforts`。
- 旧地址不再登记，按旧地址和方法调用得到 `NOT_FOUND`；契约测试扫描 `dataswarm/`、`packages/`、`scripts/` 的产品代码与技能 `.md`，除了接口登记里的 `legacy` 说明、退役清单和进程入口说明文字外不得出现旧地址字面量。

### 4. 所有调用方迁到 `/v1`

- 统一客户端：`dataswarm/knowledge/client/engine_client.py` 的 `KnowledgeEngineClient` + `HttpTransport`（只允许 `/v1/` 路径，`EngineError` 暴露 `code/status/retryable/details`）；引擎进程内用 `service/v1/local.py` 的 `LocalTransport`。分析客户端、宿主分析会话、插件、技能脚本都经 `/v1`。
- 业务 SPA（`dataswarm/frontend/`）：新增共享请求层 `src/utils/engineApi.ts`（`engineRequest`/`fetchAllPages`/`pickDeclared`/`EngineApiError`/`setWorkspaceSource`），`{workspace_id}` 取数据源工作空间 store 当前空间，成功只返回 `data`，POST 自动生成 `Idempotency-Key`，并加跨空间写入保护（响应回显空间与请求不一致或等待期间切换空间时抛 `workspace_changed`）。数据源、元数据、看板、术语、知识、指标、语义浏览、本体工作台等 api 模块全部改走这一层；待术语创建的消歧响应分类也改成读 `/v1` 信封（`glossaryDisambiguation.ts` + `node --test` 用例）。
- `dwcli`：`ROUTES` 里的地址模板改成 `/v1/...`，指标列表等查询参数白名单补齐；契约测试逐条核对命令指向真实登记的接口且参数名一致。
- 产品技能：`dw-metrics/SKILL.md`、`dw-db-connector/SKILL.md`、`dw-bi-dashboard/SKILL.md` 与 `_dw_common/scripts/dw_client.py`、`dw-metrics/scripts/metric_query.py`、`dw-bi-dashboard/scripts/dashboard_tool.py` 改为 `/v1` 与统一信封；`dw-bi-dashboard` 改用 `POST /v1/workspaces/{workspace_id}/dashboards:import-from-report`。
- 插件：图谱/向量设置页（`extension/{graph_settings,embedding_settings}/entry.py`、`assets/settings.js`、`manifest.json`）改调 `/v1/settings/{graph,embedding}` 及 `:test`；`iframe_pages/entry.py` 改读 `GET /v1/workspaces` 的 `data.items`。
- 测试与验收脚本：约 36 个单测/验收文件从直接调旧 controller/handler 改为调用 `/v1` 路由或进程内 `LocalTransport`（工作空间、数据源、语义、指标、术语、看板、知识、分析、巡检、统一业务访问、前端代理契约、变更通知、字段上下文等）。批 17 验收脚本 `tests/acceptance/datasource/batch17/verify_gates.py` 与 `verify_postgres_browsing.py` 改用 `KnowledgeEngineClient(LocalTransport())`。

### 5. 顺手修正的存量缺陷（沿 `/v1` 契约暴露出来）

- `MemoryIdempotencyStore` 误加 `@dataclass(frozen=True)` 导致无法写记录；`FileIdempotencyStore.get` 把读不了的记录文件当成「没有记录」，现在区分缺失（`FileNotFoundError` → 无记录）与不可读（`OSError` 上抛，路由回 503 且不执行写操作）。
- 幂等重放响应体里的数值库标量、日期、小数在写响应时能转换、存盘后重放却不能转换：新增 `plain_body` 统一转成纯 JSON 再保存。
- 指标 `explore` 缺字段时直接 `KeyError`、OSSIE 导入未读取 `source_bindings`、查询日志行带未声明列无法通过响应校验、`top_n: null` 被拒等由严格校验暴露的问题，在域模块里按声明修好（`body.get(...)`、按声明字段投影、`nullable=True`）。
- 新建资源的成功码不统一（指标创建/修订、巡检修复方案原为 200）：按约定统一为 201 并补契约测试。
- 工作空间列表/上下文的未知空间原来笼统归为上下文错误：新增 `WorkspaceNotFound` 子类精确映射 404 `WORKSPACE_NOT_FOUND`，损坏的登记表仍回 500。
- 不接受请求体的接口收到对象请求体原来只有笼统 422：现在把每个顶层字段都报成 `body.<字段>` 的 `unknown_field`，与其他写接口一致。

### 6. 基座更新与宿主前端迁移（用户授权后追加）

- **更新基座**：用 `scripts/dataswarm/fork/dev_workspace.py restore` 把本地 `jiuwenswarm/`、`jiuwenbox/` 恢复为 `dataswarm/baseline.json` 锁定的 `develop-a006e27ec`（commit `a006e27ec537a30a723a45643ba593089c6b5873`）加当前 `dataswarm/patch/dataswarm.patch`，共 5698 个基座文件；替换原来较新的本地基树（已移到 `/tmp/edke-g0/base-before-update/` 外部备份，不进仓库）。
- **修改基座前端残留旧接口调用**（这些文件由基座 patch 新增/维护，改动回写 patch）：
  - `utils/dataEngineUrl.ts`：把 `toDataApiUrl` 的前缀从 `/api/dataagent/`、`/api/inspection/` 改为 `/v1/`。
  - `utils/dataEngineApi.ts`（新增）：统一 `/v1` 请求层——接收成功信封 `{request_id, trace_id, data}` 只返回 `data`，失败信封转成 `EngineApiError`（`code/status/retryable/details`），`POST` 自动生成 `Idempotency-Key`，查询参数跳过空值。
  - `stores/datasourceWorkspaceStore.ts`：列表改 `GET /v1/workspaces` 并按 `next_page_token` 取完所有页；新建改 `POST /v1/workspaces`（带幂等键，读 `data.workspace`）；修改改 `PATCH /v1/workspaces/{workspace_id}`；删除改 `DELETE /v1/workspaces/{workspace_id}`，被拒绝的 409 稳定错误码映射回 `{ok:false, error_code, error}`。
  - `features/settings/services/knowledgeExtractionApi.ts`：读取/保存/清除改调 `GET`/`PUT`/`DELETE /v1/settings/knowledge-extraction`。
- **回写 patch**：用 `dev_workspace.py snapshot` 生成快照分支 `base-workspace/feature_1223`，再用同一套 `_fork_lib.build_archive_set` 从「基线 tag → 快照」生成新的 `dataswarm/patch/dataswarm.patch`（117 个文件、新增 1 个 `dataEngineApi.ts`，无删除）；对象层还原自校验「基线 + 新 patch == 快照基座树」成立，且与旧 patch 的差异只涉及这 4 个文件。写回 patch 后执行 `dev_workspace.py restore --discard`（快照已保存改动）让本地基座与新 patch 一致，`status` 显示无本地改动。真正推送归档 MR 仍需用户明确指定 remote/目标分支后执行 `archive_delta.py`。
- **同步测试**：`tests/unit_tests/dataagent/iframe_workspace.test.mjs` 的 mock 改为 `/v1/workspaces?page_size=500`、POST `/v1/workspaces` 带 `Idempotency-Key` 与 `{workspace}` 信封（`notify_forwarded` 后由 F_46 移除），以及产品 `dataSourceApi.list` 的 `/v1/workspaces/sales/data-sources?page_size=1000` 与 `{items, next_page_token}` 信封；`test_edke_v1_contract.py` 新增「宿主前端源码不含旧地址」检查（基座未恢复时跳过）。

## 拒绝的方案

- **保留旧路由作为兼容 shim 或永久 feature flag。** G1/G2 明确要求最终代码中没有旧 API 兼容面，G2 不能用「新旧并存且新接口能通」判通过；短暂 shim 也必须在退出前删除，所以直接一次性迁移并删除。
- **在 `/v1` 域模块里重写业务逻辑，做成个人版/企业版两套核心。** 设计不变量是企业与个人共用业务核心，只在传输、身份和存储适配器上有差别；域模块只做参数适配，直接调用既有 `engine/` 服务。
- **手写 OpenAPI 或另写一套请求校验。** 两份声明必然漂移；由登记表同时生成校验与文档，并用契约测试和 `--check` 锁住一致性。
- **只给旧地址加 `/v1` 前缀。** 这样语义、字段校验、幂等、分页、工作空间位置都不一致，等于留下设计拒绝的「旧语义新地址」；本轮按设计重排了资源路径、`:动作`、工作空间入路径、未知字段 422、游标分页和写操作幂等。
- **在本轮提前加入 Release / Working Copy 接口或 `release_id` 参数。** 用户明确 Release 特性在 G4 之后再做；先登记半成品路由会让 OpenAPI 与实现一起漂移。因此 Release 相关的错误码已预留登记，但相关接口和 pin 校验不在本轮。
- **为了迁移去改基座 `jiuwenswarm/` 前端页面（走 `dataswarm.patch`）。** G0–G3 阶段因 G0 保护边界及基座 patch 需用户授权，先只改 DataSwarm 仓内源码并把基座前端残留列为遗留；用户随后明确授权「更新基座，然后修改基座前端残留旧接口调用」，已按决策 6 完成基座恢复、宿主前端迁移与 patch 回写。
- **继续让错误响应只靠 message 文本区分。** 改为稳定 `error.code` + `retryable` + 结构化 `details`，并统一脱敏；调用方和测试按 code 断言。

## 验证

### 阶段门记录（G0–G3）

| Gate | 基线/环境 | 执行与证据 | 结果 |
|---|---|---|---|
| G0 | 仓库 DataSwarm，分支 `feature_1223`，HEAD `892fbec`，开工时工作区干净；v1 的 EDKE checkpoint `428731d` 仅在 `feature_1218`，当前分支不含 | `git status` / `git branch` 核对；G0–G3 阶段未改基座 `jiuwenswarm/`、`jiuwenbox/` 与 Agent Core/Runtime/Gateway（用户授权后另按决策 6 更新基座与宿主前端）；G0 基线红名单记录在 `/tmp/edke-g0/baseline-red.txt`（26 failed + 15 errors，共 41 项，含 DuckDB 原生分析、value disambiguation、session workspace isolation 等） | 通过（保护边界遵守） |
| G1 | 同上 | 盘点旧 HTTP 路由形成 `tests/unit_tests/knowledge_engine/v1/legacy_routes.txt`（146 条）；每条旧地址登记 `legacy` 或 `retired`（173 行映射 + 12 条退役）；逐 operation 声明 schema/能力/作用域/错误/分页/幂等/限制；`python scripts/dataswarm/edke_contract.py --check` 通过；契约测试验证无通配路由、每个 operation 能被自身地址按方法找到、OpenAPI 与登记一致 | 通过 |
| G2 | 同上 | 163 个 `/v1` 接口（134 个模板）、10 个域模块；`service/v1` 框架测试覆盖信封、错误脱敏、校验、分页、幂等（同键重放、异请求冲突、处理中、存储异常、不可读记录、读不了的工作空间登记表）、工作空间上下文恢复、HTTP/进程内传输一致；旧入口文件已删除，旧地址按方法匹配得到 `NOT_FOUND`；产品代码 grep 旧地址零命中；SPA/`dwcli`/技能/插件/测试调用方全部迁移 | 通过 |
| G3 | 同上（基座更新为锁定基线 `a006e27ec` + 新 patch 后复跑） | Workspace、数据源、语义、指标、术语、知识、看板、分析、巡检的 `/v1` 域测试全部通过；业务核心未按个人/企业分叉；基座更新前全量回归对照 G0 基线红名单无新增失败；基座更新后 4 项产品测试因锁定基线较旧而变红、1 项依赖版本不匹配，详见「验证」 | 通过（`/v1` 迁移本身无回归；4 项为基座版本差异，需基线升级或补 patch 另行处理） |

### 命令与计数（2026-12-24）

- `python scripts/dataswarm/edke_contract.py --check`：契约文件与接口登记一致。
- `pytest tests/unit_tests/knowledge_engine/v1 -q --no-cov`：568 passed（含 `test_edke_v1_contract.py` 的旧地址零注册、旧地址零调用、OpenAPI 一致性、201 约定、`workspace_id` 回显等）。
- `pytest tests/unit_tests/web/test_metrics_v2_api.py tests/unit_tests/web/test_metrics_v5_explore.py tests/unit_tests/web/test_metric_term_binding.py tests/unit_tests/web/test_ossie_source_inference.py`：64 passed。
- `pytest tests/unit_tests/knowledge_engine/test_engine_process.py tests/unit_tests/knowledge_engine/test_workspace_change_notify.py tests/unit_tests/dataagent/test_document_import_guardrails.py tests/unit_tests/dataagent/test_expanded_analysis_regressions.py` 等相关进程/调用方用例通过；`tests/unit_tests/dataagent/test_specialist_field_context.py` 7/8 通过（另一条为基线红）。
- `pytest tests/unit_tests/cli`、技能脚本单测与设置插件单测通过（`dwcli` 134 项、`metric_query` 20 项等）。
- 前端：`tsc --noEmit` 与 `npm run build` 通过（产物 `dist/` 验证后删除，不入库）；`node --test` 的 `test:engine-api` 15 项、`test:glossary-disambiguation` 6 项通过。
- 基座更新与宿主前端（用户授权追加）：`dev_workspace.py restore` 恢复 5698 个文件，`status` 无本地改动；新 patch `A=40 M=77 D=0`（117 个基座文件），`apply_patch_tree(基线, 新 patch)` 与快照基座树逐文件一致；基座前端 `tsc --noEmit -p tsconfig.json` 退出 0；用 vite SSR 对 `dataEngineApi.ts`/`dataEngineUrl.ts`/`knowledgeExtractionApi.ts` 做冒烟（`toDataApiUrl` 只改 `/v1/`、抽取设置 GET/PUT/DELETE 命中 `/v1/settings/knowledge-extraction`、POST 带 `Idempotency-Key`、错误信封转 `EngineApiError`）；`node --test tests/unit_tests/dataagent/iframe_workspace.test.mjs tests/unit_tests/dataagent/workspace_sessions.test.mjs` 10 项通过；基座源码旧地址 grep 零命中；契约测试 21 项通过。
- 验收脚本：fixture 生成后 `python tests/acceptance/datasource/batch17/verify_gates.py --sources ddl,parquet,csv,json` 输出 `GATE_TOTALS: {"passed": 12, "failed": 0, "blocked": 0, "boundaries": 6}`；默认含 Redis 的选择因本机没有 `redis-server` 按设计 blocked（未安装软件）。`verify_postgres_browsing.py` 依赖 Windows `pg_ctl.exe` 与专用 PostgreSQL 目录，本机 Linux 未执行，仅静态迁移核对。
- 全量单元测试（基座更新前，G0 原始基座）：`pytest tests/unit_tests -q --no-cov -n 6 --dist loadfile -p no:cacheprovider` 结果 `26 failed, 4395 passed, 26 skipped, 15 errors`（175s）；逐条对照 G0 基线红名单（`/tmp/edke-g0/baseline-red.txt`，41 项）无新增失败，`/v1` 相关代码无任何红项。
- 全量单元测试（基座更新为锁定基线后）：`21 failed, 4401 passed, 26 skipped, 14 errors`（155s）。对照 G0 基线红名单：10 项转为通过（`test_guard_layout.py`、`test_analysis_runtime_extension.py`、`test_analysis_worker_extension.py`、`test_dataswarm_gateway_extension.py`、`session_workspace_isolation` 3 项、`test_dataswarm_boot_config.py` 2 项等，均为恢复正确锁定基线后环境差异消失）；4 项原来通过、现在失败（`test_context_offload.py` 2 项、`test_datasource_field_i18n.py` 2 项），原因是这些产品测试期望的基座配置/文案（`jiuwenswarm/resources/config.yaml` 的 `analysis_task:read-results` 保护、locale 的 `dataSource.form`）只存在于此前较新的本地基树，不在 `baseline.json` 锁定的 `a006e27ec` 里；`test_dataswarm_config_panel_items.py` 仍是红项，但从断言失败变成收集期 `ImportError`（锁定基线的 `jiuwenswarm/common/auth/model_catalog.py` 从 `.venv` 里安装的 `agent_gateway` 导入 `list_login_model_entries_bounded`，现有虚拟环境版本没有这个符号，属于基座源码与 Python 依赖版本需同步的问题）。其余 30 项基线红保持原样（DuckDB 原生分析、value disambiguation、nl2sql 资源路径等）。`/v1` 套件与本轮迁移相关用例全部通过。若希望这 4 项也通过，需要把 `baseline.json` 升级到包含这些基座改动的更新上游提交并配套同步 `pyproject.toml`/`uv.lock`（属独立的基线升级改动），或由产品侧评估是否补进 patch。

### 前端构建与 lint

- `cd dataswarm/frontend && npm ci --ignore-scripts`（lockfile 中带了指向基座 `node_modules` 的 link 条目，不加 `--ignore-scripts` 的 `npm ci` 会失败；没有改 lockfile、没有新增依赖）、`npm run build` 通过。
- Python 侧对新增/改动模块运行 `ruff check` 与 `mypy`；`service/v1`、`edke_contract.py`、`engine_client.py`、`review_projection.py` 等新增代码无 ruff/mypy 报错（`bootstrap.py`、`logging_setup.py` 与个别旧测试文件的 lint 问题为存量）。

## 已知遗留

1. **未提交。** 按仓库规范 `feat` 改动需拆成代码→测试→文档三个连续提交，且提交/推送/归档需用户授权；当前所有改动在工作区（删除的旧入口文件保持未暂存删除状态），尚未 `git add`/`git commit`。
2. **基座 patch 已回写，归档 MR 未推送。** 宿主前端旧接口调用已按决策 6 迁移，`dataswarm/patch/dataswarm.patch` 已更新并经还原自校验。推送到远端归档分支、创建 patch MR 需要用户明确指定合入仓/目标分支与推送 remote 后执行 `archive_delta.py`；当前仓库未配置交付 remote，未做任何推送。
3. **Release 及后续阶段。** G4 的 Release / Working Copy 接口、`release_id` 显式传参与 pin、企业 ExecutionGrant、共享存储适配、凭据 Provider、异步 Task 等未实现；部分错误码（`RELEASE_*`、`GRANT_INVALID` 等）已按设计登记但暂无接口使用。存量指标发布批次接口保留在 `/v1/workspaces/{workspace_id}/metrics/releases`（及 `:publish`），把 `/releases` 资源路径留给 G4 的语义 Release。
4. **基座本地树已对齐锁定基线。** 用户授权后已用 `dev_workspace.py restore` 恢复为 `baseline.json` 锁定的 `a006e27ec` 加新 patch（5698 个基座文件）；原先因本地基树来自较新上游基线导致的 `test_guard_layout.py::test_base_code_references_engine_only_in_registered_files` 已转为通过。`test_nl2sql_recall_calls_field_context_after_table_selection` 仍缺 `jiuwenswarm/resources/agent/workspace/skills/nl2sql/scripts/recall_tables.py`（锁定基线本身没有该资源路径），属基线红。
5. **存量引擎缺陷未全部处理。** 在盘点/迁移中观察到但未在 G0–G3 范围内修改的：`read_extraction_config()` 返回明文 `api_key`；`search_tables` 在 SQLite 路径上的行为；`semantic/repository.list_runs` 不带 OFFSET；部分语义错误靠文本匹配识别；`tests/unit_tests/dataagent/test_unified_business_access.py` 存有既有 lint F811；`service/bootstrap.py`、`logging_setup.py` 存在既有 ruff 问题。
6. **验收覆盖缺口。** 批 17 的 Redis 三项门禁因本机无 `redis-server` 未验证；`verify_postgres_browsing.py` 未实际运行；前端构建只验证了 `tsc`/`vite build` 与纯逻辑 `node --test`，没有启动真实浏览器对本机引擎做端到端点击验证。
7. **历史文档中的旧地址。** `docs/bugfix/B_04`、`B_05`、`docs/features/F_05`、`F_15`、`docs/DataSwarmRecommendedTopics.md`、`docs/DataSwarm推荐选题.md`、`F_09` 范围清单等历史记录仍提到旧路径或已删除文件；已给 `F_15`、`F_05` 追加「后续」说明，其余属于历史归档或非契约材料，保持原样不改写历史（B_* 为故障档案，只增不删）。
