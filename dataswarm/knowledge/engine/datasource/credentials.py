# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""数据源凭据提供器：把凭据解析从连接器与元库读写中独立出来。

个人版由 :class:`LocalCredentialProvider` 读取工作空间元库 ``dw_datasources`` 里的既有凭据
格式；企业版由外部适配器实现同一接口，按 ``credential_ref`` 从 Secret Manager 取当前版本。
调用方只通过 :func:`resolve_source_credential` 取凭据，不从元库配置里直接抄密码；提供器不可用
时抛 :class:`CredentialUnavailableError`，不得退回陈旧缓存凭据建新连接。
"""

from __future__ import annotations

import contextlib
import threading
from abc import ABC, abstractmethod
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from typing import Any

from ..access.connectors.errors import CredentialUnavailableError


@dataclass(frozen=True)
class SourceCredential:
    """一次凭据解析结果。

    Attributes:
        workspace_id: 凭据所属工作空间。
        source_id: 凭据所属数据源。
        credential_ref: 外部凭据引用；个人版本地凭据为空串。
        version: 凭据版本；变化时调用方必须换新连接池，旧池停止分配并排空。
        values: 叠加到数据源非敏感配置上的凭据字段（如 ``password``）。
    """

    workspace_id: str
    source_id: str
    credential_ref: str
    version: str
    values: Mapping[str, Any]


class CredentialProvider(ABC):
    """按工作空间/数据源解析当前凭据的接口；个人与企业适配器实现同一契约。"""

    @abstractmethod
    def get_credential(self, workspace_id: str, source_id: str, credential_ref: str = "") -> SourceCredential:
        """Return the current credential for a source.

        Raises:
            CredentialUnavailableError: The credential cannot be resolved right now.
        """

    @abstractmethod
    def credential_version(self, workspace_id: str, source_id: str, credential_ref: str = "") -> str:
        """Return the current credential version without exposing secret values."""


class LocalCredentialProvider(CredentialProvider):
    """个人版：从工作空间元库的 ``dw_datasources.config`` 读取既有凭据格式。"""

    def _row(self, workspace_id: str, source_id: str) -> dict[str, Any]:
        from . import store

        row = store.get_source(source_id, workspace_id=workspace_id or None)
        if row is None or (workspace_id and row.get("workspace_id") != workspace_id):
            raise CredentialUnavailableError("source credential is unavailable")
        return row

    @staticmethod
    def _validate_ref(row: Mapping[str, Any], credential_ref: str) -> None:
        ref = str(row.get("credential_ref") or "")
        if ref or credential_ref:
            # 外部 secret 引用由企业 Provider 解析；本地元库不保存其明文。
            raise CredentialUnavailableError("credential reference requires an external credential provider")

    @staticmethod
    def _values(row: Mapping[str, Any]) -> dict[str, Any]:
        try:
            from . import registry

            adapter = registry.get_source_type(str(row.get("source_type") or ""))
        except ValueError:
            return {}
        config = dict(row.get("config") or {})
        return {key: config[key] for key in sorted(adapter.secret_keys()) if key in config}

    @staticmethod
    def _version(row: Mapping[str, Any]) -> str:
        return str(int(row.get("credential_version") or 1))

    def from_row(self, row: Mapping[str, Any]) -> SourceCredential:
        """Build a credential from an already loaded source row (the request-time fast path)."""
        workspace_id = str(row.get("workspace_id") or "")
        source_id = str(row.get("source_id") or "")
        credential_ref = str(row.get("credential_ref") or "")
        self._validate_ref(row, credential_ref)
        return SourceCredential(
            workspace_id=workspace_id,
            source_id=source_id,
            credential_ref=credential_ref,
            version=self._version(row),
            values=self._values(row),
        )

    def get_credential(self, workspace_id: str, source_id: str, credential_ref: str = "") -> SourceCredential:
        row = self._row(workspace_id, source_id)
        self._validate_ref(row, credential_ref)
        return SourceCredential(
            workspace_id=str(row.get("workspace_id") or workspace_id),
            source_id=str(row.get("source_id") or source_id),
            credential_ref=str(row.get("credential_ref") or credential_ref),
            version=self._version(row),
            values=self._values(row),
        )

    def credential_version(self, workspace_id: str, source_id: str, credential_ref: str = "") -> str:
        row = self._row(workspace_id, source_id)
        self._validate_ref(row, credential_ref)
        return self._version(row)


_local_provider = LocalCredentialProvider()
_provider: CredentialProvider | None = None
_provider_lock = threading.Lock()


def get_credential_provider() -> CredentialProvider:
    """Return the configured provider, or the personal local provider by default."""
    with _provider_lock:
        return _provider or _local_provider


def set_credential_provider(provider: CredentialProvider | None) -> None:
    """Install a process-wide provider (mainly for enterprise adapters and tests)."""
    global _provider
    with _provider_lock:
        _provider = provider


@contextlib.contextmanager
def use_credential_provider(provider: CredentialProvider | None) -> Iterator[None]:
    """Temporarily switch the process-wide provider, restoring the previous one on exit."""
    global _provider
    with _provider_lock:
        previous = _provider
        _provider = provider
    try:
        yield
    finally:
        with _provider_lock:
            _provider = previous


def resolve_source_credential(row: Mapping[str, Any]) -> SourceCredential:
    """Resolve the current credential for a loaded source row.

    ``LocalCredentialProvider`` reads secrets from the row itself (the metadata store already
    returned it for this request), while an external provider reads by ``credential_ref`` and
    may fail with ``CredentialUnavailableError`` without falling back to stale secrets.
    """
    provider = get_credential_provider()
    if isinstance(provider, LocalCredentialProvider):
        return provider.from_row(row)
    return provider.get_credential(
        str(row.get("workspace_id") or ""),
        str(row.get("source_id") or ""),
        str(row.get("credential_ref") or ""),
    )


__all__ = [
    "CredentialProvider",
    "LocalCredentialProvider",
    "SourceCredential",
    "get_credential_provider",
    "resolve_source_credential",
    "set_credential_provider",
    "use_credential_provider",
]
