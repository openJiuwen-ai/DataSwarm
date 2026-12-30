# 工作空间与数据源多源

## 元信息

| 项 | 值 |
|---|---|
| 类型 | spec |
| 关联模块 | `dataswarm/knowledge/engine/{workspace,datasource}`、`semantic/{source_changes,impact,associations,side_effects}.py`、`jobs.py` |
| 最近一次修订日期 | 2026-12-25 |
| 关联 feature | [F_03](../features/F_03_standalone-dwcli.md)、[F_10](../features/F_10_analysis-worker-extension.md)、[F_11](../features/F_11_analysis-host-dialogue.md)、[F_12](../features/F_12_graph-settings-extension.md)、[F_13](../features/F_13_backend-system-extensions.md)、[F_14](../features/F_14_settings-plugin-pages.md)、[F_15](../features/F_15_iframe-pages-extension.md)、[F_37](../features/F_37_credential-provider-and-rotation.md)、[F_38](../features/F_38_physical-source-compatibility-and-release-invalidation.md) |

## 范围 / 边界

分析插件沿用主管会话从可信元数据绑定的数据空间。子任务动作与结果确认经内部会话接口校验实例令牌、空间、会话、分析归属与任务分配记录。SubAgent 的工作目录不决定数据访问范围。宿主对话与知识生产分开。知识服务继续执行文档抽取和数据库知识派生、深化所需的模型调用，不执行分析 Agent 的多轮推理。

本规约管：数据源身份（`source_id`）、接入/删除/改址生命周期、工作空间归属校验、源级变更事件与影响传播、异步副作用任务、影响矩阵。

本规约不管：SQL 执行与只读（S03）、语义发布资格细节（S05，但共享同一变更传播事务）、元库表结构（S11）。

### 实例设置页面与 API

向量模型和知识图谱插件在应用设置中发布各自的页面资源。浏览器打开页面后直接读取知识服务的配置，测试和保存不经过宿主代理。知识服务不再提供两个设置页面。插件从部署配置注入 API 地址，远端使用浏览器可达的 HTTPS 公共地址。页面升级随插件 ZIP 交付。

管理接口先于工作空间分发处理，保留 Host、本机回环或配置的 HTTPS 公共地址校验。仅这两组接口单独兼容宿主沙箱的 Origin 为 null，JSON POST 预检只允许 Content-Type。当前无管理令牌和用户身份校验，其他沙箱也可产生 null 来源。只在受控环境开放，能访问接口的客户端可能修改实例级配置。内部分析接口的认证保持独立。

### 业务 iframe 页面托管

6 个业务 SPA 页面（数据资产、数据接入、指标语义、业务术语、业务知识、本体工作台）的前端源码位于 `dataswarm/frontend/`，并与知识引擎服务同源托管：知识服务提供 `GET /embed` 与 `/data-management`、`/data-source`、`/dataagent/*` 等 SPA 路由（返回产品前端 `index.html`）和发布产物静态资产（`/assets/*` 等）；dist 目录可用 `DATASWARM_FRONTEND_DIST` 指定，默认读取包内 `dataswarm/frontend/dist`。页面与 `/v1/*` 同源，不需要跨域；与宿主 `app_web` 不同 origin，满足宿主 `Iframe` 来源隔离。系统插件 `dataswarm.iframe.pages` 只贡献菜单、`Iframe` URL 和工作空间切换，不携带前端构建产物、不启动独立服务。DataSwarm 宿主使用已有的工作空间 store，通过知识服务 `GET /v1/workspaces` 列出、`POST /v1/workspaces` 新建工作空间。接口契约见 S17。宿主跨源访问需允许宿主来源，非默认部署的 `VITE_DATASWARM_ENGINE_URL` 应指向同一知识服务。iframe URL 使用浏览器可达的 `DATASWARM_ENGINE_PUBLIC_URL`（未设置时回落 `DATASWARM_ENGINE_URL`），默认 `http://127.0.0.1:30003`。见 [F15](../features/F_15_iframe-pages-extension.md)。

### 智能体的工作空间提示

