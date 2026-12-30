# 语义版本页与工作台发布入口（版本图复用）

## 元信息

| 项 | 值 |
|---|---|
| 日期 | 2026-12-28 |
| 范围 | `dataswarm/knowledge/engine/semantic/release_graph.py`（新增）、`engine/metrics/release_view.py`、`engine/release/archive.py`、`engine/tasks/service.py`、`knowledge/service/{artifact_download.py（新增）,__main__.py}`、`service/v1/domains/{releases,tasks}.py`、`dataswarm/frontend/src/features/release/`（新增）、`frontend/src/features/semanticBrowser/{WorkbenchApp.tsx,workbenchModel.ts,PublishDialog.tsx（新增）}`、`frontend/src/{EmbedApp.tsx,utils/{engineApi.ts,dataEngineUrl.ts}}`、`dataswarm/extension/iframe_pages/entry.py`、契约产物与测试 |
| 测试基线 | 版本图 8 项（口径纪律 6 + 正路径回归：映射命中表按非幽灵条目 + 整表绑定术语派生实体回归）；导入导出任务 12 项（含下载通道）；v1 契约/发布域 42 项；`edke_contract.py --check` 一致；metric-demo 实空间活图/版本图 1:1 对比（公共节点 kind 零不一致、边集合一致）。前端：`tsc --noEmit` 0 错、`vite build` 通过、`node --test` releaseModel 7 / workbenchModel 3 / engineApi 15 / glossary 6。守护：前端边界 + 引擎进程 25、插件切换器 5；`ruff`/`mypy` 改动文件零新增告警（`entry.py` 的 `openjiuwen` stub 告警为存量） |
| Refs | 设计讨论与拍板记录（Q1–Q15）见本机探索资料 `docs/企业版v2/OntoNexus/tmp/release-page-mockup.html`；spec [S17](../specs/S_17_edke-v1-api.md)、[S18](../specs/S_18_ontology-release-model.md)；前置 [F_31](F_31_ontology-release-model.md)、[F_35](F_35_analysis-chain-release-pin.md)、[F_41](F_41_release-import-export-async-tasks.md) |

## 背景

G4–G10 之后 Release 有了完整的后端模型（不可变快照、幂等发布、8 状态导入任务机、24h 制品与 5 分钟下载凭证），但没有产品 UI：发布只能靠 `dwcli`，版本内容只能靠接口逐个读取。个人版需要把「发布 → 查看 → 导出/导入」变成页面操作。

设计经多轮推演收敛为：发布入口唯一在本体工作台工具栏（发布是建模动作的收口）；Release 单独一页（第 7 页）纯浏览，版本图复用本体工作台已有的渲染组件（不重做一套监视 UI）；导入导出任务留在 Release 页；企业版整页关（G11+ 走 OntoNexus 控制面）。

## 决策

