# schema 接入派生知识：可靠性与规模硬化设计

> 范围：数据源接入后的知识派生链路——L1 正则派生（`schema_candidates.py`）+
> L2 LLM 深化（`schema_enrichment.py`）+ LLM 客户端（`extraction_llm.py`）。
> 与主方案的关系：本文件是**并行 NFR 硬化工作流**（编号 NFR-R*），不改变三变体语义；
> 用例纪律与 M1 相同（先红 → 实现转绿）。
> 代码锚点基于 develop_oss@HEAD 核实。

---

## 1. 现状盘点（代码核实）

| 机制 | 现状 | 缺口 |
|---|---|---|
| 任务级超时 | `KNOWLEDGE_SCHEMA_ENRICH_TIMEOUT_S`（默认 600s），**只在两张表之间检查**（`_run_inner`） | 单表内不可抢占；一张表最坏可吃掉 2×300s（LLM 两次尝试）+ 采样时间 |
| LLM 请求超时 | `extraction_llm` 客户端 `timeout_s=300`；深化 `max_retries=2` | 重试只针对**输出校验失败**；超时/429/5xx/连接错误不重试、无退避 |
| 单表失败隔离 | `_enrich_table` 异常被 `_run_inner` 捕获，记入 `failed_tables`，继续下一张表 | 无重试；无熔断（连续同类失败仍逐表耗预算） |
| 断点续跑 | `_pending_tables` 只取 `origin=schema_auto`、未 `enriched`、candidate、revision=1 | 无尝试次数/下次重试时间；重跑需人工重新提交 |
| 取消 | 表间检查取消标记 | 单表内不可抢占 |
| L1 规模控制 | 每表 ≤20 条候选、每源总量 ≤200（`KNOWLEDGE_SCHEMA_DERIVE_MAX`）、指纹幂等 | 无表数量优先级；逐候选调 `store.conflicts()`（O(候选×资产)） |
| 采样 | 读已发布语义快照：非敏感列 `top_k[:5]`、值截断 40 字符（`_enrich_table` 内联；旧现场采样 `_sample_rows` 已随任务化重构移除） | 快照缺失时零样本继续深化（无 warning）；快照读取异常靠单表失败隔离兜底 |
| 进度可观测 | 任务状态含 `tables_done/tables_total/failed_tables` | 无单表耗时/尝试次数/token；无失败率告警 |
| 部分成功语义 | 部分表失败时状态仍为 `complete`（仅 `failed_tables` 有内容） | 无 `partial` 状态；无法「只重试失败表」 |

---

## 2. 可靠性风险（按严重度）

| 编号 | 风险 | 后果 |
|---|---|---|
| A1 | 单表可超出任务预算（表间才检查超时） | 一张慢表拖垮整任务；超时不可抢占 |
| A2 | 瞬时错误不重试、无退避 | 一次网络抖动/429 就丢一张表（需人工重跑） |
| A3 | 无熔断 | 认证/权限错误时逐表重复烧预算，200 张表全失败 |
| A4 | 部分成功状态不可区分 | 运维无法判断「完成但 N 张失败」 |
| A5 | 串行处理 | 表多时总时长线性增长，无受控并行 |
| A6 | 提示词无显式预算 | 超宽/超长列名可能产生超大 prompt（间接受 20 列×40 字符约束，但不显式） |
| A7 | L1 逐候选冲突扫描 | 200 候选 × 全量资产，规模上去后 O(N²) |
| A8 | 采样/反射无查询超时 | 慢库/锁表会卡住单表（只能靠客户端超时兜底） |
| A9 | 无单表指标 | 无法定位慢表/失败分类/重试率 |

---

## 3. 设计（NFR-R1 ~ R10）

### R1 分层超时（可抢占）

- 任务级：`KNOWLEDGE_SCHEMA_ENRICH_TIMEOUT_S`（现有，默认 600s）。
- **单表级**：新增 `KNOWLEDGE_SCHEMA_TABLE_TIMEOUT_S`（默认 120s），实际预算 =
  `min(单表预算, 剩余任务预算)`。
- 实现：单表深化放入受控线程/`ThreadPoolExecutor`，`future.result(timeout=budget)`；
  超时后标记该表失败（reason=`timeout`），线程靠客户端 `timeout_s` 收敛后回收（不 join 等待）。
- **抢占语义**：超时表不再等待 LLM 返回；下一张表继续。
- **线程回收约束（锁定）**：**不得**使用 `with ThreadPoolExecutor(...) as pool:`——退出时
  会隐式 join 所有线程，把「超时抢占」变回「阻塞等待」（NFR-T1 会假红）。必须显式
  `shutdown(wait=False)` 或使用独立 executor 生命周期；挂起线程靠客户端 `timeout_s` 收敛。
