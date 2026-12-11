# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""引擎自己给日志和错误详情脱敏，不再调用基座的函数。

引擎里会带出凭据的文本有两类：数据源的连接串，模型和嵌入接口的密钥与令牌。
"""

from __future__ import annotations

import pytest

from dataswarm.knowledge.engine.common.redact import mask_sensitive


@pytest.mark.parametrize(
    "text,expected",
    [
        # 连接串：用户名和密码都不展示，主机和端口保留
        ("mysql://app:secret@10.0.0.1:3306/sales", "mysql://***@10.0.0.1:3306/sales"),
        ("mysql://root@10.0.0.1:3306/sales", "mysql://***@10.0.0.1:3306/sales"),
        (
            "postgresql://u:p%40ss@db.example:5432/x?sslmode=require",
            "postgresql://***@db.example:5432/x?sslmode=require",
        ),
        # 键值对和 JSON 写法
        ("api_key=sk-abcdef123456", "api_key=***"),
        ('{"api_key": "sk-abcdef123456", "model": "m"}', '{"api_key": "***", "model": "m"}'),
        ("API_KEY: abc", "API_KEY: ***"),
        ("password=hunter2 user=bob", "password=*** user=bob"),
        ("X-Jiuwen-Struct-Change-Token: abc.def", "X-Jiuwen-Struct-Change-Token: ***"),
        # 请求头和带前缀的密钥
        ("Authorization: Bearer eyJhbGciOi.abc", "Authorization: Bearer ***"),
        ("request failed for sk-abcdef123456", "request failed for ***"),
    ],
)
def test_credentials_are_masked(text, expected):
    assert mask_sensitive(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "max_tokens=32768",
        "token_count: 12",
        '{"model": "m", "verify_ssl": true}',
        "table sales_order has 120 rows",
        "Connection refused",
    ],
)
def test_ordinary_text_is_untouched(text):
    assert mask_sensitive(text) == text


def test_non_string_input():
    assert mask_sensitive(None) == ""
    assert mask_sensitive(ValueError("api_key=abc")) == "api_key=***"
