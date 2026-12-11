# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Public workspace descriptions for HTTP clients; credentials stay on the server."""

from __future__ import annotations

from pathlib import PurePosixPath
from urllib.parse import unquote, urlsplit

import yaml  # type: ignore[import-untyped]

from ..access import dialect_registry
from ..access.ref_codec import codec_for
from ..common import workspace_context
from . import store


def _ref_description(db_ref: str) -> dict[str, str]:
    """Describe type, dialect and database without loading connection credentials."""
    kind = dialect_registry.db_type_of_ref(db_ref)
    rest = db_ref.split("://", 1)[-1]
    location = rest.partition("?")[0].partition("#")[0].rstrip("/")
    if kind in {"sqlite", "duckdb"}:
        if kind == "duckdb" and "://" in location:
            location = urlsplit(location).path
        file_path = PurePosixPath(unquote(location).replace("\\", "/"))
        database = file_path.stem if kind == "duckdb" else file_path.name
    elif "/" in location and kind != "ddl":
        database = unquote(urlsplit(db_ref).path.rstrip("/").rsplit("/", 1)[-1])
    elif "/" in location:
        database = PurePosixPath(unquote(location).replace("\\", "/")).name
    elif kind in {"doris", "mysql", "ddl"} and not any(char in location for char in "@:"):
        label = unquote(location)
        database = label if label != "meta" and not any(char in label for char in "@:/\\") else ""
    else:
        database = ""
    if not database and kind in {"mysql", "doris"}:
        from ..access import db_connector

        config_path = db_connector._datasource_config_path()
        if config_path.is_file():
            config = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
            key = "metadata_database" if db_ref.endswith("://meta") else "database"
            database = str((config.get(kind) or {}).get(key) or "")
    try:
        codec_for(kind)
        dialect = dialect_registry.sqlglot_dialect(kind)
    except ValueError:
        dialect = ""
    return {"type": kind, "database": database, "dialect": dialect}


def describe_context(workspace_id: str | None = None, *, include_sources: bool = True) -> dict:
    """Return the selected workspace's public metadata and optional source directory.

    Source-store failures propagate so an unavailable registry cannot look empty.
    """
    context = workspace_context.resolve(workspace_id)
    metadata = _ref_description(context.metadata_db_ref)
    result: dict = {"workspace_id": context.workspace_id, "metadata": metadata}
    source_summary = ""
    if include_sources:
        sources = []
        for row in store.list_sources_readonly(workspace_id=context.workspace_id):
            if row.get("workspace_id") != context.workspace_id:
                continue
            description = _ref_description(str(row.get("db_ref") or ""))
            sources.append(
                {
                    "source_id": row["source_id"],
                    "type": row.get("source_type") or description["type"],
                    "dialect": description["dialect"],
                    "database": description["database"],
                }
            )
        result.update(sources=sources, source_count=len(sources))
        source_summary = f"sources={len(sources)} "
    result["summary"] = (
        f"workspace={context.workspace_id} {source_summary}metadata={metadata['type']}:{metadata['database']}"
    )
    return result
