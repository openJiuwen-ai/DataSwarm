# 消费读切 Release 第三片：分析链固定版本与 metrics:recall（G5 第三批）

## 元信息

| 项 | 值 |
|---|---|
| 日期 | 2026-12-25 |
| 范围 | `dataswarm/knowledge/engine/release/context.py`（新增）、`metrics/release_view.py`、`metrics/store/*`、`metrics/service.py`、`glossary/{release_view,db,recall}.py`、`knowledge/{store,expansion}.py`、`semantic/{associations,eligibility,repository,workbench_store}.py`、`analysis/{fetch_service,runtime_api,session_runtime,graph_expand}.py`、`service/analysis_session.py`、`service/v1/domains/metrics.py`、`knowledge/client/analysis_client.py`、`upstream_patches/shell_env.py`、`packages/dwcli/src/dwcli/main.py`、契约产物与测试 |
| 测试基线 | `pytest tests/unit_tests/knowledge_engine` 790 项通过（v1 608）；`tests/unit_tests/web/test_analysis_release_pin.py` 6 项通过；`tests/unit_tests/dwcli` 150 项通过；`tests/unit_tests/common/test_shell_env_patch.py` 9 项通过；`tests/unit_tests/skills` 42 项通过；契约 `--check` 一致 |
| Refs | 设计 `docs/企业版v2/OntoNexus/05-DataSwarm适配与语义版本消费.md`、`02-EDKE接口与执行上下文.md` §3.2；spec [S19](../specs/S_19_session-pin-and-request-context.md)、[S02](../specs/S_02_analysis-runtime-and-task-orchestration.md)、[S18](../specs/S_18_ontology-release-model.md)；前置 [F_33](F_33_glossary-consumption-read-release.md)、[F_34](F_34_semantic-metrics-consumption-read-release.md) |

## 背景

G5 第三批把分析链从「进程内直读四域活表」切到「按分析实例固定的 Release 读取」：分析账本创建时写入 `release_id`，每个动作在固定版本上下文里运行，召回/规划/校验/执行/证据读取经各域元数据入口透明切到 Release 内容；`metrics:recall` 同批切到 `release="required"`；宿主会话 `begin` 创建产品会话，shell 环境按会话绑定向子进程注入 `DATASWARM_RELEASE_ID`。

## 决策

1. **固定版本经 ContextVar 上下文传播（`release/context.py`）。** 与 `workspace_context` 同模式：每个动作边界 `pinned(release_id)` 校验 Release 属于当前工作空间且 active 后把 `(workspace_id, release_id)` 放入当前上下文，退出时复位；不跨请求或线程池共享。动作缺少 workspace 上下文（只出现在脱离引擎环境的单元测试）时固定为空，不阻断原有活表路径。
2. **分析实例的 pin 规则。** `fetch_service.start` 写 `release_id` 到账本：有 `session_id` 且会话已绑定 → 拷贝会话 pin；未绑定 open 会话 → 按 active Release 一次性补绑并拷贝（无 active 则留空）；无会话任务 → 创建时选定 active 一次；会话已关闭拒绝。工作空间没有发布过任何 Release 时 `release_id` 为空，分析保持 Working Copy 活读——对应「没有 Release 不影响 agent 使用」，也避免把个人版首次发布前流程挡死。已固定的分析不受后续 active 切换影响；Release 失效后动作在数据面之前拒绝，不静默迁移。
3. **透明读取切面，不复制召回/资格逻辑。** 固定上下文中，`metrics/store`（定义、修订、published 推导、绑定、概念映射、已验证 SQL、生效发布批次）、`glossary/db` 与 `glossary/recall.resolve`、`knowledge/store`（资产列表/详情）、`semantic/workbench_store.records`、`semantic/associations`、`semantic/eligibility`、`semantic/repository.list_join_status` 直接读 Release 内容（或把 Release 行换算成既有模型）；上层 `analysis/service|recall|context_pack|graph_expand|checks|execute|fetch_service|evidence` 的调用点不改。`metrics.store.get_active_release` 在固定上下文返回由内容里 published 修订合成的批次（`release_id` 为 ontology Release 号），既有 `metrics/service.compile_only/query`、`_verify_compile_record` 与查询日志的追溯身份随之统一。`metrics.service._resolve_release` 在固定模式拒绝 `spec.release` 指定的其他批次。
4. **物理活读 + 语义固定（延续 F_34 混合口径）。** 快照表列/join 边、字段画像、维值字典、数据源启用状态与授权仍针对当前真实源；Release 内容提供术语、指标定义/修订/绑定/映射/已验证 SQL、知识资产、工作台记录、物理关联与 join 人工确认。外部图投影与术语向量索引跟随 Working Copy，固定版本模式下跳过/降级（`glossary.release_view.resolve` 返回 `degraded` 与 warnings），版本内索引属 G7。
5. **`metrics:recall` 同批切换。** 接口声明 `release="required"`、新增必填查询参数 `release_id`，处理函数进入固定上下文后复用原召回/资格链（读 Release 指标与术语）；响应回显 `release_id`；dwcli `metric-v2 recall` 加入 `resolve_release` 与 `release_id` 查询参数。
6. **宿主会话与 shell 环境接线。** `analysis_session._handle("begin")` 在知识引擎内创建产品会话（已有则复用），按工作空间 active Release 绑定（无 active 创建未绑定会话）；`AnalysisSession.invoke` 在 `run()` 开头按账本 pin 进入固定上下文，覆盖 start 后的公共召回、dispatch 后准备与 finish 的报告刷新/准备；`worker-step` 等宿主操作在 `analysis_session.handle` 外层同样进入 pin。`AnalysisClient.session_release` 走回环 `GET /v1/workspaces/{ws}/sessions/{sid}` 读会话绑定，`shell_env` 补丁据此注入 `DATASWARM_RELEASE_ID`（显式 env 优先，读不到不注入）。
7. **模型不能选择版本。** `start` 动作不接受请求体里的 `release_id`，pin 只能来自会话绑定或服务端选定的 active；模型的 `analysis_task` 工具无法切版本。