- **重试与预算的约束（与 R2 联动，锁定）**：
  1. 单表 LLM 调用总次数上限 `KNOWLEDGE_SCHEMA_TABLE_MAX_CALLS`（默认 4），由
     **瞬时重试与格式反馈重试共享**；
  2. 每次重试前检查剩余单表预算：`remaining = table_deadline - now`；若
     `remaining <= max(退避延迟, 最小尝试预算 1s)` → **不重试**，表失败（reason=`timeout`）；
  3. 单次客户端超时 = `min(CLIENT_TIMEOUT_S=300, remaining)`——随剩余预算收缩，
     不允许「剩余 20s 还按 300s 超时发起调用」；
  4. 退避等待计入预算；`delay > remaining` 时不等待、直接失败。
  最坏情况：≤4 次调用 × 每次 ≤ remaining → 单表总耗时受单表预算约束（含少量收尾开销），
  不再出现「6 次 × 300s 远超 120s」的失控路径。

### R2 重试与退避

- 错误分类：

| 类别 | 示例 | 动作 |
|---|---|---|
| 瞬时 | TimeoutError、ConnectionError、429、5xx | 重试（默认 3 次），指数退避 + 抖动 |
| 持久 | 401/403、参数错误、schema 校验持续失败 | 不重试，直接失败 |
| 输出格式 | JSON 非法/校验失败 | 保留现有「反馈错误重试」（最多 2 次） |

- 退避公式：`delay = min(cap, base * 2**(attempt-1)) * (0.5 + random())`；
  `base=1s`、`cap=30s`（env：`KNOWLEDGE_SCHEMA_RETRY_BASE_S` / `_CAP_S` / `_MAX_ATTEMPTS`）。
- **两层重试共享总额（锁定）**：瞬时重试（默认 3 次）与格式反馈重试（现有 2 次）
  共享 `KNOWLEDGE_SCHEMA_TABLE_MAX_CALLS`（默认 4）；超限即失败。
  与 R1 的预算检查点、客户端超时收缩规则见 R1「重试与预算的约束」。
- 重试日志/状态写入候选 source：`enrich_attempts`、`enrich_last_error`、`enrich_next_retry_at`。

### R3 受控并行

- 新增 `KNOWLEDGE_SCHEMA_ENRICH_PARALLELISM`（默认 1，建议 2–4）。
- 用信号量控制并发；状态更新走锁（`tables_done` 只增不减）；保持每表幂等。
- 并行只在表粒度，禁止在同一表内并发（一次 LLM 调用）。
- **任务内表级领取锁（锁定）**：`_pending_tables` 只提供快照；worker 开始一张表前必须
  原子领取（任务内 `claimed_tables` 集合 + 锁；多进程场景需 DB 级 claim 字段 + 租约）。
  未领取到即跳过；领取后无论成功/失败/超时都释放并写回状态。R5 的退避水位在领取前过滤。
  **领取身份 = 候选的物理表（`source.schema.table`），不是 `_pending_tables` 的 group key**
  （NFR-T11b 锁定：两个 group 指向同一物理表时只能调 1 次）。
  目的：防并行下同一张表被两个 worker 重复调 LLM——指纹幂等只能防重复候选，
  防不了重复花钱（由 NFR-T11a/T11b 守门）。

### R4 提示词与采样预算

- 新增 `KNOWLEDGE_SCHEMA_PROMPT_MAX_CHARS`（默认 12000）。
- 组装顺序：列清单（L1 时间占位 + 表级实体 + 模型待选择的结构列）→ 每列样本（≤5 个）→ 值长（已截断 40 字符）。
  超预算时先按列拆成多批（每批完整渲染不超预算），逐批调用模型覆盖全部列，**不丢弃任何列**；
  单批内依次减少每列样本数 → 去掉样本 → 截断列名/类型 → 压缩过长行尾锚点，并在候选
  source 标记 `truncated=true`。**契约**：`_build_prompt` 超预算时输出文本须包含大小写不敏感的
  `truncated` 标记（测试 NFR-S3 同时断言长度上限与标记），便于日志/审计识别。
- 多批调用共享单表超时预算；`KNOWLEDGE_SCHEMA_TABLE_MAX_CALLS` 约束瞬时重试与格式反馈重试额度。
- 采样：已改为读已发布语义快照（`latest_published_snapshot` + `top_k[:5]` 截断），
  无现场采样长查询，`statement_timeout` 项不再适用；快照缺失/损坏时改为记
  warning 并继续深化（当前静默零样本）。

