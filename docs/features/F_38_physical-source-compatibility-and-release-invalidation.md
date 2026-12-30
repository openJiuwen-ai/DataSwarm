# 物理源兼容校验与 Release 失效级联（G6 第二批）

## 元信息

| 项 | 值 |
|---|---|
| 日期 | 2026-12-25 |
| 范围 | `dataswarm/knowledge/engine/release/physical.py`（新增）、`release/service.py`、`semantic/{impact,fingerprint}.py`、`service/v1/domains/releases.py`、契约产物与测试 |
| 测试基线 | `pytest tests/unit_tests/knowledge_engine/v1/test_release_physical_compat.py` 7 项通过；v1 全量 621 项通过；语义可用性/物理层套件 200 项通过；`test_credential_provider.py` 12 项通过；`edke_contract.py --check` 一致 |
| Refs | 设计 `docs/企业版v2/OntoNexus/03-数据源凭据与SQL访问.md` §3/§4/§6、`01-语义模型与Release.md` §5；spec [S03](../specs/S_03_fetch-execution-and-readonly-safety.md)、[S08](../specs/S_08_workspace-and-multi-source.md)、[S18](../specs/S_18_ontology-release-model.md)；前置 [F_35](F_35_analysis-chain-release-pin.md)、[F_37](F_37_credential-provider-and-rotation.md) |

## 背景

G4 的 Release 只校验 `physical_refs.source_ids` 是否登记/启用；G5 消费侧已能拒绝 invalid Release，但物理源变化不会把引用它的 Release 置为 invalid，发布/导入也不检查被引用表列是否存在与类型兼容。按设计 03 §4：物理对象缺失/不兼容使受影响 Release 永久 invalid，源暂时不可达返回可重试错误且不 invalid，发布/导入和消费映射按当前真实源校验引用。

## 决策

1. **物理引用抽取统一在 `release/physical.py`。** `extract_refs(content)` 汇总 `physical_refs.source_ids`、状态为 active 的 `physical_associations`、知识资产/术语 `scope_json` 中的 `source_ids/table_ids/column_ids/physical_associations`、`ontology_workbench` 实体映射（源、表、属性列及声明的逻辑类型）与文档/join/Verified SQL 的 `source_id`；按 `(source, kind, table, column, logical_type)` 去重。历史 invalid 关联行不作为当前引用。
2. **发布/导入/干跑按活源校验。** `validate_content(content, workspace_id)` 先核对所有引用的源已登记且启用（保持既有报错语），再只对显式 table/column 引用打开连接器：`catalog()` 确认表存在，`schema()` 确认列存在，工作台声明了逻辑类型时按 `workbench.compatible` 比较实际列类型。缺失/不兼容汇总为 `ContentValidationError`（422 `VALIDATION_FAILED`，`details.issues` 给出表/列/类型不匹配原因）。源网络不可达、凭据不可用或连接器异常统一抛 `PhysicalUnavailableError`，v1 映射为可重试的 `503 SOURCE_UNAVAILABLE`，不落任何 Release 行、不标 invalid；没有目录能力的源跳过对象级确认，不制造假阳性失效。
3. **已确认物理变化在元数据事务内级联失效。** `semantic.impact.propagate` 在原有指标/知识影响之后调用 `release.physical.invalidate_for_events(conn, workspace_id, source_id, events)`：同一事务读取该工作空间 active Releases，直接从对象存储加载内容、抽取引用并匹配事件：
   - 源事件 `removed` / `readdressed`：引用该源的所有 active Release 失效（覆盖源删除、源改址与 `readdress_source`）。
   - 物理事件 `removed`：删除列使引用该表格列的列引用失效，删除表使该表的表/列引用失效（rename 在快照差异中即删除 + 新增，按删除失效）。
   - 物理事件 `type_changed`：命中列引用时，若工作台声明了期望逻辑类型且事件携带 `new_data_type`/`new_column_type` 判定兼容则保持 active，否则失效。
   只更新 `status='active'` 的行为 `invalid`，写 `invalid_reason`（含源编号与引用对象）与 `invalidated_at`，单向不可恢复；已经 invalid 的不再改写。读取对象损坏时记录日志并跳过该 Release，不阻断 Working Copy 影响传播。
4. **快照差异携带类型新旧值。** `semantic/fingerprint.py` 的列事件 `details` 增加 `old/new_data_type`、`old/new_column_type`，使失效判定能按声明类型区分兼容/不兼容，而不是把任何列类型变化一刀切失效。
5. **不因暂时故障失效。** 读取失败/连接失败的 `PhysicalUnavailableError` 只用于发布前校验的可重试拒绝；失效级联只响应已确认的变更事件和源生命周期操作，网络抖动不产生 invalid。
6. **契约同步。** `validateWorkingCopy`、`publishRelease`、`importRelease` 的错误声明加入 `SOURCE_UNAVAILABLE` 并重导出 OpenAPI。

## 拒绝的方案

- **连接器报错或凭据不可用就标 Release invalid。** 与「源临时不可达返回可重试错误、不做永久 invalidation」相反；只有确认对象缺失/类型不兼容/源被删改址才失效。
- **每次消费请求都全量 introspection。** 代价高且设计明确「避免为每个请求全库扫描」；把活源校验放在发布/导入/干跑与已确认的变更事件，消费侧继续用 G5 的固定版本与状态检查。
- **删除后按名称自动重映射/修复 Release。** 设计明确初版不做稳定 ID remap、自动 rename 识别或 DDL 订阅；缺失即永久 invalid，需重新发布/导入新 Release。
- **只看工作空间快照不连接器。** 快照可能落后于真实源；发布/导入前按当前连接器确认，已发布 Release 则由采集差异事件与源生命周期事件驱动失效。

## 验证

- `pytest tests/unit_tests/knowledge_engine/v1/test_release_physical_compat.py -q`（7 项）：缺列/缺表发布 422 且无 Release 行；导入按目标工作空间活源校验；工作台声明类型与活列不兼容拒绝；源文件不可用干跑 503 可重试且既有 Release 保持 active；物理列删除使引用 Release 单向 invalid；类型变化兼容保持 active、不兼容 invalid；源删除使引用 Release invalid。
- `pytest tests/unit_tests/knowledge_engine/v1 -q`：621 项通过。
- `pytest tests/unit_tests/dataagent/test_semantic_availability.py tests/unit_tests/dataagent/test_semantic_physical_layer.py -q`：200 项通过。
- `pytest tests/unit_tests/dataagent/test_credential_provider.py -q`：12 项通过（含 Provider secret 在连接器错误中脱敏）。
- `python scripts/dataswarm/edke_contract.py --check`：[OK]。

## 已知遗留

1. **消费时实时重校验**：当前物理对象变更需经语义采集事件或源删除/改址事件触发 invalid；若外部直接删表但不跑采集/对账，下一次消费仍按快照/关联读取。设计允许默认关闭的周期对账补足，调度接线与租约属 G8。
2. **周期对账任务**：每日只扫描变化源引用的对账默认关闭开关尚未在后台循环接线；当前由采集流程（schema diff 事件）和源生命周期操作覆盖确认变化。
3. **指标绑定表列引用**：当前物理引用抽取覆盖关联、scope、工作台与来源列；指标绑定 `source_table/column_map` 的物理校验未纳入本批（其引用经关联/工作台或发布期校验登记），后续补齐。
4. **数据源条件 generation PATCH 与完整状态机**：设计 03 §1 的管理面状态机（draft/secret_written/...）及 `PATCH` 预期 generation 冲突属控制面接入批次；本批完成 Provider/凭据版本/轮换与物理失效核心。
