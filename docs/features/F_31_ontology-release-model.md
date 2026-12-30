# 语义 Release 模型：不可变快照、发布/导入与 active 指针（G4）

## 元信息

| 项 | 值 |
|---|---|
| 日期 | 2026-12-25 |
| 范围 | `dataswarm/knowledge/engine/release/`（新增）、`dataswarm/knowledge/service/v1/domains/releases.py`（新增）、`service/v1/registry.py`、`deploy/schema/ddl/dw_ontology_releases.ddl.*` 与 `dw_workspace_release_state.ddl.*`（新增）、`docs/specs/S_17`（域清单与阶段边界）、`docs/specs/S_18`（新增）、契约产物（S_17 前缀 openapi/mapping 重导出）、测试 |
| 测试基线 | `pytest tests/unit_tests/knowledge_engine/v1` 589 项通过（新增 20 项）；`tests/unit_tests/knowledge_engine` 全目录 771 项通过；ruff/mypy 新增代码零告警 |
| Refs | 设计 `docs/企业版v2/OntoNexus/01-语义模型与Release.md`、`07-验收Pipeline与决策记录.md` G4；spec [S18](../specs/S_18_ontology-release-model.md) |

## 背景

OntoNexus 企业版 v2 把 Release 作为所有知识消费路径的唯一语义背景（阶段门 G4）。此前工作空间的语义资产只有持续编辑的活表（Working Copy 事实），没有版本快照：无法把「某次对话/分析用的语义状态」固定下来，也无法把一个空间的语义材料作为整体分发到另一个空间。G0–G3 已把接口收敛到 `/v1` 并预留了 `/releases` 资源路径与 `RELEASE_*` 错误码，本特性补上 Release 模型本身。

## 决策

1. **内容是一份 canonical JSON，不是元库快照文件。** 分节组织 11 类正式资产（术语、关联、工作台实体/关系、人工确认 join、已发布指标口径、已发布知识资产、文档），`physical_refs` 汇总数据源引用。选它而不是「SQLite 文件副本」：可移植（企业对象存储适配不背方言）、可审计（内容即文档）、digest 可在导入侧重算。快照绑定与派生统计（dw_semantic_snapshots / semantic_profile / value_dict）按设计不进 Release——Release 不固化物理结构，消费映射时对照实时源。
2. **逻辑 digest 剔除资产行的纯时间戳列。** 「相同内容重复发布返回既有 Release」否则会在无语义变化的 touch 后失效（同一资产改了 `updated_at` 就长出第二个 digest）。digest 只覆盖 `format_version + assets + physical_refs`，发布和导入用同一套函数重算，两边口径不会漂移。
3. **对象按 digest 内容寻址，先写对象再提交元数据事务。** 与设计「先持久化所有不可变对象，再事务写 Release 元数据和 active 指针」一致；事务失败留下的对象不是垃圾而是下次同内容发布/导入的直接复用（跨工作空间导入同包只存一份）。个人版落在 `<数据根>/release-objects/`，企业版替换同接口的实现。
4. **active 是显式指针表，不是「最新即 active」的派生查询。** 导入可以创建比当前 active 更新的版本而不改变消费指向（设计：企业 import 只创建 Release，切版由控制面决定）。若做成派生查询，导入会隐式切版，正是设计禁止的行为。
5. **幂等两层：digest 层（同空间同内容只一行，唯一键兜底 + 并发竞态时回读按幂等返回）与来源层（同 `source_release_id` 不同 digest 拒绝 `RESOURCE_ID_CONFLICT`）。** 无来源编号的手工包退化为 digest 幂等。
6. **导入在 G4 是同步 JSON 接口（上限 64 MiB）。** 设计的 awaiting_upload→finalize 异步任务与 ZIP 打包是 G8 的交付；现在就建两套导入入口会造成 API 反复。核心校验+提交逻辑在引擎层共用，G8 只在外面套任务状态机。
7. **失效（`mark_invalid`）只交付机制，不暴露接口。** 触发方（物理源对账、变更传播）在后续阶段接入；本特性保证单向性（只有 active 可迁移、幂等、不可恢复）并被测试锁定。
8. **能力用三个新 capability 表达：`release:read` / `release:publish` / `release:import`。** 个人本机主体持 `*` 不受影响；企业消费主体缺少发布/导入能力时被服务端 403——「企业用户不能发布」从此有了服务端强制点，不依赖 UI 隐藏。

