# 清空生效版本与无绑定的活读消费

## 元信息

| 项 | 值 |
|---|---|
| 日期 | 2026-12-29 |
| 范围 | `dataswarm/knowledge/engine/release/{context,store,service,__init__}.py`（新增 `require_release`、`clear_active`、`clear`、`ReleaseStrictError`）、`knowledge/service/v1/{errors,pins,router}.py`（`release="optional"` 解析）、`v1/domains/{metrics,glossary,semantic,releases}.py`（六接口可选化 + `releases/active:clear`）、`engine/analysis/fetch_service.py`（移除补绑）、`knowledge/service/analysis_session.py`（fork 接管来源绑定，含未绑定）、`upstream_patches/shell_env.py`（成员会话归并宿主）、`extension/iframe_pages/{entry.py,manifest.json}`（徽标「实时语义」；1.4.1 → 1.5.0）、`packages/dwcli/src/dwcli/main.py`（删 active 回退级）、前端 `features/release/{api.ts,ReleaseApp.tsx}`、契约产物与测试 |
| 测试基线 | 新增 `test_edke_v1_release_clear.py` 5 项（清空与幂等、缺能力、实例开关拒绝清空且指针不变、无版本请求按开关放行或拒绝）。存量断言随新规则重写并补强：`test_edke_v1_metrics.py` 129、`test_edke_v1_semantic.py` 33（含「活读跟随实时的关联确认状态」）、`test_edke_v1_glossary.py` 15、`test_edke_v1_sessions.py` 14（声明了 `release` 的接口必须声明 `release_id`，`optional` 上不得必填；做过变异验证）、`test_edke_v1_releases.py` 28、`test_edke_v1_contract.py` 21、`test_edke_v1_capabilities.py` 4、`test_analysis_release_pin.py` 8（无绑定终态、严格实例拒绝未绑定的启动、穿过真实路由的 fork begin）、`test_analysis_fork_binding.py` 9（来源未绑定时 fork 保持未绑定）、`test_iframe_pages_extension.py` 5 + `test_workspace_switcher.py` 7、`test_shell_env_patch.py` 10（成员会话归并宿主绑定）、`test_dwcli.py` 92（解析链两级：无版本时不读 active、不报错）。`tests/unit_tests/knowledge_engine` 全目录加上述文件合计 989 项通过。改动的 27 个 Python 文件 ruff 零新增，mypy 在改动文件上与 HEAD 的存量错误逐条相同。前端 `vite build`（含 `tsc`）通过 |
| Refs | [S18](../specs/S_18_ontology-release-model.md)（已修订：指针可清空）、[S19](../specs/S_19_session-pin-and-request-context.md)（已修订：无绑定终态、活读解析、实例开关）、[S17](../specs/S_17_edke-v1-api.md) 契约重导出、[F32](F_32_session-pin-and-release-context.md)、[F34](F_34_semantic-metrics-consumption-read-release.md)、[F43](F_43_manual-release-activation-and-task-release-tag.md) |

## 背景

F_43 之后 active 指针可以手动切换，但清不空：工作空间一旦发布过 Release，就永远有一个生效版本，新任务始终被默认绑定。同时消费链对无版本场景的态度是「拒绝」——6 个知识消费接口 `release="required"`，dwcli 的解析链在四级全空时报错。个人版用户不关心版本：没有版本的对话应该跟发布之前的对话一样完全可用，未绑定版本不该有差异感。企业版相反：知识引擎处理用户请求时必须严格校验带 Release，不允许用户态回退 draft 实时语义。

## 决策

