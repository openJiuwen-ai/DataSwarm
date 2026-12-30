# 消费读切 Release 第一片：glossary:resolve 固定版本检索（G5 第二批之一）

## 元信息

| 项 | 值 |
|---|---|
| 日期 | 2026-12-25 |
| 范围 | `dataswarm/knowledge/engine/glossary/release_view.py`（新增）、`dataswarm/knowledge/engine/release/reader.py`（新增）、`service/v1/domains/glossary.py`、`packages/dwcli/src/dwcli/main.py`、`dataswarm/knowledge/engine/glossary/AGENTS.md`、测试与契约产物 |
| 测试基线 | `pytest tests/unit_tests/knowledge_engine/v1` 604 项通过（glossary +2）；`tests/unit_tests/dwcli` 147 项通过（+4）；`tests/unit_tests/skills` 42 项通过；契约 `--check` 一致 |
| Refs | 设计 `docs/企业版v2/OntoNexus/05-DataSwarm适配与语义版本消费.md` 消费路径矩阵；spec [S19](../specs/S_19_session-pin-and-request-context.md)、[S18](../specs/S_18_ontology-release-model.md) |

## 背景

G5 第二批把知识消费读接口切到 Release 固定内容。调用方盘点（见 plan.md 2026-12-25 记录）修正了范围认知：**前端四组页面（术语管理、知识评审、语义工作台、指标管理）全是编辑/评审面**，`/v1` 的真实消费调用方只有 `dwcli` 与技能脚本；最大的旁路面是分析链 13 个文件的进程内直读（第三批）。本片交付第一个消费接口的完整切换模式：引擎 release reader（内容缓存）→ 域内 release 视图 → 消费接口 `release="required"` → dwcli 解析链。

## 决策

1. **编辑面与消费面按接口拆，不按调用方猜。** `glossary:resolve` 是知识消费（分析召回、技能取 term_id）→ 必须显式 `release_id`、读 Release 内容；术语列表/详情是编辑面（术语管理页），保持 Working Copy 实时读。曾试过把列表/详情一起翻转并给编辑页造 `/working-copy/glossary/terms` 孪生路由——盘点证明这两个接口今天没有消费调用方，孪生路由是为不存在的场景加抽象，撤销。
2. **向量通道在固定版本模式下降级。** 工作空间 FAISS 索引跟随 Working Copy 编辑，跨版本使用等于跨版本兜底（设计明令禁止）；版本内索引属 G7 存储适配。降级不是零命中事故：`degraded: true` + warnings 说明原因，别名精确与文本模糊两路照常（对齐 recall 的降级契约）。
3. **release 视图的物理投影取 Release 关联 + 活表数据源启用状态。** 术语的物理 scope（source/table/column 归属）按发布时的关联行计算（版本固定语义）；数据源**启用状态**读活表——停用的源连接不上，其术语投影同样清空（物理现实）。知识资产退役不回溯：发布后 Working Copy 里退役的知识派生术语，在旧版本里保持发布时状态。
4. **dwcli 的三级解析链：`--release-id` > env `DATASWARM_RELEASE_ID` > 读 working-copy 的 active_release_id。** 引擎侧只认显式参数（不回退）；末级是设计允许的「个人上游解析 active 后传入」，由 CLI 这个个人上游显式完成。env 位为第三批分析会话注入预留（对齐 shell_env 注入会话工作空间的既有模式）。没有 Release 时明确报错指引发布——对应「没有 Release 不影响 agent 使用，只影响知识引擎的使用」。
5. **reader 进程内缓存按 (workspace, release_id) 有界缓存。** Release 内容不可变，digest 相同即同一份；缓存 8 条 LRU 丢弃式（满了丢最旧），消费读不需要每次读文件重算摘要。

## 拒绝的方案

- **术语列表/详情一并切 Release + 编辑面孪生路由。** 盘点后无消费调用方；`/working-copy/glossary/terms` 是无人使用的第二套读面，违反最少代码原则。
- **向量索引跨版本复用（带 digest 校验）。** 索引没有 per-entry 的版本标记，校验不成立；宁可降级也不模糊。
- **服务端 release_id 缺省回退 active。** 设计与 S19 不变量 4 明令禁止；解析责任放在调用方一侧（dwcli/未来的会话注入）。
- **release 视图重写一套打分/融合逻辑。** `_alias_hits`/`_like_hits`/`_fuse`/`filter_terms_by_scope` 是包内纯函数，直接复用；只有数据来源换（reader 行 + 关联投影），匹配语义不分叉。

## 验证

- `pytest tests/unit_tests/knowledge_engine/v1/test_edke_v1_glossary.py -q`：15 项通过——resolve 更新为消费语义（缺 release_id 422 `missing`、未知 release 404、发布后 Working Copy 新增术语不进固定版本、`--release-id` 显式传参）；技能脚本读取字段（term/score/match_type/qualified_name/source/scores）在 release 模式不变。
- `pytest tests/unit_tests/dwcli -q`：147 项通过，新增解析链 4 项（显式旗标优先、env 兜底、active 解析、无 Release 明确报错）。
- `pytest tests/unit_tests/knowledge_engine/v1 -q`：604 项；契约产物重导出 `--check` 一致（`glossary:resolve` 新增 `release_id` 必填参数 + `x-release: required`）。
- ruff/mypy：新增代码零告警（dwcli 的存量 TRY004 未触碰）。

## 已知遗留（后续批次）

1. **semantic/metrics 消费族未切**：field-context/vector-recall/value-matches/joins 与 metric-v2 九条。semantic 读族多为物理扫描衍生数据（value dict/向量/画像/快照），物理部分按设计走「针对当前真实源」的活读，只有语义覆盖层（join 确认、术语关联）来自 Release——切换时按「物理活读 + 语义层固定」的混合口径做，随第三批分析链一起。
2. **分析链未接**：`engine/analysis/` 13 个文件进程内直读四域活表；`glossary_recall.resolve` 的调用点（recall.py:138 等）要改为按分析实例 pin 的 release 内容取数。
3. **技能侧不显式传 release**：dw_client.glossary_resolve 依赖 dwcli 解析链（active 兜底）；第三批会话注入 `DATASWARM_RELEASE_ID` 后自然收紧。