`dataswarm.workspace.prompt` 插件在 `rail.register` 事件里为主管加一个 Rail。每次模型调用前，Rail 按会话记录的工作空间写入提示段 `datasource.workspace`，说明空间名称、`dw_db` 和 `workspace_id` 的用法；通用子 Agent 使用主会话的空间。会话没有工作空间或空间无法解析时不写提示段。见 [F17](../features/F_17_workspace-plugins.md)。

### 向量模型管理接口

知识服务通过 `GET /v1/settings/embedding` 脱敏读取，通过 `PUT /v1/settings/embedding` 保存，`POST /v1/settings/embedding:test` 只探测连接。配置含版本，启用前验证，密钥加密保存。

### 图谱管理接口

图谱连接对实例内全部工作空间生效。

- `GET /v1/settings/graph` 返回 `enabled/uri/username/database/password_set/revision`，密码及凭据密文均不回显。
- `PUT /v1/settings/graph` 按 `revision` 保存，`POST /v1/settings/graph:test` 只测试草稿，不持久化。
- 禁止访问、版本冲突、连接失败分别返回 403、409、422。新连接读取新版本，在途任务沿用自己的连接。

## 不变量

1. 数据源接入后即属于一个工作空间；同一工作空间**不能重复接入同一物理数据库**。删除源即解除归属，没有默认业务源或"已接入但未绑定"状态。
2. 业务接口**显式传 `source_id`**；服务端验证工作空间归属后解析内部连接。即使只有一个候选源，提交执行请求也不能省略 `source_id`。知识派生同样先校验工作空间，再按 `source_id` 校验归属、启用状态和连接一致性；不要求或回退工作空间的旧 `business_db_ref` 默认绑定。
3. 一次分析可以有多个源的任务，每项 SQL 执行只访问其任务指定的一个源；跨源结果可在分析层计算，**不生成联邦 SQL**。
4. 用户未指定源时，Agent 先查看空间内源目录，按结构和业务语义选源；多个源都合理且答案会随选源变化时先向用户澄清。
5. 父侧计算可组合多个源分别取得的有效证据，记录每份输入的证据与源身份；任一输入失效，计算结果随之失效。公共取数任务和 SQL 仍单源。
6. **已删除的 `source_id` 永不重用**；保留轻量墓碑以拒绝同 ID 再接入，并区分历史快照、证据和图节点。
7. 本次不迁移存量默认源、YAML `default_db` 或未绑定源；属非兼容变更，清理需按交付授权执行。
8. 源删除在同一元库事务内依次完成：归档该源语义快照 → 合成并持久化源级 `ChangeEvent` → 按资产类型传播影响 → 受影响指标绑定置 `failed` 并记 alert → 撤销 Verified SQL 复用资格 → 给知识/术语物理关联打失效标记 → 删除源注册行并留身份墓碑 → 写入待清理异步副作用任务。事务提交后新访问立即因源身份不可用被拒绝。
9. 事件保留审计；**同步影响和异步任务均完成后才标 `resolved`**。
10. `dw_semantic_side_effect_tasks` 采用 SQLite/MySQL 两份 DDL，记录 `event_id`、副作用目标、状态、重试计数；删除源时向量索引和图投影明确列为异步清理目标，任务可重试。
11. 每次生命周期操作分配 `operation_id`；同一次操作重试幂等，删除并重接后的新删除产生新事件；副作用任务以 `event_id` 与目标组合去重。
12. 删源操作在 `dw_semantic_runs` 保留 `trigger_type=source_delete` 的运行记录，`run_id` 与 `operation_id` 对应；元库内任一同步影响步骤失败则**回滚整个事务，源保持可用**。
13. 删源接口在元库事务提交后即可返回成功，给出 `event_id` 与副作用任务状态；异步失败不回滚删源。采集/知识派生/自动任务在最终发布前检查源身份与操作代际，过期任务不得重新发布已归档内容。
14. 异步清理期间，召回路径按元库有效源、代际及关联过滤，**不能返回失效内容**。已提交到业务库执行的 SQL 由现有运行时兜底；事务提交后不得发起新的该源 SQL。
15. 源地址改变时，在一个元库事务内使旧物理绑定及关联失效、更新连接配置；**编辑路径不入队独立的旧索引清理任务**。新代际首次向量对账替换旧文档；图的新代际发布先构建并验证投影再切换当前，随后清理旧代际节点。单纯凭据轮换不触发影响传播。
16. 数据源登记表新增 `credential_ref`（企业 Secret 引用，个人为空）与 `credential_version`（凭据轮换版本）。`credential_ref` 不能与内联敏感字段同时登记（`CREDENTIAL_REF_CONFLICT`）；secret 字段变化只递增 `credential_version`，不改变 `config_version`/`binding_generation`。凭据通过 Provider 解析并传入连接池版本键，轮换后新池启用、旧池排空，Provider 不可用时 fail-closed。
17. 源删除/改址以及采集确认的表列删除或类型不兼容事件，按本地 refs 在元数据事务内将引用该对象的各版本 Binding 置为 `unbound`，不动 active 或版本内容；暂时不可达不触发失效。
16. 同一资产依赖多个源时，保留所有原始关联，只让被删源的关联退出当前使用；重新接入同一物理库**不会自动复活旧资产**。
17. 分析流程里访问数据库的动作（执行 SQL、探查表结构、按指标取数、确认空结果）必须带数据源编号，以**动作上声明的 `source_id`** 为准，登记结果与编译请求全链路透传。不访问数据库的动作不强制要求；计算和复用结果没带编号时，取输入证据所属的数据源。中间结构缺少这个字段时，不得把「缺少编号」判成「未授权」。
18. 表名的规范形式是最后一段：`表`、`库.表`、`目录.库.表` 指向同一张表。临时授权范围、探查接口和表定位都按最后一段或后两段比较；库名与连接声明的库不一致时仍然拒绝。

