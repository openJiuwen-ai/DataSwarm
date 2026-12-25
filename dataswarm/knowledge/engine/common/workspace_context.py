# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Workspace-scoped business and metadata database resolution.

The MVP keeps workspace definitions in ``datasource.yaml``.  This module is
the single parser used by the service, CLI and skills; callers should not
parse that file independently.
"""
from __future__ import annotations

import os
import threading
from contextvars import ContextVar, Token
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from typing import Any

try:
    import yaml  # type: ignore
except ImportError:  # pragma: no cover - package installs normally provide PyYAML
    from ruamel.yaml import YAML

    class _YamlCompat:
        @staticmethod
        def safe_load(text: str):
            return YAML(typ="safe").load(text)

    yaml = _YamlCompat()


# In order of preference: the legacy top-level database pair, then the one created on first use.
DEFAULT_WORKSPACES = ("default", "default-ws")


class WorkspaceContextError(ValueError):
    """Base error for invalid or missing workspace context."""


class WorkspaceNotConfigured(WorkspaceContextError):
    """No workspace exists; standalone references may remain self-contained."""


class WorkspaceNotFound(WorkspaceContextError):
    """No declared workspace has the requested id."""

    code = "WORKSPACE_NOT_FOUND"


class WorkspaceContextRequired(WorkspaceContextError):
    code = "WORKSPACE_CONTEXT_REQUIRED"

    def __init__(self, workspace_ids: list[str]):
        self.workspace_ids = workspace_ids
        # 错误消息只展示前 5 个（完整清单在属性里）——workspace 会累积，
        # 全量枚举会刷爆 agent 上下文（多源评测实测 20+ 个）
        shown = ", ".join(workspace_ids[:5]) + (f" … ({len(workspace_ids)} total)" if len(workspace_ids) > 5 else "")
        super().__init__(
            f"workspace_id is required when multiple workspaces are configured "
            f"(available: {shown}; pass --workspace-id or set JIUWENSWARM_WORKSPACE_ID)"
        )


class WorkspaceRefNotAllowed(WorkspaceContextError):
    code = "DB_REF_NOT_ALLOWED"


class DuplicateMetadataRef(WorkspaceContextError):
    code = "DUPLICATE_METADATA_DB_REF"


class WorkspaceBusinessNotBound(WorkspaceContextError):
    code = "WORKSPACE_BUSINESS_NOT_BOUND"

    def __init__(self, workspace_id: str):
        self.workspace_id = workspace_id
        super().__init__(
            f"workspace {workspace_id!r} has no business database bound; "
            "create a data source under this workspace first"
        )


@dataclass(frozen=True)
class WorkspaceContext:
    workspace_id: str
    name: str
    business_db_ref: str
    metadata_db_ref: str
    description: str = ""


_current_workspace_id: ContextVar[str | None] = ContextVar(
    "current_workspace_id", default=None
)
# set_current 进入作用域时解析好的工作空间，最内层在末尾，reset 时弹出。
# 单独存放，_current_workspace_id 仍然是单纯的工作空间标识。
_scoped_workspaces: ContextVar[tuple[WorkspaceContext | None, ...]] = ContextVar(
    "scoped_workspaces", default=()
)


def _config_path() -> Path:
    from ..access import db_connector

    return db_connector._datasource_config_path()


# datasource.yaml 的解析结果按文件内容缓存：工作空间解析在每次连库的路径上，逐次重新解析是纯开销。
# 读文件字节很便宜，内容一变（本进程或其他进程改的）就重新解析；不按 mtime 判定，
# 粗粒度文件时间下同尺寸的快速改写不会命中旧结果。
_YAML_CACHE: dict[str, tuple[bytes, dict[str, Any]]] = {}
_YAML_CACHE_LOCK = threading.Lock()


def _load_yaml() -> dict[str, Any]:
    path = _config_path()
    if not path.is_file():
        return {}
    try:
        content = path.read_bytes()
    except OSError as exc:
        raise WorkspaceContextError(f"invalid datasource config: {exc}") from exc
    key = str(path)
    with _YAML_CACHE_LOCK:
        cached = _YAML_CACHE.get(key)
    if cached is not None and cached[0] == content:
        return deepcopy(cached[1])
    try:
        raw = yaml.safe_load(content.decode("utf-8")) or {}
    except (UnicodeDecodeError, yaml.YAMLError) as exc:
        raise WorkspaceContextError(f"invalid datasource config: {exc}") from exc
    config = raw if isinstance(raw, dict) else {}
    with _YAML_CACHE_LOCK:
        _YAML_CACHE[key] = (content, deepcopy(config))
    return config


def list_configured_datasources() -> list[dict[str, Any]]:
    """Return connection sections declared in datasource.yaml.

    Workspace bindings are returned by ``list_workspaces``. This function only
    exposes named connection sections such as ``doris`` and ``mysql`` and
    never returns secret fields.
    """
    config = _load_yaml()
    reserved = {"default_db", "metadata_db", "workspaces"}
    sources: list[dict[str, Any]] = []
    for source_type, raw in config.items():
        if source_type in reserved or not isinstance(raw, dict):
            continue
        if not any(key in raw for key in ("host", "port", "database", "path", "location", "url")):
            continue
        safe_config = {
            key: value
            for key, value in raw.items()
            if key not in {"password", "secret", "secret_key", "access_key", "token"}
        }
        sources.append(
            {
                "source_id": f"yaml:{source_type}",
                "source_type": str(source_type),
                "name": _text(raw.get("name")) or str(source_type),
                "ref": f"{source_type}://",
                "config": safe_config,
                "managed": False,
                "read_only": True,
                "config_source": "yaml",
            }
        )
    return sources


def _text(value: Any) -> str:
    return str(value or "").strip().strip("'").strip('"')


def _workspace_records() -> list[WorkspaceContext]:
    cfg = _load_yaml()
    records: list[WorkspaceContext] = []
    top_business = _text(cfg.get("default_db"))
    top_metadata = _text(cfg.get("metadata_db")) or top_business
    entries = cfg.get("workspaces")
    if isinstance(entries, dict):
        # Keep the legacy top-level pair as the explicit default workspace.
        if top_business:
            records.append(WorkspaceContext("default", "默认工作空间", top_business, top_metadata))
        for workspace_id, raw in entries.items():
            if not isinstance(raw, dict):
                raise WorkspaceContextError(f"workspace {workspace_id!r} must be an object")
            wid = _text(workspace_id)
            if not wid or wid == "default":
                raise WorkspaceContextError(f"invalid workspace id: {workspace_id!r}")
            business = _text(raw.get("business_db_ref") or raw.get("default_db"))
            metadata = _text(raw.get("metadata_db"))
            if not business or not metadata:
                raise WorkspaceContextError(
                    f"workspace {wid!r} requires default_db and metadata_db"
                )
            records.append(WorkspaceContext(wid, _text(raw.get("name")) or wid, business, metadata,
                                            _text(raw.get("description"))))
    elif top_business:
        records.append(WorkspaceContext("default", "默认工作空间", top_business, top_metadata))
    try:
        from . import workspace_store

        records.extend(
            WorkspaceContext(
                str(row["workspace_id"]),
                str(row["name"]),
                str(row["business_db_ref"]),
                str(row["metadata_db_ref"]),
                str(row.get("description") or ""),
            )
            for row in workspace_store.list_workspaces()
        )
    except Exception as exc:
        if isinstance(exc, WorkspaceContextError):
            raise
        raise WorkspaceContextError(f"invalid custom workspace registry: {exc}") from exc
    if not records:
        raise WorkspaceNotConfigured("no business database configured")
    _validate_unique_metadata(records)
    return records


def _validate_unique_metadata(records: list[WorkspaceContext]) -> None:
    seen: dict[str, str] = {}
    for record in records:
        key = normalize_db_ref(record.metadata_db_ref)
        previous = seen.get(key)
        if previous and previous != record.workspace_id:
            raise DuplicateMetadataRef(
                f"workspaces {previous!r} and {record.workspace_id!r} use the same metadata database"
            )
        seen[key] = record.workspace_id


def list_workspaces() -> list[WorkspaceContext]:
    return _workspace_records()


def default_workspace_id() -> str:
    """The workspace for work that names none; empty when none of the configured ones is a default."""
    try:
        configured = [record.workspace_id for record in _workspace_records()]
    except WorkspaceContextError:
        return ""
    fallback = configured[0] if len(configured) == 1 else ""
    return next((name for name in DEFAULT_WORKSPACES if name in configured), fallback)


def is_yaml_workspace(workspace_id: str) -> bool:
    """Return whether a workspace id is declared in datasource.yaml."""
    requested = _text(workspace_id)
    if not requested:
        return False
    config = _load_yaml()
    if requested == "default" and _text(config.get("default_db")):
        return True
    entries = config.get("workspaces")
    return isinstance(entries, dict) and requested in entries


def resolve(workspace_id: str | None = None) -> WorkspaceContext:
    requested = _text(workspace_id) or _current_workspace_id.get()
    records = _workspace_records()
    if not requested:
        if len(records) == 1:
            return records[0]
        raise WorkspaceContextRequired([r.workspace_id for r in records])
    for record in records:
        if record.workspace_id == requested:
            return record
    raise WorkspaceNotFound(
        f"unknown workspace_id {requested!r} (available: {', '.join(r.workspace_id for r in records)})"
    )


def selected_workspace_id() -> str | None:
    """Explicit request/session selection, without loading the registry or YAML."""
    return _current_workspace_id.get() or os.environ.get("JIUWENSWARM_WORKSPACE_ID", "").strip() or None


def current_workspace() -> WorkspaceContext:
    """当前调用链的工作空间（ContextVar 缺省时按配置形态分流）。

    解析链（决策四）：
    - ContextVar（请求/会话显式设置）及进入作用域时解析好的工作空间。
    - legacy env 覆盖（JIUWENSWARM_ORCH_DB，直连 ref）。
    - env ``JIUWENSWARM_WORKSPACE_ID``（bash 子进程注入的会话选中工作空间）——
      编排脚本经 subprocess 链调用 orchestration/db 时 ContextVar 不会传播，
      靠此 env 解析（建仓 plan_to_tasks→orch_db 事故链）。
    - 配置了多个工作空间且上下文缺失 → ``WORKSPACE_CONTEXT_REQUIRED``（决策八-1，大声失败）。
    - 单工作空间/legacy → 静默默认。
    """
    from ..access import db_connector

    requested = _current_workspace_id.get()
    if requested:
        scoped = _scoped_workspaces.get()
        if scoped and scoped[-1] is not None and scoped[-1].workspace_id == requested:
            # 完整解析要读登记表并校验全部空间，每次连库都做一遍是纯开销。
            # 作用域内沿用进入时的结果：标识和元库地址在空间登记后不会变化，
            # 登记的变化（如空间被删除）从下一个作用域开始生效。
            return scoped[-1]
        return resolve(requested)
    env = db_connector.env_orch_db_ref()
    if env:
        return WorkspaceContext("", "默认工作空间", env, env)
    ws_env = os.environ.get("JIUWENSWARM_WORKSPACE_ID", "").strip()
    if ws_env:
        return resolve(ws_env)
    return resolve()


def set_current(workspace_id: str | None) -> Token[str | None]:
    resolved = resolve(workspace_id) if workspace_id else None
    _scoped_workspaces.set((*_scoped_workspaces.get(), resolved))
    return _current_workspace_id.set(_text(workspace_id) or None)


def reset(token: Token[str | None]) -> None:
    _current_workspace_id.reset(token)
    scoped = _scoped_workspaces.get()
    if scoped:
        _scoped_workspaces.set(scoped[:-1])


def same_physical_ref(ref_a: str, ref_b: str) -> bool:
    """两个 db_ref 是否指向同一物理库（归一化后比较；解析失败回退字面比对）。"""
    try:
        return normalize_db_ref(ref_a) == normalize_db_ref(ref_b)
    except Exception:
        return ref_a == ref_b


def normalize_db_ref(db_ref: str) -> str:
    from ..access import db_connector

    if isinstance(db_ref, str) and db_ref.startswith("duckdb://"):
        # 文件源 ref：location 规范化（expanduser+resolve）后重组，
        # 保证绑定比较（_plan_workspace_binding 的 same 判定）稳定。
        spec = db_connector.parse_db_ref(db_ref, resolve_credentials=False)
        location = spec["location"]
        if "://" not in location:
            location = str(Path(location).expanduser().resolve())
        return db_connector.build_file_source_ref(spec["source_type"], location, spec["table_name"])
    spec = db_connector.parse_db_ref(db_ref, resolve_credentials=False)
    kind = spec.get("type", "sqlite")
    if kind == "sqlite":
        return f"sqlite://{Path(spec['path']).expanduser().resolve()}"
    # These codecs do not identify their target by host/port/database. Keep
    # their actual identity fields in the key; credentials never belong here.
    if kind == "ddl":
        return f"ddl://{spec['fingerprint']}"
    host = _text(spec.get("host")).lower()
    if kind == "redis":
        return f"redis://{host}:{int(spec['port'])}/{int(spec['db'])}"
    # doris://db（省略端口）经 parse_db_ref 落到 3306 缺省，doris 实际缺省 9030——
    # 在此归一，防同库两种写法被判为不同库（二轮 R6）
    port = int(spec.get("port") or 0) or (9030 if kind == "doris" else 3306)
    if kind == "doris" and port == 3306:
        port = 9030
    return f"{kind}://{host}:{port}/{_text(spec.get('database'))}"


def validate_ref_in_workspace(workspace_id: str | None, role: str, db_ref: str) -> str:
    """校验 db_ref 归属当前工作空间，返回匹配到的规范 ref。

    role 参数保留透传（调用方/接口签名不变），但**不再按 role 限制 ref 归属**
    （用户决策 2026-09-07：接口层放开 role 内容校验）——本工作空间的业务库与
    元库 ref 互相通用。仅保留 workspace 边界：不属于当前工作空间任何一库的
    ref 仍大声拒绝，防跨工作空间串库。
    """
    try:
        context = resolve(workspace_id)
    except WorkspaceContextRequired:
        # workspace_id 未指定（如 BI 卡片渲染只带显式 datasource_ref）：ref 命中
        # 任一工作空间的任一库即放行（返回该库规范 ref）；都不命中维持大声失败。
        try:
            actual_key = normalize_db_ref(db_ref)
        except Exception as exc:
            raise WorkspaceRefNotAllowed(f"invalid db_ref: {db_ref!r}") from exc
        for record in _workspace_records():
            for candidate in (record.business_db_ref, record.metadata_db_ref):
                try:
                    if normalize_db_ref(candidate) == actual_key:
                        return candidate
                except Exception:  # noqa: BLE001 —— 单条 ref 解析失败不影响其余候选
                    continue
        raise WorkspaceRefNotAllowed(
            f"db_ref is not allowed for any workspace: {db_ref!r}"
        ) from None
    try:
        actual_key = normalize_db_ref(db_ref)
    except Exception as exc:
        raise WorkspaceRefNotAllowed(f"invalid db_ref: {db_ref!r}") from exc
    if not context.business_db_ref:
        raise WorkspaceBusinessNotBound(context.workspace_id)
    for candidate in (context.business_db_ref, context.metadata_db_ref):
        try:
            if normalize_db_ref(candidate) == actual_key:
                return candidate
        except Exception:  # noqa: BLE001
            continue
    raise WorkspaceRefNotAllowed(
        f"db_ref is not allowed for workspace={context.workspace_id}: {db_ref!r}"
    )


def resolve_business_ref(datasource_ref: str | None = None, workspace_id: str | None = None) -> str:
    """解析目标业务库 db-ref（公共函数，替代跨模块导入私有 _business_ref_or_default）。

    优先级：显式 datasource_ref > 当前工作空间业务库（含 env 覆盖链，
    与 current_workspace 同源）> config default_db。禁止兜底元数据库
    （角色分离原则，历史混用已消灭）。
    """
    if datasource_ref:
        validate_ref_in_workspace(workspace_id, "business", datasource_ref)
        return datasource_ref
    try:
        ctx = current_workspace() if workspace_id is None else resolve(workspace_id)
        if ctx.business_db_ref:
            return ctx.business_db_ref
    except Exception:
        pass
    from ..access import db_connector

    ref = db_connector.default_db_ref()
    if not ref:
        raise WorkspaceContextError("业务库未配置：请在工作空间或 datasource.yaml 中指定 default_db")
    return ref


def business_database_name(db_ref: str) -> str:
    """Public selector for one bound datasource; never expose its credentials.

    Keep file-source names aligned with their existing data-management DAO.
    Non-SQL protocols may have a file, table or numeric database instead
    of the relational ``database`` field.
    """
    from ..access import db_connector

    spec = db_connector.parse_db_ref(db_ref)
    kind = spec.get("type")
    source_type = spec.get("source_type") or kind
    if kind == "duckdb" and source_type not in {"ftp", "hdfs"}:
        return Path(str(spec.get("location") or "")).name
    if kind == "duckdb":
        return str(spec.get("table_name") or source_type)
    if kind == "sqlite":
        return Path(str(spec.get("path") or "")).stem
    for key in ("database", "db", "table_name"):
        if spec.get(key) is not None and spec[key] != "":
            return str(spec[key])
    return str(source_type or "")


def validate_business_database_name(workspace_id: str | None, db_name: str) -> str:
    """Validate the legacy URL ``/databases/{db_name}`` selector.

    The old database-management API carries a bare database name rather than
    a complete db-ref.  It must still be constrained to the current
    workspace's business database.
    """
    context = resolve(workspace_id)
    if not context.business_db_ref:
        raise WorkspaceBusinessNotBound(context.workspace_id)
    expected = business_database_name(context.business_db_ref)
    if not expected or _text(db_name) != _text(expected):
        raise WorkspaceRefNotAllowed(
            f"database {db_name!r} is not allowed for workspace={context.workspace_id}"
        )
    return context.business_db_ref


def business_db_ref(workspace_id: str | None = None) -> str:
    """当前工作空间的业务库 ref——未绑定时大声拒绝（WORKSPACE_BUSINESS_NOT_BOUND）。

    唯一收口点：下游（db_connector 双路由 / 编排 / 巡检 / CLI）取业务库必须经此，
    防空 ref 静默流入任务与查询链路。
    """
    context = resolve(workspace_id)
    if not context.business_db_ref:
        raise WorkspaceBusinessNotBound(context.workspace_id)
    return context.business_db_ref


def metadata_db_ref(workspace_id: str | None = None) -> str:
    """Return the metadata ref, reusing the selected scope for the same workspace."""
    requested = _text(workspace_id) or _current_workspace_id.get()
    if requested and requested == _current_workspace_id.get():
        return current_workspace().metadata_db_ref
    return resolve(workspace_id).metadata_db_ref


def sanitize_ref(db_ref: str) -> str:
    """db-ref 脱敏摘要（决策八-4）：只留 type+database，不带 host/凭据。

    manifest、task_run、日志、dwcli 回显共用这一套，防原始 URI 泄露主机/密码。
    sqlite 路径仅保留文件名。
    """
    if not db_ref:
        return ""
    try:
        from ..access import db_connector

        spec = db_connector.parse_db_ref(db_ref)
        kind = spec.get("type", "sqlite")
        if kind == "sqlite":
            return f"sqlite:{Path(_text(spec.get('path'))).name}"
        if kind == "duckdb":
            return f"duckdb:{Path(_text(spec.get('location'))).name}"
        database = _text(spec.get("database"))
        return f"{kind}:{database}"
    except Exception:
        # 解析失败时只保留 scheme，绝不上抛原始 ref
        return db_ref.split("://", 1)[0] + ":?" if "://" in db_ref else "?"


def audit_summary(workspace_id: str | None = None) -> dict:
    """审计留痕摘要（决策八-3/4）：workspace_id + 双 ref 脱敏摘要。

    task_run / manifest / inspection 落库共用。不含凭据与主机名。
    """
    ctx = resolve(workspace_id)
    return {
        "workspace_id": ctx.workspace_id,
        "business_ref": sanitize_ref(ctx.business_db_ref),
        "metadata_ref": sanitize_ref(ctx.metadata_db_ref),
    }
