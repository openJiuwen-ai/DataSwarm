# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""metrics/semantic_link/ —— 语义层读链（快照供给 → 打分 → schema 合并 → 上下文）。

原 ``metrics/semantic_link.py``（1020 行）保守拆分：快照供给 / 打分 /
schema 合并三块出包文件，其余原地（core.py）；本 ``__init__`` re-export
全部符号保持 ``semantic_link.X`` 与 ``from .semantic_link import X`` 两种
消费形态兼容（含测试 patch 面的私有符号 ``snapshot_index`` /
``lexical_schema_hits`` / ``emb_schema_hits`` / ``node_attributes``）。

patch 语义保留（store 拆包同一纪律）：``schema_recall`` 与
``metric_table_scores`` 体内的互调（``search_terms`` / ``lexical_schema_hits``
/ ``emb_schema_hits``）经包门面运行期解析——外部对 ``semantic_link.X``
的 monkeypatch 在这些入口内同样生效（test_analysis_shortcut / recall 实证
依赖该语义）。
"""
from .core import (
    SCHEMA_PROPAGATION as SCHEMA_PROPAGATION,
    SCHEMA_PROPAGATE_LIMIT as SCHEMA_PROPAGATE_LIMIT,
    SCHEMA_PROPAGATE_MIN as SCHEMA_PROPAGATE_MIN,
    SemanticContext,
    anchor_to_snapshot as anchor_to_snapshot,
    binding_to_snapshot as binding_to_snapshot,
    _dependency_fields as _dependency_fields,
    _join_touches as _join_touches,
    _lineage_touches as _lineage_touches,
    _metric_key_of as _metric_key_of,
    _physical_bindings as _physical_bindings,
    _revision_for as _revision_for,
    _snapshot_table as _snapshot_table,
    _sorted_dependencies as _sorted_dependencies,
    _table_name_of_endpoint as _table_name_of_endpoint,
    _warn as _warn,
    build_exploration_subgraph,
    build_semantic_context,
    context_digest,
    ensure_semantic_refs,
    propagate_to_metrics,
)
from .schema_merge import (
    SchemaHit,
    emb_schema_hits as emb_schema_hits,
    lexical_schema_hits as lexical_schema_hits,
    _merge_schema_hits as _merge_schema_hits,
    node_attributes as node_attributes,
    _resolve_column_node_id as _resolve_column_node_id,
    _resolve_table_node_id as _resolve_table_node_id,
    snapshot_index as snapshot_index,
    schema_recall,
)
from .scoring import (
    EXACT_BONUS as EXACT_BONUS,
    SCHEMA_COMMENT_SCORE as SCHEMA_COMMENT_SCORE,
    SCHEMA_LABEL_SCORE as SCHEMA_LABEL_SCORE,
    _match_score as _match_score,
    _scoped_revisions as _scoped_revisions,
    metric_table_scores,
    search_terms,
)
from .snapshots import (
    SourceMapUnavailable as SourceMapUnavailable,
    SemanticRef,
    current_snapshots,
    load_snapshots,
    resolve_source_map,
    workspace_semantic_refs,
)

__all__ = [
    "SchemaHit", "SemanticRef", "SemanticContext",
    "resolve_source_map", "workspace_semantic_refs", "load_snapshots",
    "current_snapshots",
    "search_terms", "metric_table_scores",
    "schema_recall", "propagate_to_metrics",
    "ensure_semantic_refs", "build_semantic_context", "context_digest",
    "build_exploration_subgraph",
]