### R5 断点与增量

- 候选 source 持久化 `enrich_attempts` / `enrich_last_error` / `enrich_next_retry_at`；
  `_pending_tables` 跳过 `next_retry_at > now` 的条目（退避水位）。
- 任务状态增加 `resume_token`（generation）与 `phase`；重试只处理 pending。
- 新增只重试失败表入口（复用 `submit` + `only_failed` 参数）。

### R6 部分成功状态

- 状态机：`running → complete | partial | timeout | cancelled | failed`。
  部分表失败 → `partial`（不再伪装 `complete`）。
- `failed_tables` 保留表名 + 分类原因；运维可按状态筛选。

### R7 熔断

- 连续 N 张表（`KNOWLEDGE_SCHEMA_BREAKER_THRESHOLD`，默认 5）同类持久错误
  （如 `permission_denied` / `connection_failed`）→ 提前终止，状态 `failed`，
  error 说明「疑似凭证/连接问题，已熔断，检查后重试」。
- 熔断不作用于「输出格式」类单表失败。

### R8 可观测

- 单表指标：耗时、尝试次数、失败分类、prompt 字符数、token（若客户端返回）。
- 任务汇总：成功/失败/跳过/截断计数、总耗时、重试率。
- 接入现有日志与 `stdout_trace` 约定（LLM 面输出体量打点），不新增静默通道。

### R9 L1 规模优化

- 预取既有资产标题/指纹映射，批量判定冲突（消除逐候选 `list_assets()` 扫描）；
- 表枚举分页/上限（`KNOWLEDGE_SCHEMA_TABLES_MAX`，默认 1000）并跳过系统表；
- 大表（列数超阈值）先按 `_classify` 规则过滤再取元数据，减少反射开销。
- **契约说明**：`derive_candidates` 返回的 `tables_scanned` 当前语义 = **枚举到的表数**
  （`len(names) - len(failed)`，即使 total_cap 提前 break 也不扣减）；NFR-S2 锁定该语义。
  若 R9 改为「实际反射过的表数」，需同步更新 NFR-S2 与调用方。

### R10 安全与幂等

- 失败的表**不得**标记 `enriched`；不得写权威术语（只写候选）；
- 指纹幂等与 `extractor_version` 保持；重试不产生重复候选；
- 自动发布只消费本表成功且 `applied` 的候选。

---

## 4. 用例设计（NFR-T* 超时 / NFR-S* 规模）

> 预期状态：**红** = 需要 R1–R9 实现后转绿；**绿** = 现状已满足的回归守门。
> 测试文件：`test_knowledge_schema_enrichment_timeout.py`、
> `test_knowledge_schema_enrichment_scale.py`（均在 `tests/unit_tests/dataagent/`）。

### 4.1 超时用例（NFR-T）

| ID | 场景 | 期望 | 预期 |
|---|---|---|---|
| NFR-T1 | 单表 LLM 耗时超过单表预算（0.1s） | 该表记 `timeout` 失败，下一张表继续，总耗时 < 慢表时长 | 红（无单表超时） |
| NFR-T2 | 多张慢表 + 任务预算 | 任务在「预算 + 一张表」内结束，状态 `timeout`，已完成表保留 | 绿（现有任务级超时） |
| NFR-T3 | 快照读取抛 TimeoutError | 该表失败分类 `timeout`，其他表不受影响 | 绿（单表隔离） |
| NFR-T4 | LLM 瞬时超时后恢复 | 重试后该表成功，候选标记 `enriched` | 红（无瞬时重试） |
| NFR-T5 | 重试退避 | 两次重试之间发生递增延迟（含抖动），不立即重打 | 红（无退避） |
| NFR-T6 | 连续权限错误熔断 | 尝试表数 < 总表数，状态 `failed`，error 含熔断说明 | 红（无熔断） |
| NFR-T7 | 部分表失败 | 状态 `partial`（非 `complete`），`failed_tables` 非空 | 红（现为 complete） |
| NFR-T8 | 超时后重跑 | 只处理未 `enriched` 的表，不重复深 化 | 绿（pending 过滤） |
| NFR-T9 | 失败分类 | timeout / permission_denied / connection_failed 可区分 | 绿（`_public_error`） |
| NFR-T10 | 表间取消 | 状态 `cancelled`，已完成表保留，可续跑 | 绿（取消标记） |
| NFR-T11a | 并行执行 | `PARALLELISM=2`；每表恰好一次 LLM 调用、观察到的最大并发=2、`tables_done=tables_total` | 红（当前串行） |
| NFR-T11b | 快照重复时按物理表领取去重 | 两个 group 指向同一物理表 → 只调 1 次 LLM | 红（无领取锁） |