## CLI 公共上下文

`GET /v1/workspaces/{workspace_id}:context` 返回指定空间的 `workspace_id`、`sources`、
`source_count`、`metadata` 和脱敏 `summary`；`GET /v1/workspaces:current` 返回调用方当前
生效空间的同一份内容（`include_sources=false` 时省略 `sources/source_count/summary`）。`metadata` 为 `{type, database, dialect}`，
`sources` 每项为 `{source_id, type, dialect, database}`。源目录读取失败必须返回错误，
不能把不可读伪装成没有源。缺少/无效空间沿用工作空间错误协议。

上下文由服务端解析，不依赖客户端所在机器的配置或元库。响应不含原始业务/元库 URI、
配置路径、凭据或默认业务源；业务执行仍要求显式 `source_id`。独立客户端见 S12 与 F03。

## 接口契约

- 请求入口通过 `workspace_context.set_current` 解析并校验工作空间一次；作用域内的 `current_workspace` 及同空间 `metadata_db_ref` 复用该结果，不在每次元库访问时重读登记表或校验所有空间。嵌套作用域退出后恢复外层结果，下一个作用域重新解析；显式 `resolve`、空间列表与配置写入后的读取仍即时校验。未知空间、重复元库和跨空间引用仍拒绝，源代际及快照有效性检查不缓存。空间列表汇总各空间的源摘要时，基于同一次解析得到的 `metadata_db_ref` 直接读取各空间登记表，不再对每个空间重新解析和校验全部元库引用。
- `datasource/access.py`：`resolve_source(source_id)` 归属校验与连接解析；`read` 只读执行。
- `service/v1/domains/workspaces.py`（`_notify`）：创建或切换工作空间的请求（`POST /v1/workspaces`、`POST /v1/workspaces/{workspace_id}:select`）带 `session_id` 时，在后台经 `knowledge/service/gateway_notify.py` 向本机 Gateway 的 `/internal/struct-change/notify` 发送 `workspace.changed`（`kind=workspace_change`，含工作空间 ID、动作和名称），Gateway 转成该会话连接上的 `chat.struct_change` 事件。请求带每实例内部令牌；Gateway 地址取 `GATEWAY_URL`，否则取 `WEB_PORT` / `JIUWENSWARM_WEB_PORT`，都没有时不发送。推送结果不影响接口响应。
- 页面直连引擎（F05）：数据域接口由页面直接请求知识引擎，web 入口不转发。引擎地址默认是「与页面同一台主机、端口 30003」，构建变量 `VITE_DATASWARM_ENGINE_URL` 可覆盖。引擎默认允许所有页面来源跨域访问，需要限制时用环境变量 `DATASWARM_ENGINE_CORS_ORIGINS` 指定名单；监听地址默认是本机，环境变量 `DATASWARM_ENGINE_HOST` 可以改成其他地址。接口没有登录校验，引擎对外开放之前要先补上身份校验。
- `semantic/source_changes.py`：删源/改址的源级事件、旧快照归档、指标/知识/术语/Verified SQL 失效及源状态写入同一元库事务。
- `semantic/impact.py`：表列事件事务内传播旧物理影响。
- `semantic/associations.py`：保存带源代际的原始物理关联及逐条失效事件；知识和术语当前视图只投影有效关联。
- `semantic/side_effects.py`：向量/图清理任务，由 `jobs.py` 按工作空间调度、失败持久重试，全部完成后事件才 `resolved`。
- `semantic/repository.py`：当前源/代际检查保护快照与维值读侧，采集最终发布在写事务中再次校验代际。
- `semantic/vector_store.py`：以源代际和快照过滤旧索引。
- `knowledge/lifecycle.py`：知识派生在最终写入前重新核验源代际。

