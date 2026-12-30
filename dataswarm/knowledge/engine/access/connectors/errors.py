# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""连接器对外暴露的稳定错误类型。"""


class ConnectorError(Exception):
    code = "connector_error"
    retryable = False


class ConnectorDependencyError(ConnectorError):
    code = "connector_dependency_missing"


class SourceNotFoundError(ConnectorError):
    code = "source_not_found"


class CredentialUnavailableError(ConnectorError):
    """凭据提供器暂时不可用或无法解析，不能退回陈旧缓存凭据建新连接。"""


class SourceDisabledError(ConnectorError):
    code = "source_disabled"


class QueryValidationError(ConnectorError):
    code = "query_validation_failed"


class ReadOnlyQueryError(QueryValidationError, ValueError):
    """``db_connector.query`` / ``query_dict`` 拒绝非只读 SQL。

    同时派生 ValueError：按 ValueError 或 QueryValidationError 捕获都能接住。
    """


class CapabilityUnsupportedError(ConnectorError):
    """数据源不支持所请求的能力。

    与 ConnectorDependencyError 区分：补装驱动不会改变该数据源的能力。
    """

    code = "capability_unsupported"


class FileAccessError(ConnectorError):
    code = "file_access_denied"
