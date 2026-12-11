# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""metrics/versioning/ossie_import.py —— Ossie 导入（import_ossie 与术语映射结转）（自 versioning.py 巨石按用例拆分，纯搬运）。

发布语义见包门面 docstring（versioning/__init__.py）。
"""
from __future__ import annotations

from dataclasses import replace
from typing import Any


from .. import ossie as ossie_mod
from .. import store
from ..errors import QueryPlanError
from .term_binding import RELATION_MEASURES_CONCEPT, resolve_term_ref
from ..model import (
    MAP_CONFIRMED,
    REVISION_CANDIDATE,
    ConceptMapping,
    MetricDef,
    MetricRevision,
    Binding,
)


# ==========================================================================
# 导入
# ==========================================================================
def import_ossie(
    text: str,
    workspace_id: str,
    *,
    fmt: str = "yaml",
    target_db_type: str = "",
    datasource_resolver: Any = None,
    source_id: str = "",
    source_bindings: dict[str, str] | None = None,
) -> dict:
    """解析 Ossie 语义模型并落库为 candidate 修订 + 绑定 + 候选映射。

    幂等：同一 ``definition_hash`` 已存在时返回既有修订，不重复建行。

    Args:
        text: Ossie YAML/JSON 原文。
        workspace_id: 归属工作空间。
        fmt: ``"yaml"`` 或 ``"json"``。
        target_db_type: 目标业务库类型，决定表达式方言偏好。
        datasource_resolver: ``alias -> db_ref`` 解析器；None 用默认（查 dw_datasources）。
        source_id: 单逻辑源模型的显式物理源覆盖。
        source_bindings: 逻辑源声明到当前工作空间源 ID 的映射。

    Returns:
        ``{"revisions": [...], "bindings": [...], "candidate_mappings": [...],
        "created": bool}``。
    """
    model = ossie_mod.parse_ossie(text, fmt=fmt)
    dataset_bindings = None
    dataset_db_types = None
    if datasource_resolver is None:
        from ..import_sources import resolve_import_sources

        dataset_bindings, dataset_db_types = resolve_import_sources(
            model, workspace_id, source_id=source_id,
            source_bindings=source_bindings, target_db_type=target_db_type)
    keys = [model.metric_key_of(m) for m in model.metrics]

    # 指标身份（幂等：同 workspace 同 key 返回既有）
    defs: dict[str, MetricDef] = {}
    for metric, key in zip(model.metrics, keys):
        defs[key] = store.create_def(
            workspace_id=workspace_id, metric_key=key,
            name=str(metric.extension.get("display_name") or key.split(".")[-1]),
            description=metric.description or "",
            owner=str(model.extension.get("owner") or ""),
        )

    revisions = ossie_mod.to_revisions(
        model, workspace_id, target_db_type=target_db_type,
        metric_id_resolver=lambda key: defs[key].metric_id,
        dataset_db_types=dataset_db_types)

    # 导入幂等：按 definition_hash（口径内容哈希，Phase 3c 起单一口径——
    # definition_payload 已不含 revision_no，同一定义二次导入哈希不变）
    created_any = False
    out_revisions: list[MetricRevision] = []
    carried: list[str] = []
    for rev, key in zip(revisions, keys):
        content_hash = rev.compute_definition_hash()
        existing = store.find_revision_by_hash(workspace_id, content_hash)
        if existing is not None:
            out_revisions.append(existing)
            continue
        rev = replace(rev, definition_hash=content_hash)
        rev.validate()
        store.create_revision(rev)
        # 口径改了是新修订，但「这个指标度量哪个业务概念」没变——已确认的
        # 术语绑定必须继承，否则每次重导入都静默丢绑定（分析入口随之失效）
        carried.extend(_carry_over_term_maps(workspace_id, key, rev.revision_id))
        created_any = True
        out_revisions.append(rev)
    revisions = out_revisions
    by_key = dict(zip(keys, revisions))

    bindings = ossie_mod.resolve_bindings(
        model, workspace_id, by_key,
        datasource_resolver=datasource_resolver if datasource_resolver is not None
        else ossie_mod.default_datasource_resolver(workspace_id),
        dataset_bindings=dataset_bindings)
    revalidate: dict[str, list[Binding]] = {}
    for index, binding in enumerate(bindings):
        existing_bindings = store.list_bindings(binding.revision_id)
        matching = next((old for old in existing_bindings
                         if (old.datasource_ref, old.source_table, dict(old.column_map))
                         == (binding.datasource_ref, binding.source_table, dict(binding.column_map))), None)
        if matching is not None:
            bindings[index] = matching
            if revisions[index].status == REVISION_CANDIDATE and matching.verify_status != "verified":
                revalidate[binding.revision_id] = [matching]
        elif (len(existing_bindings) == 1
              and existing_bindings[0].datasource_ref == binding.datasource_ref
              and existing_bindings[0].source_table == binding.source_table
              and binding.column_map.items() <= existing_bindings[0].column_map.items()):
            if revisions[index].status == REVISION_CANDIDATE:
                narrowed = store.narrow_candidate_binding(existing_bindings[0], binding.column_map)
                bindings[index] = narrowed
                revalidate[binding.revision_id] = [narrowed]
            else:
                # 发布后的历史依赖不因导入器升级就地改写。
                bindings[index] = existing_bindings[0]
        elif existing_bindings:
            raise QueryPlanError("同一指标修订已有不同物理绑定，请新建修订后重新绑定")
        else:
            store.create_binding(binding)
    binding_warnings: list[str] = []
    if revalidate:
        from .. import semantic_link

        semantic_link.ensure_semantic_refs(workspace_id, revalidate, binding_warnings)

    candidates = ossie_mod.candidate_mappings(model, workspace_id, by_key)
    unresolved: list[str] = []
    stored_candidates: list[ConceptMapping] = []
    for mapping in candidates:
        if mapping.relation_type == RELATION_MEASURES_CONCEPT:
            # 自由文本 → term_id 在**写侧**解析：下游（图投影/分析图补全）只处理
            # term_id 一种形态；解析不到就留原文并标 unresolved——让「名字没对上」
            # 在导入时就暴露给人，而不是等发布时在投影里静默退化成孤立概念节点
            term = resolve_term_ref(mapping.target_ref)
            if term is not None:
                mapping = replace(
                    mapping, target_ref=str(term.get("term_id") or mapping.target_ref),
                    evidence=f"{mapping.evidence}；解析到术语「{term.get('name')}」")
            else:
                unresolved.append(mapping.target_ref)
                mapping = replace(
                    mapping,
                    evidence=f"{mapping.evidence}；术语库未命中（unresolved，确认后也连不出图边）")
        # 同组重复（重导入同一定义）→ 不重复建行
        if store.find_concept_map(
                mapping.revision_id, mapping.relation_type, mapping.target_ref) is not None:
            continue
        store.create_concept_map(mapping)
        stored_candidates.append(mapping)

    return {
        "revisions": [r.definition_ref for r in revisions],
        "bindings": [b.binding_id for b in bindings],
        "candidate_mappings": [m.mapping_id for m in stored_candidates],
        "carried_term_maps": carried,
        "unresolved_concepts": unresolved,
        "created": created_any,
        "binding_warnings": binding_warnings,
    }


def _carry_over_term_maps(
    workspace_id: str, metric_key: str, new_revision_id: str
) -> list[str]:
    """新修订继承上一修订已确认的 ``measuresConcept`` 绑定。

    上一修订 = 当前生效修订，没有就取除新修订外的最新一版（覆盖「导入后
    先绑术语、还没发布就改口径重导入」的情形）。

    Args:
        workspace_id: 工作空间。
        metric_key: 指标 key。
        new_revision_id: 刚建的新修订。

    Returns:
        继承产生的 mapping_id 列表（无可继承时空列表）。
    """
    metric = store.get_def_by_key(workspace_id, metric_key)
    if metric is None:
        return []
    previous_id = metric.current_revision_id or ""
    if not previous_id or previous_id == new_revision_id:
        previous_id = next(
            (rev.revision_id for rev in store.list_revisions(metric.metric_id)
             if rev.revision_id != new_revision_id), "")
    if not previous_id:
        return []
    carried: list[str] = []
    for mapping in store.list_concept_maps(previous_id, status=MAP_CONFIRMED):
        if mapping.relation_type != RELATION_MEASURES_CONCEPT:
            continue
        if store.find_concept_map(
                new_revision_id, mapping.relation_type, mapping.target_ref) is not None:
            continue
        copied = replace(
            mapping, mapping_id=store.new_id("map"), revision_id=new_revision_id,
            evidence=f"{mapping.evidence}；随新修订继承（口径变更不改变所度量的业务概念）")
        store.create_concept_map(copied)
        carried.append(copied.mapping_id)
    return carried


