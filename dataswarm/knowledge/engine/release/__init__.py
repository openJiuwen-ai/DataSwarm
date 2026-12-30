# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Release 模型：不可变语义快照的发布、导入与台账。

- ``content``：内容采集、canonical 化与逻辑摘要
- ``objects``：内容寻址的对象存储（本机文件适配）
- ``store``：dw_workspace_releases 台账与 active 指针 DAO
- ``service``：发布/导入/查询编排（业务入口）
- ``reader``：消费读用的进程内内容读取器（按空间+版本缓存）
"""

from .service import (  # noqa: F401
    ContentValidationError,
    ReleaseStrictError,
    activate,
    clear,
    get_release,
    import_release,
    list_releases,
    load_release_content,
    publish,
    release_validation,
    validate_working_copy,
    working_copy_summary,
)