### 4.2 规模用例（NFR-S）

| ID | 场景 | 期望 | 预期 |
|---|---|---|---|
| NFR-S1 | 1000 列宽表 L1 派生 | 每表候选 ≤20，`cap_reached=true`，不崩溃 | 绿（`_TERM_PER_TABLE_CAP`） |
| NFR-S2 | 500 张表 L1 派生 | 总候选 ≤200（`KNOWLEDGE_SCHEMA_DERIVE_MAX`），`tables_scanned` 正确 | 绿（total_cap） |
| NFR-S3 | 超长列名/类型组 prompt | prompt 长度 ≤ `KNOWLEDGE_SCHEMA_PROMPT_MAX_CHARS`，并标记 `truncated` | 红（无显式预算） |
| NFR-S4 | 超大采样值/多行 | 快照 `top_k` 取样每列 ≤5 值、单值 ≤40 字符、敏感列不进样 | 绿（现有截断） |
| NFR-S5 | 100 张表 L2 深化（快 mock） | 全部处理完，`tables_done=tables_total`，无重复 | 绿（串行正确性） |
| NFR-S6 | 大表反射失败隔离 | 50 表中 5 张反射失败 → `ok=true`、`failed_tables=5` | 绿（单表隔离） |
| NFR-S7 | 200 候选 + 200 既有资产 L1 | **<5.0s** 完成（基线实测约 2.4s，阈值≈基线×2，防 O(N²) 退化） | 绿（基准） |
| NFR-S8 | 宽表采样内存边界 | 快照取样仅取 `top_k[:5]`、值 `[:40]` 截断 | 绿（采样约束） |

### 4.3 指标（实现后测量）

| 指标 | 目标 |
|---|---|
| 单表超时兜底率 | 100%（慢表不拖垮任务） |
| 瞬时错误恢复率 | ≥90%（重试后成功） |
| 任务部分成功率 | 可见（`partial` 状态） |
| 表多场景总时长 | 受 `parallelism × per-table` 约束，不再线性爆表 |
| prompt 超预算率 | 0（全部截断并标记） |

---

## 5. 分阶段落地

| 阶段 | 内容 | 对应用例 |
|---|---|---|
| RH1 | 单表超时 + `partial` 状态 + 失败分类 | NFR-T1/T2/T7/T9 |
| RH2 | 重试/退避 + 熔断 | NFR-T4/T5/T6 |
| RH3 | 提示词预算 + 快照缺失告警 + 大表保护 | NFR-S3/S4/S8、NFR-T3 |
| RH4 | 受控并行 + 规模优化（冲突批量、表上限） | NFR-S1/S2/S5/S6/S7 |
| RH5 | 可观测指标接入 | 全部用例的耗时/重试断言 |

---

## 6. 基线（2026-11-17）

| 指标 | 数值 |
|---|---|
| NFR 用例实例 | **22**（timeout 12 + scale 8 + parallel 2） |
| 红（待 RH1–RH4 实现） | **8**：NFR-T1/T4/T5/T6/T7/T11a/T11b、NFR-S3 |
| 绿（现状回归） | **14** |
| Collection / Import / Syntax 错误 | 0 |
| ruff | 通过 |
| 运行耗时 | ~9s（两个文件） |

**红 → 转绿对照**：

| 阶段 | 应转绿 |
|---|---|
| RH1 单表超时 + partial | NFR-T1、NFR-T7 |
| RH2 重试/退避 + 熔断 | NFR-T4、NFR-T5、NFR-T6 |
| RH3 提示词预算 | NFR-S3 |
| RH4 并行 + 表级领取 | NFR-T11a、NFR-T11b |
| RH5 可观测 | 保持绿 + 新增指标断言 |

> 错误类型统计中出现的 `PermissionError` / `TimeoutError` 是测试内**模拟异常**
> （熔断/重试场景），不是用例错误；6 条失败均为断言失败（AssertionError）。

复跑：

```bash
uv run pytest \
  tests/unit_tests/dataagent/test_knowledge_schema_enrichment_timeout.py \
  tests/unit_tests/dataagent/test_knowledge_schema_enrichment_scale.py \
  -q -p no:cacheprovider --no-cov
```
