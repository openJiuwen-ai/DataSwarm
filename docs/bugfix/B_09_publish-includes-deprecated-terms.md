# 软删除的术语仍被发布口径采集，删除后计数不变且与消费口径矛盾

## 元信息

| 项 | 值 |
|---|---|
| 日期 | 2026-12-28 |
| 严重程度 | 中（发布内容与计数包含已删资产，与口径声明矛盾；用户实测发现） |
| 范围 | `dataswarm/knowledge/engine/release/content.py`（glossary_terms 采集） |
| 测试基线 | `uv run pytest tests/unit_tests/knowledge_engine/v1/test_edke_v1_releases.py -q`（22 项，含新增 `test_publish_excludes_deprecated_terms`） |
| 关联 spec | [S_18](../specs/S_18_ontology-release-model.md)（采集口径已同步修订） |

## 现象

用户在草稿删除一个术语（商品交易总额）后：

1. 工作台发布对话框的「发布口径」计数不变（术语与指标仍 8），validate 的 `glossary_terms` 仍是 5 行——删除前后数字相同；
2. 版本图与活图上该术语节点已消失（消费侧正常过滤），同一批资产在「计数」与「显示」两侧口径不一致。

## 根因

术语删除是**软删除**：`glossary/db.py` 只把 `dw_ontology_terms.status` 置为 `deprecated`，行保留。而 Release 内容采集（`content.build_content`）对 `glossary_terms` 分节是 `SELECT * FROM dw_ontology_terms`——**无状态过滤**，deprecated 行照常进发布内容、计数与逻辑 digest。消费侧（`release_graph` 装配、`glossary.release_view.terms()` 默认）都只认 `active`，于是：发布材料含已删术语、图上不显示、计数声明「只含已发布口径」却数着已删行。S18 原采集口径写「术语……全行」，契约本身漏了软删除语义，实现忠实执行了缺口契约。

## 决策

- 采集侧补过滤：`glossary_terms` 只收 `status='active'`，与消费侧逐字一致（版本图装配同条件）；S18 采集口径句同步修订。
- 只改这一处分节：`metric_*`/`knowledge_*` 分节本就有 `published`/`verified` 等正式口径过滤，无同类缺口；`physical_associations` 的孤儿绑定风险（资产 deprecated 后绑定行残留）记入 F_42 已知遗留，metric-demo 实空间无实例，不在本轮扩大修改。

## 拒绝的方案

- **在消费侧（版本图/图装配）继续过滤、发布照收全行**：现状即此，发布材料与显示口径永久不一致，digest 永远含已删内容，且发布口径计数无法反映真实资产。
- **物理删除术语行**：glossary 软删除承载历史与可恢复语义（sync/对账依赖），为发布计数改删除语义不成比例。

## 验证

- `uv run pytest tests/unit_tests/knowledge_engine/v1/test_edke_v1_releases.py -q`（22 项全过，新增用例断言 validate 与 publish 的 `glossary_terms` 计数都不含 deprecated 行）。
- 实空间复测：metric-demo 的 `working-copy:validate` 从 `glossary_terms=5` 变为 4（发布口径「术语与指标」8→7，与图上 4 个术语类节点 + 3 行指标材料行吻合）。

## 已知遗留

- physical_associations 分节不校验资产行状态：资产被软删除后其绑定行若残留，仍会计入「关系」分组（当前 glossary 删除路径不清理绑定行；见 F_42 已知遗留）。