## 拒绝的方案

- **导出整个元库文件当 Release。** 方言绑定（企业 MySQL 元库无文件可拷）、混入草稿/查询日志/数据源配置等非正式内容、digest 无法跨端重算；改为分节 canonical JSON。
- **用「最新 published」派生 active。** 导入即隐式切版，违反「企业 import 不切 EDKE active」的设计决策；改为显式指针表。
- **G4 直接做异步导入任务 + ZIP。** G8 的状态机（上传目标绑定 Task、finalize、租约）还没有承载它的 Task 框架，先建同步入口再套壳只会留下两套入口；核心逻辑下沉引擎层保证 G8 复用。
- **发布时校验每个物理表/列在源上仍然存在。** 设计要求发布时校验「实际引用的物理对象」，但逐对象连接数据源会把发布变成一次全量扫描且引入源不可达的不确定性；G4 校验到数据源登记层（存在且启用），表/列级检查留给消费映射时与后续对账（设计的「消费映射时针对当前真实源再次检查」）。
- **`PATCH /v1/workspaces/{workspace_id}/working-copy`（设计 02 §2.2 列有此路由）。** 当前 Working Copy 的编辑面就是各业务域的写接口（术语/指标/知识/工作台），没有独立的可 PATCH 资源体；造一个空壳接口违反「不预先发明半成品路由」。等 Working Copy 有了独立元数据（如展示名/锁定状态）再补。

## 验证

- `pytest tests/unit_tests/knowledge_engine/v1/test_edke_v1_releases.py -q`：20 项通过，覆盖阶段门 G4 的验收点——发布创建+原子切 active；digest 幂等（含仅时间戳变化）；新内容新版本且旧版本保留可读；发布事务全有或全无（set_active 失败时零行零指针）；引用未登记数据源拒绝；导入新编号不切 active 且不落 Working Copy；同内容/同来源幂等；同来源异内容 409；未知格式版本/分节/摘要不符/缺数据源 422；失效单向且幂等；validate 干跑；内容对象往返（load 重算 digest）；发布/导入能力缺失 403；幂等键缺失 400。
- `pytest tests/unit_tests/knowledge_engine/v1 -q`：589 项通过（含契约测试；OpenAPI/映射表重导出后 `--check` 一致）。
- `pytest tests/unit_tests/knowledge_engine -q`：771 项通过。
- `python scripts/dw-ops/sync_schema.py`：双方言 DDL 同步到数据目录副本（89 个 ddl 文件）。
- ruff / mypy：新增模块与域文件零告警。

## 已知遗留

1. **消费路径尚未读 Release。** 语义/指标/术语/知识的读接口仍读 Working Copy 活表；`release_id` 显式传参与 Session pin 是 G5（用户已确认一步到位覆盖全部接口与调用方）。
2. **发布/导入暂无 UI 与 dwcli 入口。** 调用方迁移随 G5 的消费切换一起做（发布在消费切换前对用户不可见效果）。
3. **失效触发未接线。** 物理源对账/变更传播调用 `mark_invalid` 属后续阶段；active 指向 invalid 版本时消费侧按状态拒绝同样是 G5 的职责。
4. **对象孤儿无清理任务。** 内容寻址使孤儿无害且可复用；refcount 清理器随 G8 的对象管理一起交付。
5. **`metrics` 的导入溯源。** 指标域自身的发布批次（`dw_metric_releases`、`/metrics/releases`）保持不变；Release 快照取「已发布口径」状态，两层的边界在 S18 记录，后续消费切换时再评估是否收敛。