1. **清空是工作空间级动作，DELETE 指针行。** `POST /v1/workspaces/{workspace_id}/releases/active:clear`，幂等（已空也成功），能力沿用 `release:publish`。指针列是 NOT NULL 且「无行」本来就是「从未设置」的初态，所以清空删除整行、不改 DDL。清空后新开的会话不再默认绑定；已绑定的会话不受影响。按钮放在语义版本页选中版本的信息条上（当前生效版本显示「清空生效版本」，与「设为生效版本」互斥），确认框写明「新开的任务将不再自动绑定版本：对话时直接使用当前草稿的实时语义」。「清空」这个措辞刻意与 Release 自身的「失效」（invalid，F_38）区分开。
2. **无绑定也是终态，移除分析开始时的一次性补绑。** 现状是会话开始时按当时的 active 绑定一次、active 后来才出现时在下一次分析开始补绑；按「绑没绑、绑谁都不能改」的终态语义，补绑会造成清空后再设新版本时旧会话中途漂移，删除补绑分支。清空前已开的未绑定会话与清空后开的会话都永远活读。
3. **无版本 = live，一条规则。** dwcli 的版本解析改为两级：显式 `--release-id` > 会话注入的 `DATASWARM_RELEASE_ID`（shell 环境按会话绑定解析注入）。都不带时不注入、不报错、也不再读本机 active——直接无版本调用，由引擎决定活读或拒绝。手动跑命令想固定版本就显式传参。个人版全场景（会话内、终端手动）一条规则。
4. **6 个消费接口 `release="optional"`，空时走引擎现成的活读路径。** resolveGlossary 读 Working Copy 术语三路检索；queryMetrics/exploreMetrics/getMetricContext/recallMetrics 走 `metrics/service` 的活读编排（`_resolve_release` 的 active 分支——**指标活读只读当前已发布批次**，修订准入不破，草稿永远不上业务库）；listSemanticJoins 不叠 Release 确认覆盖。这是对 F_33/F_34「消费必须固定版本」的一次有意识的局部反转：只对无版本请求开放，携带 release_id 的路径与校验完全不变。
5. **企业严格性落在引擎实例开关上。** `DATASWARM_REQUIRE_RELEASE`（企业部署设置，个人默认不设）三处拒绝：optional 接口的无版本请求（403 `RELEASE_REQUIRED_STRICT`）、`active:clear` 本身（会话必须固定版本）、分析开始时的未绑定会话（`BAD_REQUEST`）。开关打开时清空被禁 → active 必有 → 新会话必绑定 → 分析链活读不会出现，③ 在接口、技能、分析链三处闭环。
6. **`semantic:live` 能力门禁推迟。** 今天引擎没有任何身份通道：HTTP 适配无条件以本机主体（`local-user`，持 `*` 全能力）构造 principal，企业身份（验签 ExecutionGrant）是设计里的后续阶段——`dwcli`、技能、企业 web 的直连请求全部是 local-user，能力门禁无处落脚。ExecutionGrant 接入后再按主体细化，届时的检查点现成。
7. **subagent 继承主 agent 的绑定。** swarm/DeepAgent 的成员会话标识形如 `{host_session_id}:{agent_id}`，没有自己的元数据与版本绑定；shell 环境注入对「元数据为空且含冒号」的会话编号拆出宿主编号，用宿主的元数据与绑定注入（产品会话编号不含冒号，不会误伤）。此前主 agent 绑 rel_A、active 变更后派发的 subagent 会读新 active——主子语义漂移。
8. **审计口径「空 = 活读」。** 消费接口活读时 `request.release_id` 为空、查询日志的 `release_id` 为空，S19 记录这一口径；查询日志的版本回显在活读时为空串。
9. **fork 接管来源任务的绑定，包括「未绑定」。** 这是决策 2 的直接推论，实现时发现 B_10 的规则需要跟着改：未绑定成为终态之后，未绑定任务可以长期存在，生效版本也可以清空后再设。fork 复制的历史是在实时语义下产生的，若 fork 仍按当时的 active 绑定（B_10 原规则），新任务的语义背景就与被复制的历史不一致，标题栏在第一轮对话前显示的「实时语义」也与实际绑定不符。现规则：来源固定了可消费的 Release 时继承它，来源未绑定时保持未绑定；只有无来源、来源没有产品会话、或来源固定的 Release 已失效时才按 active。

## 拒绝的方案

