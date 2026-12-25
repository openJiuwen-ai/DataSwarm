# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""数据知识引擎的正式 ``/v1`` 接口：登记、分发、校验、幂等和 OpenAPI 文档。

入口是 :func:`dataswarm.knowledge.service.v1.router.dispatch`；HTTP 层和进程内的调用方都走它。
各业务域的接口在 ``domains/`` 下，由 :mod:`dataswarm.knowledge.service.v1.registry` 汇总登记。
"""
