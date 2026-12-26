# 知识库与文档入库

## 元信息

| 项 | 值 |
|---|---|
| 类型 | spec |
| 关联模块 | `dataswarm/knowledge/engine/knowledge/{documents,document_cleaning,extraction_admission,pdf_bounded_parser}.py` 及 `knowledge/` 其余模块 |
| 最近一次修订日期 | 2026-12-21 |
| 关联 feature | （暂无） |

## 范围 / 边界

本规约管：文档上传的 workspace 固定与挂载、文档清洗（PDF/DOCX/TXT/Markdown）、切块与抽取的批次 checkpoint、失败重试、抽取成本准入、有界解析与资源上限。

本规约不管：召回排序（S07）、报告（S09）、语义层发布（S05）、元库表结构（S11）。

## 不变量

1. 文档上传请求在 `FileReader` 前固定原 workspace，整批沿用；`KnowledgeApp` 按空间重挂载页面，列表响应同时检查挂载状态和请求序号；上传历史按空间存储，逐文件成功后通知原空间刷新。
2. 文档 HTTP 入口要求**显式 workspace**，不回落默认空间。
3. 文档入库在切块前统一经过 `knowledge/document_cleaning.py`：PDF 按页、DOCX 按段落诊断并由同一份规范正文重组结构；TXT/Markdown 严格解码，拒绝静默丢字节。
4. 空单元和强异常单元不进入抽取正文；文档级异常正文覆盖达到门槛才阻断。
5. 清洗策略版本进入 processing fingerprint；字节相同但处理策略变更时会重新入库。
6. 抽取按顶层批次保存 checkpoint（`knowledge/documents.py`）；失败重跑保留已落库候选 ID，重置本轮错误及无效候选记录，所有拆分叶子吸收后才结算批次状态；任何叶子失败仍可重跑，成功后清除旧失败状态，候选 ID 去重。
7. 抽取成本由 `knowledge/extraction_admission.py` 与执行共用初始分批逻辑，扣除已完成 checkpoint；多文档按去重后待执行批次总和准入。
8. 准入阈值：`estimated_batches <= 200` 自动允许；`201..2000` 返回 `409 confirmation_required`，用户明确确认服务端 HMAC 指纹后才入队；`>2000` 返回 `extraction_scope_too_large`，要求外部截取章节/页区间或拆分文件（本期无范围选择器）。
9. HMAC 指纹绑定空间、版本集合、实际批次内容/配置及待执行 checkpoint；配置或范围变化重新确认；worker 与同步执行边界都复验。阈值只控制初始批次数，重试和截断拆分仍会增加调用。
10. 资源上限：原文件 30 MiB、JSON 请求体 42 MiB；DOCX 目录与流式真实展开分别检查 100 MiB / 10,000 成员；正文 UTF-8 上限 20 MiB；主 XML 正文在常规解析前检查。
11. PDF 经 `knowledge/pdf_bounded_parser.py` 独立进程：压缩流有界解码累计 100 MiB，逐页检查正文，另有 1 GiB 地址空间（平台支持时）与 120 秒解析上限；损坏或不支持的解码拒绝，**不能走无界修复回退**。
12. 清洗过程与降级细节仅保留在后端审计数据中，**不投影到文档列表**；前端只展示抽取状态和确实阻断用户操作的错误。

## 接口契约

- `knowledge/documents.py`：顶层批次 checkpoint、候选 ID 去重、重跑与批次结算。
- `knowledge/document_cleaning.py`：统一清洗入口（PDF 分页 / DOCX 分段 / TXT·Markdown 严格解码），输出规范正文 + 清洗版本。
- `knowledge/extraction_admission.py`：初始分批与成本准入、HMAC 指纹。
- `knowledge/pdf_bounded_parser.py`：独立进程有界 PDF 解析。
- 文档 HTTP 入口：显式 workspace、上限校验、上传历史按空间存储。
- `knowledge/schema_candidates.py`：从数据结构派生候选，不调用模型。L1 只为可静态识别的时间维度列生成占位术语候选；普通文本列不生成占位，是否有业务含义由 L2 模型基于表结构与样例判断，模型给出定义时才创建候选。像业务对象的表（有标识列，除标识和技术列之外至少一列有业务含义，表名不像临时、备份、日志或归档表）另生成一条绑定到整张表的候选（`rule=entity`，来源只有表）。数据源配置 `derive_entities` 控制是否派生，默认开启。模型在同一次逐表调用里为它命名并给出定义；没有定义的候选保留模板原文，不自动发布。
- `knowledge/schema_enrichment.py`：逐表深化按 `KNOWLEDGE_SCHEMA_PROMPT_MAX_CHARS` 预算把列拆成多批调用模型，任何列都不因超预算被丢弃；单批内按样本、列名/类型顺序降级并标记 `truncated`。

## 数据结构 / 状态机

- 文档处理：上传 → 清洗 → 切块 → 抽取（批次 checkpoint）→ 候选落库 → 发布。
- checkpoint：按顶层批次保存候选 ID 与错误；重跑保留候选、重置本轮错误。
- 准入结果：`allowed` / `confirmation_required(409)` / `extraction_scope_too_large`。
- 处理指纹：含清洗策略版本。
- 表级实体候选：待审核 → 模型给出定义且没有歧义时自动发布，或经人工评审发布；没有定义的停留在待审核。发布后的术语在本体工作台中读取为实体（S05）。
- 个人版手工知识修订：published/outdated 的规则、映射、示例可 clone 新 candidate，原定义不可变；新候选通过现有门禁后同事务退役明确 supersedes 的生效版本，避免先停用旧版本导致空档。IN/NOT IN 条件要求非空数组，其他比较要求标量。工作台保存范围与 payload 使用同一知识更新边界。

## 与其它 spec 的关系

- 上游：S11 定义文档/知识表；S08 定义 workspace 与源归属。
- 下游：S07 召回消费抽取候选；S05 知识派生在最终写入前核验源代际。
- 关联：S14 前端只展示抽取状态与阻断错误。