- **版本级「失效此版本」按钮。** 清空不指向任何具体版本，且「失效」是 Release invalid 状态的既有术语（F_38），同一页面两种「失效」会误导；工作空间级动作与 activate 对称。
- **保留补绑作为「active 后来才出现」的收敛。** 与无绑定终态直接矛盾，且会造成对话中途语义漂移。
- **fork 的来源未绑定时按当时的 active 绑定（B_10 原规则）。** 在「未绑定任务一开分析就被补绑」的旧模型下影响有限；无绑定成为终态后，它让 fork 出的任务与来源的语义背景不一致。
- **`semantic:live` 能力门禁一期实现。** 今天所有请求都是 local-user（`*`），门禁加了没人触发；企业靠实例开关，个人靠默认放行。等 ExecutionGrant 接入再加，避免维护一个不设防的门禁。
- **dwcli 保留「读本机 active」一级。** 会形成「会话内无绑定活读、手动读 active」两套规则，且与「会话绑定为唯一来源」冲突；一条规则删掉这一级更简单（S19 里「个人本机上游解析 active」的表述随之退役）。
- **改 DDL 允许指针为 NULL。** 「无行 = 从未设置」已经是既有的初态语义，DELETE 行回到初态不需要动双方言 DDL 与 sync_schema。
- **接口接受哨兵值（`release_id=live`）之类。** 契约污染：release_id 是真实版本编号的参数，塞非版本值让所有调用方多一个分支。
- **开放草稿修订上业务库。** 指标活读只读已发布批次（dw_metric_releases 的当前生效批次），这是指标域从第一天起的准入铁律；「活读」指的是读当前生效批次，不是读草稿。
- **企业版靠部署规范约束（dwcli 必须走带身份的网关路径）。** 防护在部署纪律而不是引擎；企业机上的技能进程直连引擎端口时无人能保证这一点。实例开关让引擎自己知道自己处于企业形态。

## 验证

- 后端：`uv run pytest tests/unit_tests/knowledge_engine tests/unit_tests/web/test_analysis_release_pin.py tests/unit_tests/dataagent/test_analysis_fork_binding.py -q`（引擎全目录含契约、能力分离、框架与目录守护，加上分析链固定版本与 fork 绑定）
- 插件与宿主侧：`uv run pytest tests/unit_tests/dataagent/test_iframe_pages_extension.py tests/unit_tests/dataagent/test_workspace_switcher.py tests/unit_tests/common/test_shell_env_patch.py -q`
- 命令行：`uv run pytest tests/unit_tests/dwcli/test_dwcli.py -q`（解析链两级：显式 > env；无版本时不读 active 不报错）
- 三处契约测试做了变异验证（把被守护的性质故意改坏，确认测试会失败）：`release_id` 在 `optional` 接口上变成必填或不再声明；`semantic:joins` 的活读分支把覆盖行从 `None` 改回空列表；`begin` 路由的请求体去掉 `forked_from` 的声明
- 真实进程：隔离数据目录起两台引擎（个人形态、`DATASWARM_REQUIRE_RELEASE=1`），56 项端到端检查全部通过——清空与幂等、清空后新开的任务不绑定、未绑定任务的分析活读且不随之后的生效版本漂移、穿过真实路由的 fork begin（固定版本的任务 fork 接管同一版本，未绑定的任务 fork 保持未绑定）、rail 实际使用的产品客户端（`AnalysisClient`）直接调用引擎、无版本请求活读而带版本请求读 Release、dwcli 对真实引擎无版本调用活读且不再读 active、语义版本页的「清空生效版本」（确认框取消、确认、再设回）、企业形态的三处拒绝
- 契约：`python scripts/dataswarm/edke_contract.py` 重导出（6 个接口参数改可选 + 新增 `active:clear`；接口 181、地址 152、错误码 123）
- 前端：`cd dataswarm/frontend && npm run build`

## 已知遗留

- **个人版活读的口径时点不一致**：术语消费读 Working Copy 草稿、指标消费读当前生效批次，与 S18 Release 快照、与会话绑定的版本是三个不同时点。这是「无差异感」换来的既有取舍，F_34 当初收敛到固定版本就是为了它。
- **企业身份接入（ExecutionGrant）后的 per-principal 门禁**：`semantic:live` 能力届时再加，开关保持实例级兜底。
- **swarm 成员会话标识形态的实证**：归并逻辑按 `{host}:{agent_id}` 冒号拆分做防御性处理，未在真实 swarm 任务上端到端验证（基座 `protocol_adapter` 的会话编号形态为依据）。
- **企业初期「从未发布过」的空间**：开关打开时清空被拒、分析拒绝未绑定会话，管理员需先发布一个 Release；报错文案已指引。