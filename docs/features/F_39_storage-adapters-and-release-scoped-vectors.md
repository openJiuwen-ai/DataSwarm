# 存储适配端口与 Release 作用域术语向量（G7 第一批）

## 元信息

| 项 | 值 |
|---|---|
| 日期 | 2026-12-25 |
| 范围 | `dataswarm/knowledge/engine/storage/object_store.py`（新增）、`release/objects.py`、`glossary/release_vectors.py`（新增）、`glossary/release_view.py`、`release/service.py`、`service/v1/{mapping.py,domains/{releases,glossary,semantic,metrics}.py}`、契约产物与测试 |
| 测试基线 | `pytest tests/unit_tests/knowledge_engine/v1/test_release_storage_adapters.py` 14 项通过；v1 全量 + 目录守护 669 项通过；术语/凭据/物理兼容/分析固定版本 71 项通过；`ruff`/`mypy` 改动文件零新增告警；`edke_contract.py --check` 一致 |
| Refs | 设计 `docs/企业版v2/OntoNexus/04-存储与异步任务.md` §1/§3、`01-语义模型与Release.md` §5；spec [S05](../specs/S_05_semantic-layer-and-metrics.md)、[S17](../specs/S_17_edke-v1-api.md)、[S18](../specs/S_18_ontology-release-model.md)；前置 [F_33](F_33_glossary-consumption-read-release.md)、[F_37](F_37_credential-provider-and-rotation.md) |

## 背景

G4–G6 的 Release 内容对象直接按本机文件路径读写，企业部署没有可替换的对象存储边界；对象缺失/磁盘故障在部分消费读路径会落到 500 或读成空。固定版本术语检索自 F_33 起一直把向量通道整体降级，因为工作空间级 FAISS 索引跟随 Working Copy，跨版本使用会污染归因。设计 04 要求对象/图/向量存储以端口适配个人版与企业共享后端，并按 Release 隔离派生索引、故障可降级。

## 决策

1. **内容寻址对象存储端口（`storage/object_store.py`）。** 定义 `ObjectStore(put/get/exists)` 与 `ObjectStoreError`；个人版默认 `LocalObjectStore` 落 `<数据根>/release-objects/<digest[:2]>/<digest>.json`（`JIUWENSWARM_RELEASE_OBJECT_DIR` 覆盖），仍用临时文件 + 原子改名；`use_object_store`/`set_object_store` 供企业适配器注入与测试。`release/objects.py` 保留兼容函数并委托到当前配置的端口，不再直接持有存储逻辑。
2. **对象存储故障可重试且不留半成品。** 读写失败统一抛 `ObjectStoreError`，`mapping.translate` 与 Release 域映射为 `503 OBJECT_STORAGE_UNAVAILABLE`（`retryable=true`）；发布/导入写入对象失败不插入 Release 行、不切 active、不把既有 Release 标 invalid。消费读（Release 内容对象的 glossary/semantic/metrics 路由）同样翻译为可重试 503，`semantic.listSemanticJoins` 的覆盖层读取纳入 `translated()`，错误声明补齐。
3. **术语向量索引按 `(workspace_id, release_id)` 物理隔离（`glossary/release_vectors.py`）。** 路径 `<向量目录>/<workspace>/releases/<release_id>.faiss`，与 Working Copy 的 `<workspace>.faiss` 分离；按 Release 固定内容里的 active 术语拆 N+1 条向量（复用 `sync._term_vector_records`/嵌入通道），写入后缓存。`release_view.resolve` 只加载当前 Release 自己的索引，不读取 Working Copy 或其它版本索引。
4. **消费侧只降级、不回退。** 版本内索引缺失、损坏、空索引、查询嵌入不可用或维度漂移时，向量命中为空、`degraded=true` 并给出 warnings（缺失固定文案 `release 固定版本暂无版本内向量索引，向量通道已降级`）；别名精确与文本模糊两路照常返回。绝不跨 Release、跨工作空间或回退 Working Copy 索引。
5. **索引构建是派生动作，不阻断发布/导入。** `release.service.publish`/`import_release` 成功后 best-effort 预热版本内索引；embedding 未配置返回 `skipped`，嵌入/存储失败返回 `failed` 并记日志，不改变 Release 状态、不导致发布/导入失败；后续消费按缺失降级或后续重建补齐。
6. **契约同步。** `glossary:resolve` 描述改为版本内索引语义并声明 `OBJECT_STORAGE_UNAVAILABLE`；`metrics:recall/getContext/query/explore` 与 `semantic:semanticJoins`（`listSemanticJoins`）错误声明加入 `OBJECT_STORAGE_UNAVAILABLE`，重导出 OpenAPI。

## 拒绝的方案

- **继续给 `release/objects.py` 加适配分支。** 内容和存储耦合，企业后端无法通过端口注入；改由独立 `ObjectStore` 适配器承担，兼容函数只做委托。
- **版本内索引缺失时回退 Working Copy 索引。** Working Copy 会继续编辑，与固定版本语义冲突，且归因到错误版本；按设计 04 明确降级而非回退。
- **启动时全量预建所有 Release 索引。** 成本随版本数增长且历史版本消费频率低；发布/导入时预热当前新版本、缺失按需降级即可。
- **索引构建失败就让发布/导入失败或标 invalid。** 派生投影可重建，Release 内容与状态不受影响；与术语投影「失败不回滚写入」的既有原则一致。
- **对象存储故障就把 Release 标 invalid。** 临时存储故障可重试，不是物理语义失效；只有确认的物理对象变化才触发单向 invalid（F_38）。

## 验证

- `pytest tests/unit_tests/knowledge_engine/v1/test_release_storage_adapters.py -q`（14 项）：本地对象存储契约（幂等写/缺失报错/目录布局）、注入内存适配器委托、对象写失败 503 且无 Release 行、缺失对象消费读 503、发布预热并隔离 Working Copy 索引、两个 Release 索引互不串读/清缓存后按路径加载、索引缺失与损坏降级不回退、维度漂移 warning、嵌入失败不阻断发布/导入、导入预热不切 active、构建 skipped/failed 状态。
- `pytest tests/unit_tests/knowledge_engine/v1 tests/unit_tests/knowledge_engine/test_guard_layout.py -q`：669 项通过。
- `pytest tests/unit_tests/dataagent/test_glossary_sync.py test_glossary_recall.py test_glossary_recall_scope.py test_credential_provider.py tests/unit_tests/knowledge_engine/v1/test_release_physical_compat.py tests/unit_tests/web/test_analysis_release_pin.py -q`：71 项通过。
- `ruff check` 改动文件与 `mypy --follow-imports=silent` 改动文件：零新增告警。
- `python scripts/dataswarm/edke_contract.py --check`：[OK]。

## 已知遗留

1. **图适配器 Release 作用域 namespace 与降级**：术语/语义图投影目前仍按工作空间活命名空间，固定版本下的图扩展降级/跳过；下一批按 04 §1 组织 Release 命名空间并保持图不可用降级。
2. **语义 schema/value 向量 Release 隔离**：`semantic/vector_store.py` 仍按源代际/快照索引；值匹配与 schema 向量需按 Release 作用域构建/读取并接入降级，本批只交付术语向量。
3. **企业共享对象存储适配器与契约测试**：端口与本地适配已就位，企业 S3/共享存储实现及其契约测试随企业部署阶段（G11）接入；对象孤儿清理与引用计数留待 G8/运维批次。