1. **版本图口径纪律（后端装配 `release_graph.py`）**。`GET /v1/.../releases/{release_id}/graph` 返回 WorkbenchData 同形视图，供前端直接复用工作台渲染组件：业务节点和边严格来自该 Release 的内容分节（术语 active 过滤、指标 published 修订、知识 rule/mapping/example、手动关系 `editable:False`），禁止活表兜底——发布之后新增的资产不出现在旧版本图里；物理底座读当前发布快照（引用判定铁律：只看当前发布快照，F_35 同款物理活读语义），只返回被引用到的表，表级引用缺失以 `missing` 幽灵条目断端可视化；实体映射按当前快照算 `current/unbound/stale`；join 人工确认状态取 Release 的 `semantic_join_status` 覆盖层；领域视图读当前工作空间（只作布局定位来源，不作为内容）。模块放 `engine/semantic/` 同包：`browser._catalog/_node`、`workbench._physical/_mapping_valid/_asset_details`、`workbench_store._decode`、`repository._apply_join_status_overlay` 是合法的同包私有访问（避免 e116b55 跨包私有访问先例）；metrics/glossary 的 release_view 走公共函数（`terms()` 既有、`bundle()` 本次补公共包装）。
2. **发布入口唯一在工作台（Q10 拍板）**。工具栏新增 `[生效版本 rel_xxx…]` `[↑N 未发布变更]` `[发布新版本]` `[查看 Release→]`：N 是 Working Copy 与生效版本的各分节行数净差（`netDiff`）；`dirty`（未保存建模修改）时发布按钮禁用。发布对话框 = 干跑 `working-copy:validate`（无副作用）→ 展示工作台已发布知识统计预览、口径声明（「只含已发布口径；待完善徽标节点不进本版本」）与 issues 文字列表 → 确认后幂等 `releases:publish` → toast + `openSemanticPage` 跳转 Release 页并带新版本 id。
3. **Release 页纯浏览（`page=releases`，`/dataagent/releases?release=`）**。版本列表行=切换器（active 徽标、invalid 红条+原因）；选中版本信息条（编号/大小/时间/发布人/来源导入溯源/版本图知识统计）；图预览复用 `WorkbenchGraph`（`businessGraph`/`physicalLayer`/`graphPositions` 纯展示复用，连线与布局回调传 no-op）；`invalid` 版本仍渲染（断端可读，诊断用途）；导出/导入操作放在详情标题旁。无发布按钮、无回滚按钮（「无回滚按钮」后由 [F_43](F_43_manual-release-activation-and-task-release-tag.md) 撤销：版本信息条上提供「设为生效版本」，导入完成的提示同步改为指向该按钮）。
4. **导入上传的 manifest 确认**。`tasks/{task_id}:upload` 响应新增 `package_manifest` 字段：`archive.read_manifest` best-effort 解析包内 `manifest.json`（无 issues 时），导入卡片在 finalize 前展示来源版本/打包时间/包格式，用户确认「这是哪个版本导出的包」后再 finalize；结构不可读时为 null，严格校验仍在 finalize。
5. **制品受控下载通道（非 `/v1`）**。`/v1` http 层只出 JSON 信封，ZIP 字节直写走专用路径 `GET /download/artifacts/{artifact_id}?token=...`（`artifact_download.py`，在 `__main__._dispatch` 与 frontend_pages 同款分支机制）：GET-only、HMAC 短期凭证即鉴权（复用 `verify_artifact_download` 的 token+有效期+sha256 校验）、错误映射 403/404/405/410、`attachment` + `no-store`，不暴露对象存储地址。前端 `dataEngineUrl` 的 API 前缀加 `/download/`；下载按钮在凭证到期时置灰并提示重新导出。
6. **前端基建最小扩展**。`engineRequest` 支持 `Uint8Array` 二进制请求体（Content-Type 由调用方显式指定，如 `application/zip`）；`pollTask` 固定间隔查询任务权威状态直到终态，超时抛错不无限等待。
7. **版本图与活图装配对齐（用户实空间反馈修正，2026-12-28）**。初版装配漏了活图的三条规则导致「不能 1:1 复现」：整表绑定的术语按工作台同款 `_table_entity` 派生为实体（结构读当前快照、`mapping_status: current`）——漏了会把实体错显成术语；无可见绑定（来源无快照或校验失败）的指标不进图（活图同款过滤）；指标绑定命中当前映射实体的表/列时画「关联实体数据」解释性投影（指标→实体，1:1 复现活图业务边集合）。节点信息框复用 `GraphNodeInfo`（含「在目录中查看」经 `openSemanticPage` 跳回工作台并定位）；跳转目标在当前草稿已删除时（历史版本快照独有条目），工作台不静默换成目录第一项，按 `resolveInitialSelection` 置空选中并显示「链接定位的知识不在当前草稿中」说明。metric-demo 实空间对比验证：公共节点 kind 零不一致、边集合一致，仅剩设计内口径差（候选知识资产不进版本图）。

## 拒绝的方案

