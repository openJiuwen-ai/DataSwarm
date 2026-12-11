# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""metrics/versioning/publish.py —— 发布状态机（publish_release 与投影、清单、校验和）（自 versioning.py 巨石按用例拆分，纯搬运）。

发布语义见包门面 docstring（versioning/__init__.py）。
"""
from __future__ import annotations

from dataclasses import replace
from typing import Any


from .. import store
from .ossie_import import _carry_over_term_maps
from ..errors import DefinitionError, MetricNotFound
from ..model import (
    METRIC_TYPE_ATOMIC,
    REVISION_PUBLISHED,
    REVISION_OUTDATED,
    RELEASE_DRAFT,
    RELEASE_PUBLISHED,
    Binding,
    ConceptMapping,
    MetricDef,
    MetricRevision,
    Release,
    canonical_json,
    sha256_of,
)


# ==========================================================================
# 发布
# ==========================================================================
def publish_release(
    workspace_id: str,
    revision_ids: list[str],
    *,
    label: str = "",
    published_by: str = "",
    require_binding_verified: bool = True,
    graph_adapter: Any = None,
) -> Release:
    """把一批修订发布成新 release 并投影到 Neo4j 指标图。

    Args:
        workspace_id: 工作空间。
        revision_ids: 参与发布的修订 ID。
        label: 发布说明。
        published_by: 发布人。
        require_binding_verified: 是否要求绑定已 ``verified``。首装演练可关。
        graph_adapter: Neo4j 图适配器（同事 ``SemanticaAdapter`` 协议）；
            None 从环境构造（``SEMANTICA_*``），单测注入 InMemory 替身。

    Returns:
        发布成功后的 :class:`~.model.Release`。Neo4j 不可用时返回的 release
        ``projection_status="failed"``（发布本身成功，可 reproject 重试）。

    Raises:
        MetricNotFound: 修订不存在。
        DefinitionError: 修订校验失败（缺表达式/绑定未 verified 等）。
    """
    from .. import graph_projection, semantic_link

    revisions = store.list_revisions_by_ids(revision_ids)
    found = {r.revision_id for r in revisions}
    missing = [rid for rid in revision_ids if rid not in found]
    if missing:
        raise MetricNotFound(f"修订不存在: {', '.join(missing)}")
    for rev in revisions:
        if rev.workspace_id != workspace_id:
            raise DefinitionError("修订不属于当前工作空间")
        if rev.status in {REVISION_OUTDATED, "retired"}:
            raise DefinitionError("过时或退役修订必须新建修订后重新发布")
        rev.validate()
        if rev.metric_type == METRIC_TYPE_ATOMIC and require_binding_verified:
            bindings = store.list_bindings(rev.revision_id)
            if not bindings or not all(b.verify_status == "verified" for b in bindings):
                raise DefinitionError(
                    f"修订 {rev.definition_ref} 的绑定未 verified，不能发布"
                    "（先 resolve 绑定或确认数据源别名）")

    defs_by_id = {d.metric_id: d for d in store.list_defs(workspace_id)}
    # 发布前补继承：被发布的修订若没有术语绑定，从该指标其他修订继承已确认的。
    # 闭掉顺序漏洞——「已发布 rev1 → 导入产生 rev2 草稿 → 此时绑定术语（落在
    # current=rev1）→ 发布 rev2」会让 rev2 没有绑定、链在分析侧断掉，而界面
    # 读 rev1 仍显示「已绑定」，断了也看不出来。
    for rev in revisions:
        metric_def = defs_by_id.get(rev.metric_id)
        if metric_def is not None:
            _carry_over_term_maps(workspace_id, metric_def.metric_key, rev.revision_id)
    closure = _publication_closure(workspace_id, revisions)
    bindings_by_revision = {rev.revision_id: store.list_bindings(rev.revision_id) for rev in closure}
    for bindings in bindings_by_revision.values():
        if any(b.verify_status == "failed" for b in bindings):
            raise DefinitionError("物理绑定已失效，请重新绑定后发布新修订")
    confirmed_maps = store.list_confirmed_maps(revision_ids)
    schema_warnings: list[str] = []
    semantic_refs = semantic_link.ensure_semantic_refs(workspace_id, bindings_by_revision, schema_warnings)
    # ensure_semantic_refs records failed facts; those facts must block publication.
    for rev in closure:
        bindings = store.list_bindings(rev.revision_id)
        if rev.metric_type == METRIC_TYPE_ATOMIC and (not bindings or
                any(b.verify_status != "verified" for b in bindings)):
            raise DefinitionError(f"修订 {rev.definition_ref} 的全部必需绑定须通过当前语义快照校验")
    _publication_closure(workspace_id, revisions)

    # 先建 release 行（draft），投影失败也留痕
    release_id = store.new_id("release")
    release = Release(
        release_id=release_id,
        workspace_id=workspace_id, label=label, status=RELEASE_DRAFT,
        revision_ids=tuple(revision_ids),
        checksum=_release_checksum(revisions, confirmed_maps),
        projection_graph=graph_projection.metrics_namespace(workspace_id),
        manifest=_release_manifest(semantic_refs, schema_warnings),
    )
    store.create_release(release)

    # Neo4j 投影：元数据库是真相源，投影失败只标 projection_status=failed
    # （可 reproject 重试），不回滚发布
    projection_outcome = _project_metric_graph(
        workspace_id, release, revisions, defs_by_id, bindings_by_revision,
        confirmed_maps, graph_adapter=graph_adapter)
    projection_status = projection_outcome["status"]
    error_code = projection_outcome.get("error_code", "")
    error_message = projection_outcome.get("error_message", "")

    # Commit eligibility, current pointers and the release together. Graph lag is
    # harmless because all readers return to this metadata authority.
    from dataswarm.knowledge.engine.common.meta_db import _connect, _exec, _fetch_one_dict, _is_sqlite_conn

    conn = _connect()
    try:
        sqlite = _is_sqlite_conn(conn)
        _exec(conn, "BEGIN IMMEDIATE" if sqlite else "START TRANSACTION")
        lock = "" if sqlite else " FOR UPDATE"
        for ref in sorted(semantic_refs, key=lambda item: item["source_id"]):
            source = _fetch_one_dict(conn, "SELECT binding_generation,current_snapshot_id,enabled FROM dw_datasources "
                                     "WHERE workspace_id=? AND source_id=?" + lock, (workspace_id, ref["source_id"]))
            snapshot = _fetch_one_dict(conn, "SELECT status FROM dw_semantic_snapshots WHERE snapshot_id=? "
                                       "AND source_id=?" + lock, (ref["snapshot_id"], ref["source_id"]))
            if (not source or not source["enabled"] or source["current_snapshot_id"] != ref["snapshot_id"]
                    or not snapshot or snapshot["status"] != "published"):
                raise DefinitionError("发布期间源身份或语义快照已变化，请重新校验")
        for rev in closure:
            if lock:
                _fetch_one_dict(conn, "SELECT revision_id FROM dw_metric_revisions WHERE revision_id=?" + lock,
                                (rev.revision_id,))
            current = store.get_revision(rev.revision_id, conn=conn)
            if current is None or current.status in {"outdated", "retired"}:
                raise DefinitionError("发布期间修订已过时，请新建修订")
            if any(binding.verify_status != "verified" for binding in store.list_bindings(rev.revision_id, conn=conn)):
                raise DefinitionError("发布期间物理绑定已失效")
        _publication_closure(workspace_id, revisions, conn=conn)
        for rev in revisions:
            store.update_revision_status(rev.revision_id, REVISION_PUBLISHED, conn=conn)
            store.set_current_revision(rev.metric_id, rev.revision_id, conn=conn)
        store.revoke_other_releases(workspace_id, release.release_id, conn=conn)
        store.update_release(
            release.release_id, conn=conn, status=RELEASE_PUBLISHED, projection_status=projection_status,
            error_code=error_code or None, error_message=error_message or None,
            projected_at=store._now() if projection_status == "published" else None,
            published_at=store._now(), published_by=published_by or "")
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    return replace(
        release, status=RELEASE_PUBLISHED, projection_status=projection_status,
        published_by=published_by or "")


def _publication_closure(workspace_id: str, revisions: list[MetricRevision], *, conn: Any = None) -> list[MetricRevision]:
    """Validate required dependencies, cycles and the single-source calculation boundary."""
    by_key = {}
    for rev in revisions:
        definition = store.get_def(rev.metric_id, conn=conn)
        if definition is None or definition.workspace_id != workspace_id or definition.status == "archived":
            raise DefinitionError("指标不存在、已归档或不属于当前工作空间")
        if definition.metric_key in by_key:
            raise DefinitionError("一次发布不能包含同一指标的多个修订")
        by_key[definition.metric_key] = rev
    visited: dict[str, set[str]] = {}
    active: set[str] = set()
    closure: dict[str, MetricRevision] = {}

    def visit(key: str) -> set[str]:
        if key in active:
            raise DefinitionError(f"指标依赖成环: {key}")
        if key in visited:
            return visited[key]
        rev = by_key.get(key)
        if rev is None:
            definition = store.get_def_by_key(workspace_id, key, conn=conn)
            rev = (store.get_revision(definition.current_revision_id, conn=conn)
                   if definition and definition.current_revision_id else None)
            if (definition and definition.status == "archived") or (rev and rev.status != REVISION_PUBLISHED):
                rev = None
        if rev is None:
            raise DefinitionError(f"依赖指标未发布或已过时: {key}")
        active.add(key)
        refs = {binding.datasource_ref for binding in store.list_bindings(rev.revision_id, conn=conn)}
        for dependency in rev.dependencies:
            refs.update(visit(dependency))
        if len(refs) > 1 or "" in refs:
            raise DefinitionError(f"指标计算闭包必须是单源且已绑定: {key}")
        active.remove(key)
        visited[key] = refs
        closure[rev.revision_id] = rev
        return refs

    for key in by_key:
        visit(key)
    return list(closure.values())


def _project_metric_graph(
    workspace_id: str,
    release: Release,
    revisions: list[MetricRevision],
    defs_by_id: dict[str, MetricDef],
    bindings_by_revision: dict[str, list[Binding]],
    confirmed_maps: list[ConceptMapping],
    *,
    graph_adapter: Any,
) -> dict:
    """执行 Neo4j 投影并消化一切失败（返回 status/error_*，不抛）。"""
    from .. import graph_projection, semantic_link

    try:
        adapter = graph_adapter
        if adapter is None:
            from ...semantic.semantica import from_environment, graph_projection_enabled

            if not graph_projection_enabled():
                # 开关关：刻意未做投影（非失败）——failed + reprojects 修复入口留给
                # 真故障；与 glossary「未配置算 skipped」同语义，监控可区分
                # 「预期降级」与「需要修复」
                return {"status": "skipped", "reason": "graph_projection_disabled"}
            adapter = from_environment()
        _refs, snapshots = semantic_link.current_snapshots()
        graph_projection.publish_metric_graph(
            workspace_id, release, revisions, defs_by_id, bindings_by_revision,
            confirmed_maps, _supersedes_map(workspace_id, revisions),
            snapshots, adapter=adapter)
        return {"status": "published"}
    except Exception as exc:  # noqa: BLE001 —— 投影失败不阻断发布（真相源=元数据库）
        return {"status": "failed",
                "error_code": getattr(exc, "code", "PROJECTION_FAILED"),
                "error_message": f"{type(exc).__name__}: {exc}"[:1000]}


def now_revisions_published(revision_ids: list[str]) -> None:
    """把修订状态推进到 published。"""
    for revision_id in revision_ids:
        store.update_revision_status(revision_id, REVISION_PUBLISHED)


def get_release_revisions(release: Release) -> list[MetricRevision]:
    """取 release 内的全部修订。"""
    return store.list_revisions_by_ids(list(release.revision_ids))


def _release_manifest(
    semantic_refs: list[dict[str, str]], schema_warnings: list[str],
) -> dict:
    """release manifest：钉定语义快照 refs 与绑定校验警告（深集成结构）。"""
    manifest: dict = {"semantic_refs": semantic_refs}
    if schema_warnings:
        manifest["schema_warnings"] = list(schema_warnings)
    return manifest


def _release_checksum(revisions: list[MetricRevision], confirmed_maps: list[ConceptMapping]) -> str:
    """release 级校验和：修订哈希 + 确认映射的规范化摘要。"""
    payload = {
        "revisions": sorted(r.definition_hash for r in revisions),
        "confirmed_maps": sorted(
            f"{m.revision_id}|{m.relation_type}|{m.target_ref}" for m in confirmed_maps),
    }
    return sha256_of(canonical_json(payload))


def _supersedes_map(workspace_id: str, revisions: list[MetricRevision]) -> dict[str, str]:
    """为每个修订找上一个 published 修订的 definition_ref（版本链）。

    单节点投影形态下版本链是节点属性 ``supersedesRef``（metric IRI 跨 release
    稳定，supersedes 边会退化成自环）；``workspace_id`` 保留以维持调用签名。
    """
    out: dict[str, str] = {}
    for rev in revisions:
        for prev in store.list_revisions(rev.metric_id):
            if prev.revision_id == rev.revision_id or prev.status != REVISION_PUBLISHED:
                continue
            if prev.revision_no < rev.revision_no:
                out[rev.revision_id] = prev.definition_ref
    return out


def _key_of(rev: MetricRevision) -> str:
    """从 definition_ref 还原 metric_key。"""
    ref = rev.definition_ref or ""
    if "@" in ref:
        head = ref.split("@", 1)[0]
        parts = head.split(":")
        if len(parts) >= 4:
            return ":".join(parts[3:])
    return ref