## 数据结构 / 状态机

- 源状态：注册 → 绑定工作空间 → 删除（墓碑）/ 改址（新代际）。
- 变更事件：`dw_semantic_change_events`（`event_id`、`operation_id`、`run_id`、`trigger_type`、状态 `pending → resolved`）。
- 副作用任务：`dw_semantic_side_effect_tasks`（`event_id` + 目标组合幂等、重试计数）。
- 影响矩阵：

| 资产 | 同步事务及读侧动作 | 异步动作 |
|---|---|---|
| 语义快照、表列画像、关联路径 | 归档相关快照；不再提供当前结构与召回 | 清理该源向量及图投影 |
| 指标物理绑定 | 所有受影响修订的绑定置 `failed`，记录原因与 alert | 无 |
| 指标定义、发布版本 | 历史不变；`compile_only` 与查询执行均检查所选指标及依赖闭包，任一绑定失败即拒绝并指出指标/绑定/原因 | 无 |
| Verified SQL | 标 `revoked` 并从复用读侧排除，保留确认历史 | 无 |
| 术语及表列关联 | 保留术语定义；物理关联标失效，字段消歧跳过 | 按需清理关联图投影 |
| `rule`/`mapping`/`example` 知识 | 统一记录失效关联；读侧仅用仍有效的源和物理目标 | 按需清理召回索引 |
| `metric` 知识候选 | 保留说明；指向的指标绑定失败时不作为可计算指标提供 | 按需清理召回索引 |
| 仪表板卡片、维度 | 不纳入删源事务；读取/刷新时因失效源/指标停止相关动态计算 | 无 |
| 分析证据、计算产物、报告 | 不改存量记录；在途分析停止被删源 SQL，交付前重新核验源及证据 | 无 |

## 与其它 spec 的关系

- 上游：S11 定义元库表与双方言 DDL。
- 下游：S03 执行时校验 `source_id`；S05 发布资格与影响传播共享同一事务；S07 召回按有效源/代际过滤。
- 关联：S04 父侧跨源计算记录每份输入的源身份。

## 2026-12-30 Release v2 绑定补充

Release 内容不属于 Workspace。Workspace 只保存 Release 安装记录、Binding 主状态和物理 refs 索引。同一 `release_id` 可以在多个 Workspace 独立绑定。数据源删除、改址、确认的引用表列删除或不兼容类型变化只更新命中的 Binding；Binding 更新失败必须登记持久化重试任务，不静默丢失。周期性物理对账保持默认关闭，物理变化发现继续复用现有登记、手动采集、查询反馈和可选每日采集机制。
