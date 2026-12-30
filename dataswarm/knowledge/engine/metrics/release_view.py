# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Read-only metric projection for the management graph; queries use metrics.service."""
from __future__ import annotations

from dataclasses import dataclass

from ..release import reader
from .model import (
    Binding,
    ConceptMapping,
    MetricDef,
    MetricRevision,
)
from .store.bindings import _row_to_binding
from .store.concept_maps import _row_to_mapping
from .store.defs import _row_to_def
from .store.revisions import _row_to_revision


@dataclass(frozen=True)
class Bundle:
    """一个 Release 内容快照里与指标相关的对象（已转成引擎模型）。"""

    release_id: str
    defs: dict[str, MetricDef]
    revisions: dict[str, MetricRevision]
    bindings: dict[str, list[Binding]]
    concept_maps: dict[str, list[ConceptMapping]]


def bundle(workspace_id: str, release_id: str) -> Bundle:
    """Load the metric-related objects of one release content document."""
    content = reader.load(workspace_id, release_id)
    assets = content.get("assets") or {}
    defs = {definition.metric_key: definition
            for definition in (_row_to_def(row) for row in assets.get("metric_defs") or [])}
    revisions = {revision.revision_id: revision
                 for revision in (_row_to_revision(row) for row in assets.get("metric_revisions") or [])}
    bindings: dict[str, list[Binding]] = {}
    for row in assets.get("metric_bindings") or []:
        binding = _row_to_binding(row)
        bindings.setdefault(binding.revision_id, []).append(binding)
    maps: dict[str, list[ConceptMapping]] = {}
    for row in assets.get("metric_concept_map") or []:
        mapping = _row_to_mapping(row)
        maps.setdefault(mapping.revision_id, []).append(mapping)
    return Bundle(
        release_id=release_id, defs=defs, revisions=revisions,
        bindings=bindings, concept_maps=maps,
    )


def published_revision(bundle: Bundle, metric_key: str) -> MetricRevision | None:
    """Return the revision of ``metric_key`` that this release pins as published."""
    definition = bundle.defs.get(metric_key)
    if definition is None or not definition.current_revision_id:
        return None
    revision = bundle.revisions.get(definition.current_revision_id)
    if revision is None or revision.status != "published":
        return None
    return revision
