# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""metrics/store/ —— ``dw_metric_*`` 七表的 CRUD（按实体拆分的包门面）。

原 ``metrics/store.py`` 巨石（1370 行）按七实体拆分为子模块；本 ``__init__``
re-export 全部公开符号——``from .store import X`` 与 ``from ..metrics import store``
两种消费形态的兼容面（含 ``_tokenize``：semantic_link 跨模块复用其分词口径）。

连接层沿用 ``metrics/db.py`` 的惯例：走系统元数据库（``orchestration.db._connect``），
占位符统一写 ``?``，由 ``_exec`` 按连接类型自动适配 sqlite/MySQL。

所有写函数都接受可选 ``conn``：发布流程需要在同一连接上原子地写
release + 改修订状态 + 记录投影结果，不传则各自开连接。
"""
from dataswarm.knowledge.engine.common.meta_db import _now as _now

from ..model import ConceptMapping as ConceptMapping, as_list as as_list
from ._db import _commit_if_own as _commit_if_own, _conn_or as _conn_or, new_id
from .bindings import (
    create_binding,
    delete_bindings_for_revision,
    list_bindings,
    narrow_candidate_binding,
    rebind_datasource_refs,
    update_binding_status,
)
from .concept_maps import (
    create_concept_map,
    delete_concept_map,
    delete_concept_maps_for_revision,
    find_concept_map,
    get_concept_map,
    list_concept_maps,
    list_concept_maps_by_target,
    list_confirmed_maps,
    set_concept_map_status,
)
from .defs import (
    _DEF_SORT_COLUMNS as _DEF_SORT_COLUMNS,
    _tokenize as _tokenize,
    create_def,
    delete_def,
    get_def,
    get_def_by_key,
    list_defs,
    list_defs_page,
    search_defs,
    set_current_revision,
    touch_def,
    update_def,
)
from .query_log import (
    get_query,
    list_queries,
    log_query,
    update_query_feedback,
)
from .releases import (
    create_release,
    get_active_release,
    get_release,
    get_release_or_raise,
    list_releases,
    revoke_other_releases,
    update_release,
)
from .revisions import (
    _REV_COLS as _REV_COLS,
    create_revision,
    delete_revisions_for_metric,
    find_revision_by_hash,
    get_revision,
    get_revision_or_raise,
    list_effective_published,
    list_revisions,
    list_revisions_by_ids,
    next_revision_no,
    published_revision,
    published_revision_of,
    revision_outdated_details as revision_outdated_details,
    update_revision_status,
)
from .verified_sql import (
    bump_verified_sql_hit,
    create_verified_sql,
    find_verified_sql,
    has_verified_sql_for,
    list_verified_sql,
    revoke_verified_sql_for_source,
)

__all__ = [
    "new_id",
    "create_def", "get_def", "get_def_by_key", "list_defs", "list_defs_page",
    "update_def", "delete_def", "touch_def", "set_current_revision",
    "search_defs",
    "create_revision", "get_revision", "get_revision_or_raise",
    "published_revision", "published_revision_of", "list_effective_published",
    "list_revisions", "list_revisions_by_ids", "next_revision_no",
    "update_revision_status", "find_revision_by_hash",
    "delete_revisions_for_metric",
    "create_binding", "list_bindings", "update_binding_status", "narrow_candidate_binding",
    "rebind_datasource_refs", "delete_bindings_for_revision",
    "create_release", "get_release", "get_release_or_raise",
    "get_active_release", "list_releases", "update_release",
    "revoke_other_releases",
    "create_concept_map", "list_concept_maps", "list_confirmed_maps",
    "find_concept_map", "list_concept_maps_by_target", "delete_concept_map",
    "get_concept_map", "set_concept_map_status",
    "delete_concept_maps_for_revision",
    "log_query", "list_queries", "update_query_feedback", "get_query",
    "create_verified_sql", "find_verified_sql", "bump_verified_sql_hit",
    "list_verified_sql", "has_verified_sql_for", "revoke_verified_sql_for_source",
]