- **Release 页闭环发布（双入口）**。发布切 active 影响所有新会话，入口唯一避免口径混乱；工作台是建模的单一入口，发布对话框只在工作台（Q1–Q3 拍板）。
- **版本图「还原到发布时布局」模式**。Release 包里没有物理底座，底座永远读当前快照，还原承诺不了真相；对比布局（当前领域视图定位 + 当前底座）唯一（Q3 拍板砍掉还原模式）。
- **Release 页重新做一套全知识监视 UI**。与本体工作台能力重复、维护两套；复用渲染组件 + 口径纪律（内容读 Release 分节）达成同样的浏览，这是本特性的核心做法。
- **版本图不画物理底座**。工作空间有当前物理底座可直接拼装；只画被引用的表与幽灵断端才是「该版本消费语义」的如实表达（讨论中修正了最初「不能画底座」的判断）。
- **分享深链给同事/贴工单**。企业 Release 与 workspace 绑定、不跨用户共享；深链降级为页面内跳转机制（`?release=` 参数 + `pushState`），不承担分享承诺（Q8 拍板）。
- **candidate 知识节点进版本图**。发布只收已发布口径（glossary authority 发布的术语、published 修订指标、已发布 rule/mapping/example）；材料抽取的 term 类候选不进工作台图也不进版本图（口径声明写明）。
- **结构化 issues 高亮（在图上标记问题节点）**。一期 issues 用文字列表呈现于发布对话框与版本条；图上高亮后置（Q15 拍板）。

## 验证

- 后端：`uv run pytest tests/unit_tests/knowledge_engine/v1/test_edke_v1_release_graph.py -q`（8 项：404 未知版本、活表兜底守护、deprecated 过滤、幽灵表+stale 映射、invalid 版本仍可读、views/digest 元数据、正路径回归、整表绑定术语派生实体）；`test_release_import_export_tasks.py -q`（12 项，含新增下载通道：正确凭证下载到完整 ZIP 字节、坏凭证 403、非 GET 405）；`test_edke_v1_contract.py` + `test_edke_v1_releases.py`（43 项，含 deprecated 术语不进发布口径，B_09）；`python scripts/dataswarm/edke_contract.py` 重导出 OpenAPI 与映射表。
- 前端：`npm run build`（`tsc --noEmit` 0 错 + `vite build` 通过）；`npm run test:release-model`（7 项：短码/字节数/分节差/净差/到期判断/四组计数/短时间戳）；`npm run test:workbench-model`（3 项：深链命中定位、缺失置空并标记、无 focus 保持首项惯例）；`npm run test:engine-api`（15 项回归，覆盖二进制请求体分支）；`npm run test:glossary-disambiguation`（6 项）。
- 守护与配套：`uv run pytest tests/unit_tests/dataagent/test_frontend_boundary.py tests/unit_tests/knowledge_engine/test_engine_process.py -q`（25 项，含 `__main__` 分发对下载通道的真实处理器集成）；`test_workspace_switcher.py -q`（5 项，7 页菜单渲染）。

## 已知遗留

1. **企业版整页关**：`releases` 页菜单与工作台发布入口在企业形态需按能力禁用，随 G11 OntoNexus 控制面接入（当前个人形态全量开放）。
2. **幽灵表与失效版本的图上样式**：幽灵表条目以 `✕` 标签空列节点呈现（复用表节点组件不改共享渲染层）；如需专门的 missing 视觉样式，后续给 `WorkbenchGraph` 的表节点加样式类。
3. **上传/轮询无字节级进度**：导入卡片显示阶段文案与任务状态轮询（2 分钟超时后提示刷新查看），不做字节级上传进度条。
4. **「关联实体数据」边与绑定可见性过滤的单测**：派生实体已有单测（`test_release_graph_derives_table_bound_term_as_entity`）；指标绑定触发 context 边的路径目前由 metric-demo 实空间对比验证，指标 bundle 播种的单测随需要补齐。
5. **发布口径分组计数的口径差（已修复）**：2026-12-29 起详情按所选版本的完整业务图统计；分节行数只用于未发布变更比较，见 [B_12](../bugfix/B_12_release-catalog-counts-and-navigation.md)。
6. **physical_associations 孤儿绑定**：资产软删除后绑定行残留仍计入发布口径（glossary 删除路径不清绑定行）；见 B_09 已知遗留。