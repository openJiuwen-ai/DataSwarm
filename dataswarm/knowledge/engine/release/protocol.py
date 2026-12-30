# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Version 2 semantic Release content protocol.

This module is deliberately independent from metadata-table row shapes.  A v2
Release is a portable semantic document; Workspace and physical binding data
are represented only by ``physical_contract`` and are resolved locally.
"""
from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from typing import Any

FORMAT_VERSION = 2
PROTOCOL = "dataswarm.semantic-release.v2"
RELEASE_PREFIX = "rel_"

TOP_LEVEL_KEYS = (
    "format_version",
    "protocol",
    "terms",
    "entities",
    "relations",
    "joins",
    "metrics",
    "knowledge",
    "views",
    "physical_contract",
)
PHYSICAL_KEYS = ("source", "database", "table", "column", "logical_type")
_FORBIDDEN_KEYS = frozenset({
    "workspace_id", "db_ref", "datasource_ref", "physical_key", "credential_ref",
    "snapshot_id", "schema_snapshot_id", "current_snapshot_id", "binding_generation",
    "resolved_snapshot_id", "resolved_generation", "source_release_id", "source_digest",
    "snapshot_ids", "generation", "physical_version", "physical_id", "source_id", "source_ids",
    "table_id", "table_ids", "column_id", "column_ids", "identity_column_id", "join_node_id",
    "association_id", "target_id", "credential_version", "credentials", "password", "token",
    "verified_sql", "metric_verified_sql", "knowledge_documents", "document_path", "file_path",
    "ossie_raw", "definition_ref", "schema_fingerprint", "source_key", "physical_associations",
    "release_ids", "supersedes_release_id", "binding_id", "snapshot", "workspace", "connection_url",
})


class ProtocolError(ValueError):
    """A semantic Release document violates the v2 protocol."""


def _text(value: Any) -> str:
    return str(value or "").strip()


def _canonical(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                      default=str).encode("utf-8")


def canonical_document(document: Mapping[str, Any]) -> dict[str, Any]:
    """Return the digest view, excluding only the derived ``release_id`` field."""
    return {key: document.get(key, [] if key not in {"format_version", "protocol"} else "")
            for key in TOP_LEVEL_KEYS}


def canonical_bytes(document: Mapping[str, Any]) -> bytes:
    """Serialize a validated semantic Release document to canonical UTF-8 bytes.

    Args:
        document: Protocol document to serialize.
    Returns:
        Deterministic JSON bytes used by object storage and digest calculation.
    Raises:
        ProtocolError: If the document violates the semantic protocol.
    """
    _validate_structure(document)
    return _canonical(canonical_document(document))


def logical_digest(document: Mapping[str, Any]) -> str:
    """Calculate the SHA-256 digest of canonical semantic content.

    Args:
        document: Protocol document to hash.
    Returns:
        Lowercase hexadecimal SHA-256 digest.
    Raises:
        ProtocolError: If the document is invalid.
    """
    return hashlib.sha256(canonical_bytes(document)).hexdigest()


def release_id(document: Mapping[str, Any]) -> str:
    """Return the content-addressed Release identity for a semantic document.

    Args:
        document: Protocol document to identify.
    Returns:
        `rel_<digest>` identity string.
    Raises:
        ProtocolError: If the document is invalid.
    """
    return RELEASE_PREFIX + logical_digest(document)


def _ref(value: Mapping[str, Any]) -> dict[str, str]:
    ref = {key: _text(value.get(key)) for key in PHYSICAL_KEYS}
    if not ref["source"]:
        raise ProtocolError("physical reference 缺少 source")
    if ref["logical_type"] and not ref["column"]:
        raise ProtocolError("logical_type 必须属于列引用")
    if not any(ref[key] for key in ("database", "table", "column")):
        return {"source": ref["source"]}
    if not ref["table"]:
        raise ProtocolError(f"physical reference 缺少 table: {ref!r}")
    return {key: value for key, value in ref.items() if value}


def normalize_ref(value: Mapping[str, Any]) -> dict[str, str]:
    """Normalize one portable physical reference and reject local IDs."""
    if not isinstance(value, Mapping) or set(value) - set(PHYSICAL_KEYS) or not all(
            isinstance(v, str) and v == v.strip() for v in value.values()):
        raise ProtocolError("physical reference 字段非法")
    if any(_text(value.get(key)).startswith(prefix) for key in ("source", "table", "column")
           for prefix in ("tbl:", "col:", "view:", "ds:", "db:")):
        raise ProtocolError(f"Release physical reference cannot contain local node id: {value!r}")
    return _ref(value)


def _scan_forbidden(value: Any, path: str = "content") -> None:
    if isinstance(value, Mapping):
        for key, item in value.items():
            key_text = str(key)
            if key_text.lower() in _FORBIDDEN_KEYS:
                raise ProtocolError(f"Release content 包含禁止的环境字段: {path}.{key_text}")
            _scan_forbidden(item, f"{path}.{key_text}")
    elif isinstance(value, list):
        for index, item in enumerate(value):
            _scan_forbidden(item, f"{path}[{index}]")
    elif isinstance(value, str):
        text = value.strip()
        if text.startswith(("tbl:", "col:", "jp:", "view:", "ds:", "db:", "dataswarm:metric:",
                            "sqlite://", "mysql://", "postgresql://")):
            raise ProtocolError(f"Release content 含 local node id 或连接标识: {path}")
        if text.startswith(("{", "[")):
            try:
                parsed = json.loads(text)
            except (TypeError, ValueError):
                return
            _scan_forbidden(parsed, f"{path}<json>")


def _validate_refs(contract: Mapping[str, Any]) -> None:
    sources = contract.get("sources")
    if set(contract) != {"sources"} or not isinstance(sources, list):
        raise ProtocolError("physical_contract.sources 必须是数组")
    for source in sources:
        if not isinstance(source, Mapping) or set(source) != {"source", "refs"}:
            raise ProtocolError("physical_contract.sources 条目必须是对象")
        source_name = _text(source.get("source"))
        if not source_name:
            raise ProtocolError("physical_contract source 不能为空")
        refs = source.get("refs")
        if not isinstance(refs, list) or not refs:
            raise ProtocolError(f"physical_contract[{source_name}].refs 必须是数组")
        for item in refs:
            if not isinstance(item, Mapping):
                raise ProtocolError("physical_contract ref 必须是对象")
            normalized = normalize_ref(item)
            if normalized["source"] != source_name:
                raise ProtocolError("physical_contract source 与 ref.source 不一致")


def _validate_structure(document: Mapping[str, Any]) -> None:
    if not isinstance(document, Mapping):
        raise ProtocolError("Release content 必须是对象")
    if document.get("format_version") != FORMAT_VERSION:
        raise ProtocolError(f"不支持的 Release format_version: {document.get('format_version')!r}")
    if document.get("protocol") != PROTOCOL:
        raise ProtocolError(f"不支持的 Release protocol: {document.get('protocol')!r}")
    unknown = set(document) - set(TOP_LEVEL_KEYS) - {"release_id"}
    if unknown:
        raise ProtocolError(f"Release content 包含未知字段或禁止的环境字段: {sorted(unknown)}")
    for key in TOP_LEVEL_KEYS[2:]:
        if key not in document:
            raise ProtocolError(f"Release content 缺少 {key}")
        if not isinstance(document[key], Mapping if key == "physical_contract" else list):
            raise ProtocolError(f"Release content.{key} 类型非法")
    _scan_forbidden(canonical_document(document))
    _validate_refs(document["physical_contract"])
    available = {tuple(ref.get(key, "") for key in PHYSICAL_KEYS)
                 for group in document["physical_contract"]["sources"] for ref in group["refs"]}
    for key in TOP_LEVEL_KEYS[2:-1]:
        if not all(isinstance(item, Mapping) for item in document[key]):
            raise ProtocolError(f"Release content.{key} 条目必须是对象")
    try:
        for section, identity in (("terms", "term_id"), ("entities", "entity_id"), ("views", "view_id"),
                                  ("metrics", "metric_key"), ("metrics", "revision_id"), ("knowledge", "asset_id")):
            ids = [item.get(identity) for item in document[section]]
            if not all(isinstance(i, str) and i.strip() for i in ids) or len(set(ids)) != len(ids):
                raise ProtocolError(f"{section} 存在空或重复的 {identity}")
        for item in document["knowledge"]:
            if item.get("supersedes_asset_id") or item.get("payload_version", 1) != 1:
                raise ProtocolError("知识版本或前驱引用非法")
        metric_keys = {m["metric_key"] for m in document["metrics"]}
        for metric in document["metrics"]:
            if not metric.get("metric_key") or not metric.get("revision_id"):
                raise ProtocolError("指标缺少 metric_key 或 revision_id")
            if not isinstance(metric.get("definition", {}), Mapping):
                raise ProtocolError("指标 definition 必须是对象")
            dependencies = json.loads(metric.get("definition", {}).get("dependencies_json") or "[]")
            if not isinstance(dependencies, list) or not set(dependencies).issubset(metric_keys):
                raise ProtocolError("指标依赖不在当前 Release 内")
        for ref in required_refs(document):
            normalized = normalize_ref(ref)
            if tuple(normalized.get(key, "") for key in PHYSICAL_KEYS) not in available:
                raise ProtocolError("physical_contract 未覆盖语义资产的必需物理引用")
    except (AttributeError, KeyError, TypeError, json.JSONDecodeError) as exc:
        raise ProtocolError("语义资产的物理引用结构不合法") from exc


def _metric_refs(item: Mapping[str, Any]):
    table = {key: item[key] for key in ("source", "database", "table") if item.get(key)}
    if not table.get("table"):
        raise ProtocolError("指标绑定缺少物理表名")
    yield table
    for value in (item.get("columns") or {}).values():
        prefixes = (f"{table.get('database')}.{table['table']}.", f"{table['table']}.")
        name = next((value[len(prefix):] for prefix in prefixes if value.startswith(prefix)), value)
        if not name:
            raise ProtocolError("指标绑定缺少列名")
        yield {**table, "column": name}


def required_refs(document: Mapping[str, Any]):
    for item in [*document["terms"], *document["knowledge"]]:
        if not isinstance(item.get("scope", {}), Mapping):
            raise ProtocolError("语义资产 scope 必须是对象")
        refs = item.get("physical_refs", [])
        yield from refs
        payload = item.get("payload") or {}
        for field in [*payload.get("field_refs", []), payload.get("field")]:
            if not field:
                continue
            if isinstance(field, Mapping):
                yield field
            elif not any(ref.get("column") and field in {
                    f"{ref.get('table')}.{ref['column']}", f"{ref.get('database')}.{ref.get('table')}.{ref['column']}"}
                    for ref in refs):
                raise ProtocolError("知识字段未关联到明确的物理引用")
    for item in document["entities"]:
        for key in ("mapping", "identity"):
            if item.get(key):
                yield item[key]
        for prop in item.get("properties", []):
            if prop.get("physical_ref"):
                yield prop["physical_ref"]
    for item in document["relations"]:
        impl = item.get("implementation") or {}
        if impl:
            for pair in [impl, *impl["pairs"]]:
                yield pair["left"]
                yield pair["right"]
    for item in document["joins"]:
        if item["status"] not in {"verified", "rejected"} or any(
                not item[side].get("column") or item[side].get("source") != item["source"]
                for side in ("left", "right")):
            raise ProtocolError("人工 Join 状态或端点非法")
        yield item["left"]
        yield item["right"]
    for item in document["metrics"]:
        for binding in item.get("bindings", []):
            yield from _metric_refs(binding)


def validate_document(document: Mapping[str, Any]) -> None:
    """Validate protocol shape, physical contract and forbidden environment fields.

    Args:
        document: Candidate semantic Release document.
    Raises:
        ProtocolError: If any protocol invariant is violated.
    """
    _validate_structure(document)
    declared = document.get("release_id")
    if declared and declared != release_id(document):
        raise ProtocolError("release_id 与 canonical semantic content 不一致")


def new_document(*, terms: list[dict] | None = None, entities: list[dict] | None = None,
                 relations: list[dict] | None = None, joins: list[dict] | None = None,
                 metrics: list[dict] | None = None, knowledge: list[dict] | None = None,
                 views: list[dict] | None = None, physical_contract: dict | None = None) -> dict[str, Any]:
    """Construct a canonical semantic Release document with a derived Release ID.

    Args:
        terms: Published glossary terms.
        entities: Published entity structures.
        relations: Published semantic relations.
        joins: Human-confirmed portable joins.
        metrics: Published metric definitions and bindings.
        knowledge: Published business knowledge assets.
        views: Display-only domain views.
        physical_contract: Portable physical dependency contract.
    Returns:
        A validated protocol document with `release_id`.
    """
    document: dict[str, Any] = {
        "format_version": FORMAT_VERSION,
        "protocol": PROTOCOL,
        "terms": terms or [],
        "entities": entities or [],
        "relations": relations or [],
        "joins": joins or [],
        "metrics": metrics or [],
        "knowledge": knowledge or [],
        "views": views or [],
        "physical_contract": physical_contract or {"sources": []},
    }
    document["release_id"] = release_id(document)
    return document


def _json_dict(value: Any) -> dict[str, Any]:
    if isinstance(value, Mapping):
        return dict(value)
    if not value:
        return {}
    try:
        parsed = json.loads(str(value))
    except (TypeError, ValueError) as exc:
        raise ProtocolError("Working Copy 的语义字段不是合法 JSON") from exc
    if not isinstance(parsed, Mapping):
        raise ProtocolError("Working Copy 的语义字段必须是对象")
    return dict(parsed)


def node_ref(value: Any) -> dict[str, str] | None:
    raw = _text(value)
    prefix, _, rest = raw.partition(":")
    if prefix not in {"tbl", "view", "col"}:
        return None
    parts = rest.split(":", 2)
    if len(parts) != 3:
        return None
    _source_type, source, location = parts
    bits = location.split(".")
    if prefix == "col" and len(bits) >= 3:
        return {"source": source, "database": bits[0], "table": bits[1], "column": ".".join(bits[2:])}
    if len(bits) >= 2:
        return {"source": source, "database": bits[0], "table": ".".join(bits[1:])}
    return None


def _scope_refs(value: Any) -> list[dict[str, str]]:
    scope = _json_dict(value)
    refs: list[dict[str, str]] = []
    for source in scope.get("source_ids") or []:
        refs.append({"source": _text(source)})
    for key in ("table_ids", "column_ids"):
        for item in scope.get(key) or []:
            parsed = node_ref(item)
            if not parsed and len(scope.get("source_ids") or []) == 1:
                parts = _text(item).split(".")
                if key == "table_ids" and len(parts) in {1, 2}:
                    parsed = {"source": scope["source_ids"][0], "table": parts[-1], "database": ".".join(parts[:-1])}
                elif key == "column_ids" and len(parts) in {2, 3}:
                    parsed = {"source": scope["source_ids"][0], "table": parts[-2], "column": parts[-1],
                              "database": ".".join(parts[:-2])}
            if not parsed:
                raise ProtocolError("语义范围包含无法唯一确定来源的物理引用")
            refs.append(parsed)
    for item in scope.get("physical_associations") or []:
        if isinstance(item, Mapping):
            parsed = node_ref(item.get("target_id"))
            if item.get("target_kind") == "source":
                parsed = {"source": _text(item.get("source_id"))}
            if not parsed or parsed["source"] != item.get("source_id"):
                raise ProtocolError("语义关联的物理目标无法映射到同名数据源")
            refs.append(parsed)
    unique = {tuple(ref.get(key, "") for key in PHYSICAL_KEYS): normalize_ref(ref) for ref in refs}
    return [unique[key] for key in sorted(unique)]


def _portable_scope(scope: Mapping[str, Any]) -> dict:
    return {key: value for key, value in scope.items() if key not in _FORBIDDEN_KEYS}


def _provenance(value: Any) -> dict:
    """Keep citation anchors, not documents, paths, credentials or a registered connection."""
    source = _json_dict(value)
    result = {key: source[key] for key in ("origin", "name", "document_id", "document_version_id", "evidence_id",
              "evidence_span", "evidence_quote", "alignment_ref", "alignment_decision", "confidence") if key in source}
    schema = source.get("schema") or {}
    if schema:
        result["schema"] = {k: schema[k] for k in ("table", "column", "rule") if k in schema}
    return result


def _portable_payload(value: Any, refs: list[dict]) -> dict:
    payload = _json_dict(value)

    def field(value):
        parsed = node_ref(value)
        if parsed:
            refs.append(parsed)
            return parsed
        return value

    if payload.get("field"):
        payload["field"] = field(payload["field"])
    if payload.get("field_refs"):
        payload["field_refs"] = [field(item) for item in payload["field_refs"]]
    return payload


def from_rows(assets: Mapping[str, list[dict]]) -> dict[str, Any]:
    """Explicit projection of formal Working Copy rows (not an archive reader)."""
    terms: list[dict[str, Any]] = []
    entities: list[dict[str, Any]] = []
    relations: list[dict[str, Any]] = []
    views: list[dict[str, Any]] = []
    metrics: list[dict[str, Any]] = []
    knowledge: list[dict[str, Any]] = []
    refs: list[dict[str, str]] = []

    for row in assets.get("glossary_terms") or []:
        scope = _json_dict(row.get("scope_json"))
        row_refs = _scope_refs(scope)
        refs.extend(row_refs)
        terms.append({key: row.get(key) for key in ("term_id", "name", "definition", "synonyms")
                      if key in row} | {"scope": _portable_scope(scope), "physical_refs": row_refs})

    for row in assets.get("ontology_workbench") or []:
        body = _json_dict(row.get("body_json"))
        kind = _text(row.get("record_kind"))
        if kind == "entity":
            mapping = body.get("mapping") if isinstance(body.get("mapping"), Mapping) else {}
            portable_mapping = node_ref(mapping.get("table_id")) or {}
            if mapping.get("source_id") and not portable_mapping:
                portable_mapping = {"source": _text(mapping.get("source_id"))}
                table = _text(mapping.get("table_id"))
                if table:
                    portable_mapping["table"] = table
            if portable_mapping:
                refs.append(portable_mapping)
            identity = node_ref(mapping.get("identity_column_id"))
            if mapping.get("identity_column_id") and not identity:
                raise ProtocolError("实体身份列无法转换为名称引用")
            if identity:
                refs.append(identity)
            properties = []
            for prop in body.get("properties") or []:
                if not isinstance(prop, Mapping):
                    continue
                item = {key: prop.get(key) for key in ("id", "property_id", "name", "data_type", "description", "role", "definition") if key in prop}
                parsed = node_ref(prop.get("column_id"))
                if prop.get("column_id") and not parsed:
                    raise ProtocolError("实体属性的物理列无法转换为名称引用")
                if parsed:
                    if prop.get("data_type"):
                        parsed["logical_type"] = prop["data_type"]
                    item["physical_ref"] = parsed
                    refs.append(parsed)
                properties.append(item)
            entities.append({"entity_id": _text(row.get("record_id")), "name": body.get("name") or row.get("name_key"),
                             "revision": row.get("revision", 1), "mapping": portable_mapping,
                             "properties": properties, "identity": identity,
                             "grain": mapping.get("grain", ""), "evidence": mapping.get("evidence", "")})
        elif kind == "relation":
            relations.append({key: body.get(key) for key in
                              ("relation_id", "source", "target", "relation_type", "label", "usage", "cardinality", "evidence", "consumption")
                              if key in body} | {"record_id": _text(row.get("record_id")), "revision": row.get("revision", 1)})
            impl = body.get("implementation") or {}
            if impl:
                def endpoints(pair):
                    result = {side: node_ref(pair[side]) for side in ("left", "right")}
                    if not all(result.values()):
                        raise ProtocolError("关系实现缺少可移植的表列引用")
                    refs.extend(result.values())
                    return result
                relations[-1]["implementation"] = {
                    **endpoints({side: impl[side]["table_id"] for side in ("left", "right")}),
                    "pairs": [endpoints(pair) for pair in impl["pairs"]], "evidence": impl.get("evidence", "")}
        elif kind == "view":
            views.append({"view_id": _text(row.get("record_id")), "name": body.get("name") or row.get("name_key"),
                          "members": list(body.get("members") or []), "positions": dict(body.get("positions") or {}),
                          "revision": row.get("revision", 1)})

    revisions = {str(row.get("revision_id")): row for row in assets.get("metric_revisions") or []}
    bindings_by_revision: dict[str, list[dict[str, Any]]] = {}
    for row in assets.get("metric_bindings") or []:
        bindings_by_revision.setdefault(str(row.get("revision_id") or ""), []).append(row)
    defs = {str(row.get("metric_id")): row for row in assets.get("metric_defs") or []}
    for definition in defs.values():
        revision_id = _text(definition.get("current_revision_id"))
        revision = revisions.get(revision_id)
        if definition.get("status") == "archived" or not revision or _text(revision.get("status")) != "published":
            continue
        binding_items = []
        for row in bindings_by_revision.get(revision_id, []):
            source = _text(row.get("datasource_alias"))
            table_value = _text(row.get("source_table"))
            local_table = node_ref(table_value)
            if local_table:
                if local_table["source"] != source:
                    raise ProtocolError("指标表引用与绑定来源不一致")
                table_value = f"{local_table['database']}.{local_table['table']}"
            table_parts = table_value.split(".") if table_value else []
            database = ".".join(table_parts[:-1]) if len(table_parts) > 1 else ""
            table = table_parts[-1] if table_parts else ""
            binding_items.append({"source": source, "database": database, "table": table,
                                  "columns": _json_dict(row.get("column_map_json")),
                                  "verify_status": row.get("verify_status", "")})
            refs.extend(_metric_refs(binding_items[-1]))
        maps = [{key: row.get(key) for key in ("mapping_id", "relation_type", "target_ref", "evidence")}
                for row in assets.get("metric_concept_map", [])
                if row["revision_id"] == revision_id and row["status"] == "confirmed"]
        metrics.append({"concept_maps": maps, "metric_id": definition.get("metric_id"), "metric_key": definition.get("metric_key"),
                        "name": definition.get("name"), "description": definition.get("description"),
                        "revision_id": revision_id,
                        "definition": {key: revision[key] for key in (
                            "revision_no", "metric_type", "datatype", "unit", "display_name", "synonyms", "expression_json",
                            "fixed_filters_json", "time_dimension", "allowed_dimensions_json", "time_grains_json",
                            "timezone", "calendar", "dependencies_json", "zero_denominator", "additivity_json",
                            "subject_iri", "source_type") if key in revision},
                        "bindings": binding_items})

    for row in assets.get("knowledge_assets") or []:
        scope = _json_dict(row.get("scope_json"))
        row_refs = _scope_refs(scope)
        payload = _portable_payload(row.get("payload_json"), row_refs)
        refs.extend(row_refs)
        knowledge.append({key: row.get(key) for key in
                          ("asset_id", "asset_type", "title", "content", "payload_version", "revision",
                           "lineage_id", "version_no") if key in row} |
                         {"scope": _portable_scope(scope), "payload": payload,
                          "provenance": _provenance(row.get("source_json")),
                          "physical_refs": row_refs, "supersedes_asset_id": ""})

    unique: dict[tuple, dict[str, str]] = {}
    for ref in refs:
        normalized = normalize_ref(ref)
        identity = tuple(normalized.get(key, "") for key in PHYSICAL_KEYS)
        unique.setdefault(identity, normalized)
    by_source: dict[str, list[dict[str, str]]] = {}
    for key in sorted(unique):
        ref = unique[key]
        by_source.setdefault(ref["source"], []).append(ref)
    document = new_document(terms=terms, entities=entities, relations=relations, metrics=metrics,
                            knowledge=knowledge, views=views,
                            physical_contract={"sources": [{"source": source, "refs": values}
                                                            for source, values in sorted(by_source.items())]})
    return document


def runtime_assets(document: Mapping[str, Any], *, workspace_id: str = "", binding_refs: list[Mapping[str, Any]] | None = None) -> dict[str, list[dict[str, Any]]]:
    """Adapt v2 semantic objects to the existing read-model row shapes.

    Runtime IDs are only resolved in the target workspace. No reconstructed rows are persisted.
    """
    if document.get("format_version") != FORMAT_VERSION:
        raise ProtocolError("只支持当前 Release 内容格式")
    terms = []
    associations = []
    keys = ("source", "database", "table", "column")
    refs_index = {tuple(row.get(k + "_name", "") for k in keys): row for row in binding_refs or []}

    def resolved_ref(ref: Mapping[str, Any]) -> Mapping[str, Any]:
        return refs_index.get(tuple(ref.get(k, "") for k in keys), {})

    for item in document.get("terms") or []:
        refs = list(item.get("physical_refs") or [])
        scope = dict(item.get("scope") or {})
        if refs:
            scope["source_ids"] = sorted({str(ref.get("source")) for ref in refs if ref.get("source")})
        terms.append({"term_id": item.get("term_id", ""), "name": item.get("name", ""),
                      "definition": item.get("definition", ""),
                      "synonyms": item.get("synonyms", "[]") if isinstance(item.get("synonyms"), str)
                      else json.dumps(item.get("synonyms") or [], ensure_ascii=False),
                      "status": "active", "scope_json": json.dumps(scope, ensure_ascii=False),
                      "workspace_id": workspace_id})
        for ref in refs:
            resolved = resolved_ref(ref)
            associations.append({"asset_kind": "term", "asset_id": item.get("term_id", ""),
                                 "source_id": ref.get("source", ""), "target_kind": "column" if ref.get("column") else "table" if ref.get("table") else "source",
                                 "binding_generation": resolved.get("resolved_generation"),
                                 "target_id": (resolved.get("resolved_column_id") or resolved.get("resolved_table_id")
                                               or resolved.get("resolved_source_id", "")),
                                 "status": "active", "resolved_binding_ref": dict(resolved)})
    metric_defs, metric_revisions, metric_bindings, concept_maps = [], [], [], []
    source_rows: dict[str, dict[str, Any]] = {}
    if workspace_id and document.get("metrics"):
        try:
            from ..datasource import store as datasource_store
            source_rows = {str(row.get("source_id") or ""): row
                           for row in datasource_store.list_sources_readonly(workspace_id) if row.get("enabled")}
        except (OSError, RuntimeError, ValueError):
            source_rows = {}
    for metric in document.get("metrics") or []:
        metric_id = str(metric.get("metric_id") or metric.get("metric_key") or "")
        revision_id = str(metric.get("revision_id") or "")
        metric_defs.append({"metric_id": metric_id, "workspace_id": workspace_id,
                            "metric_key": metric.get("metric_key", ""), "name": metric.get("name", ""),
                            "description": metric.get("description", ""), "status": "published",
                            "current_revision_id": revision_id})
        definition = dict(metric.get("definition") or {})
        definition.update({"revision_id": revision_id, "metric_id": metric_id,
                           "workspace_id": workspace_id, "status": "published"})
        definition["definition_ref"] = (f"dataswarm:metric:{workspace_id}:{metric['metric_key']}"
                                        f"@r{definition.get('revision_no', 0)}")
        metric_revisions.append(definition)
        for mapping in metric.get("concept_maps", []):
            concept_maps.append({**mapping, "workspace_id": workspace_id, "revision_id": revision_id,
                                 "status": "confirmed"})
        for index, item in enumerate(metric.get("bindings") or []):
            source_name = str(item.get("source") or "")
            resolution = resolved_ref({"source": source_name, "database": item.get("database", ""),
                                      "table": item.get("table", ""), "column": ""})
            metric_bindings.append({"binding_id": f"release:{metric_id}:{index}", "revision_id": revision_id,
                                    "workspace_id": workspace_id, "datasource_alias": source_name,
                                    "datasource_ref": str((source_rows.get(source_name) or {}).get("db_ref") or ""),
                                    "source_table": ".".join(x for x in
                                    (item.get("database", ""), item.get("table", "")) if x),
                                    "column_map_json": json.dumps(item.get("columns") or {}, ensure_ascii=False),
                                    "verify_status": item.get("verify_status", ""),
                                    "resolved_binding_ref": dict(resolution)})
    joins = []
    from ..semantic.model import JoinPathMeta
    for item in document.get("joins") or []:
        left, right = (resolved_ref(item[side]) for side in ("left", "right"))
        if left and right:
            join = JoinPathMeta(item["source"], "", left["resolved_column_id"], right["resolved_column_id"],
                                left["resolved_table_id"], right["resolved_table_id"])
            joins.append({"source_id": item["source"], "join_node_id": join.node_id,
                          "status": item["status"], "note": item.get("note", "")})
    knowledge = []
    for item in document.get("knowledge") or []:
        row = dict(item)
        row["workspace_id"] = workspace_id
        row["status"] = "published"
        row["active"] = 1
        scope = dict(item.get("scope") or {})
        if item.get("physical_refs"):
            scope["source_ids"] = sorted({ref["source"] for ref in item["physical_refs"]})
        for ref in item.get("physical_refs", []):
            resolution = resolved_ref(ref)
            kind = "column" if ref.get("column") else "table" if ref.get("table") else "source"
            if resolution and kind != "source":
                ids = scope.setdefault(kind + "_ids", [])
                if resolution[f"resolved_{kind}_id"] not in ids:
                    ids.append(resolution[f"resolved_{kind}_id"])
            associations.append({"asset_kind": "knowledge", "asset_id": item["asset_id"], "source_id": ref["source"],
                                 "target_kind": kind, "target_id": resolution.get(f"resolved_{kind}_id", ""),
                                 "binding_generation": resolution.get("resolved_generation"), "status": "active"})
        row["scope_json"] = json.dumps(scope, ensure_ascii=False)
        def field(value):
            return resolved_ref(value).get("resolved_column_id", "") if isinstance(value, Mapping) else value

        payload = dict(item.get("payload") or {})
        if payload.get("field"):
            payload["field"] = field(payload["field"])
        if payload.get("field_refs"):
            payload["field_refs"] = [field(value) for value in payload["field_refs"]]
        row["payload_json"] = json.dumps(payload, ensure_ascii=False)
        row["source_json"] = json.dumps(item.get("provenance") or {}, ensure_ascii=False)
        knowledge.append(row)
    def mapping(ref):
        if not ref:
            return {}
        resolved = resolved_ref(ref)
        return {"source_id": ref["source"], "table_id": resolved.get("resolved_table_id") or
                ".".join(ref[k] for k in ("database", "table") if ref.get(k)),
                "snapshot_id": resolved.get("resolved_snapshot_id", ""),
                "binding_generation": resolved.get("resolved_generation")}

    def column(ref):
        return resolved_ref(ref).get("resolved_column_id", "") if ref else ""

    workbench = []
    for item in document.get("entities") or []:
        local = mapping(item.get("mapping"))
        if local:
            local.update(identity_column_id=column(item.get("identity")), grain=item.get("grain", ""),
                         evidence=item.get("evidence", ""))
        item = {**item, "mapping": local, "properties": [
            {**prop, "column_id": column(prop.get("physical_ref"))} for prop in item.get("properties", [])]}
        workbench.append({"workspace_id": workspace_id, "record_kind": "entity",
                          "record_id": item.get("entity_id", ""), "body_json": json.dumps(item, ensure_ascii=False),
                          "revision": item.get("revision", 1)})
    for item in document.get("relations") or []:
        impl = item.get("implementation")
        if impl:
            item = {**item, "implementation": {"left": mapping(impl["left"]), "right": mapping(impl["right"]),
                    "pairs": [{side: column(pair[side]) for side in ("left", "right")} for pair in impl["pairs"]],
                    "evidence": impl.get("evidence", ""), "status": "configured", "execution": "not_automatically_executable"}}
        workbench.append({"workspace_id": workspace_id, "record_kind": "relation",
                          "record_id": item.get("record_id") or item.get("relation_id", ""),
                          "body_json": json.dumps(item, ensure_ascii=False), "revision": item.get("revision", 1)})
    for item in document.get("views") or []:
        workbench.append({"workspace_id": workspace_id, "record_kind": "view",
                          "record_id": item.get("view_id", ""), "body_json": json.dumps(item, ensure_ascii=False),
                          "revision": item.get("revision", 1)})
    return {"glossary_terms": terms, "physical_associations": associations, "ontology_workbench": workbench,
            "semantic_join_status": joins, "metric_defs": metric_defs, "metric_revisions": metric_revisions,
            "metric_bindings": metric_bindings, "metric_verified_sql": [], "metric_concept_map": concept_maps,
            "knowledge_assets": knowledge, "knowledge_documents": []}