## 拒绝的方案

- **把 `release_id` 穿进分析链每个函数签名。** 召回、校验、执行、证据等几十个调用点都要改签名与测试打桩；ContextVar 与既有 `workspace_context` 同一边界模型（动作入口设置、退出复位），且 worker/恢复/后台刷新自动覆盖。
- **没有 Release 就拒绝分析。** 与用户拍板「没有 Release 不影响 agent 使用，只影响知识引擎的使用」冲突，也拦死个人版首次发布前的完整流程；改为空 pin 走活表，一旦有 Release 就固定并强制。
- **为分析另写一套 Release 版召回/资格实现。** 会与 `semantic_link`、`semantic/eligibility`、`knowledge/selection` 分叉；透明切入口让同一套逻辑对 Release 行与活表行行为一致。
- **固定版本也读外部图投影/FAISS 向量索引。** 这些投影跟随 Working Copy 写，跨版本复用会把其他版本的对象混进当前分析；按版本隔离前宁可跳过或降级（G7 交付版本内索引）。
- **shell_env 直接读元库的会话绑定表。** AgentServer 与知识引擎分属进程，元库引用/连接归引擎；走引擎回环会话接口，失败静默不注入，避免 shell 命令因引擎不可用而失败。
- **`metrics:recall` 继续读活表。** 召回结果直接驱动后续“选定指标”，读活表会让固定会话看到发布后新增的指标口径；与 query/explore/context 同一批切到 Release 更一致。

## 验证

- `pytest tests/unit_tests/web/test_analysis_release_pin.py -q`（6 项）：宿主 `begin` 绑定 active Release；宿主 `invoke start` 响应含 pin 与从 Release 读出的上下文；会话绑定/未绑定补绑/无会话选定 active；无 Release 时 pin 为空且照常读活表；旧会话固定旧版本不被新 active 影响、Release 失效后旧分析拒绝；固定版本下指标编译/语义上下文/候选召回归属 Release 内容而非归档后的活表。
- `pytest tests/unit_tests/knowledge_engine/v1/test_edke_v1_metrics.py -q`：`metrics:recall` 要求 `release_id`（缺参 422、未知 404），只召回固定版本里的已发布指标，不混入活表新增指标。
- `pytest tests/unit_tests/knowledge_engine/v1/test_edke_v1_analysis.py -q`：新增客户端读取产品会话 Release 的 HTTP 形态测试。
- `pytest tests/unit_tests/common/test_shell_env_patch.py -q`：会话绑定 Release 时注入 `DATASWARM_RELEASE_ID`，未绑定不注入。
- `pytest tests/unit_tests/dwcli/test_dwcli.py -q`：recall 经解析链带 `release_id`。
- 契约产物重导出 `--check` 一致（`metrics:recall` 新增必填 `release_id` 与 `x-release: required`）。
- ruff/mypy：新增模块与新增行零告警。

## 已知遗留（后续批次）

1. **版本内派生索引**：图投影、术语向量、schema/value 向量与知识 embedding 在固定版本下要么跳过要么沿用按文档哈希校验的缓存；版本隔离索引与缺失降级属 G7 存储适配。
2. **物理源对账触发 Release invalid**：本批只消费 invalid 状态并拒绝；按源变化自动对账标 invalid 的调度在 G6/G8 接线。
3. **能力分离验证**：已由 [F_36](F_36_capability-separation-readonly-consumer.md) 承接完成。
4. **前端/技能工具的显式 release**：前端四组页面保持编辑面；dwcli 与 shell 注入已覆盖；其他技能若直接调用引擎 HTTP 需要后续统一到 `dwcli` 或显式传 `release_id`。
