# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""知识服务中的分析运行时：召回、编排、worker、预算、证据与报告。

主模型通过会话客户端请求分析动作，业务选择由模型决定；服务拥有执行及账本。
worker 使用隔离任务上下文调用模型，最终 SQL 统一经过授权与只读边界。
"""
