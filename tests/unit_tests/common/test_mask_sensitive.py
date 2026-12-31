# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""mask_sensitive 的连接串 URL 凭据脱敏（F-083 P2 配套）。

semantic 采集失败的 error_json detail 会携带异常原文——异常消息可能含
连接串（test_failed_recollection_keeps_previous_snapshot_and_dictionary 锁定），
``scheme://user:password@host`` 内嵌密码形态此前是脱敏正则族的缺口。
"""
from __future__ import annotations

from jiuwenswarm.common.utils import mask_sensitive


def test_url_password_is_masked_with_fingerprint():
    masked = mask_sensitive("postgresql://private-user:private-password@db/shop")
    assert "private-password" not in masked
    assert masked.startswith("postgresql://private-user:")
    assert "@db/shop" in masked
    assert "******" in masked  # 掩码本体（fp 指纹可选随附）


def test_url_password_masked_across_schemes():
    for scheme in ("mysql", "postgres", "duckdb", "http", "redis"):
        masked = mask_sensitive(f"{scheme}://u:secret-pw@127.0.0.1:3306/db")
        assert "secret-pw" not in masked, scheme


def test_url_password_with_unescaped_delimiters_is_masked():
    for password in ("p#ssw0rd", "pw?ssw0rd"):
        assert password not in mask_sensitive(f"mysql://u:{password}@h:3306/db"), password
        assert password not in mask_sensitive(f'{{"dsn": "mysql://u:{password}@h/db"}}'), password


def test_url_password_without_username_is_masked():
    assert "only-pw99" not in mask_sensitive("redis://:only-pw99@h:6379/0")


def test_url_without_password_untouched():
    text = "mysql://root@127.0.0.1:3306/biz_eval"
    assert mask_sensitive(text) == text


def test_plain_url_untouched():
    text = "https://example.com/a/b?x=1"
    assert mask_sensitive(text) == text


def test_url_password_inside_longer_message():
    masked = mask_sensitive(
        "failed to connect: postgresql://app:app-pass@10.0.0.1:5432/analytics (timeout)")
    assert "app-pass" not in masked
    assert "postgresql://app:" in masked
    assert "@10.0.0.1:5432/analytics" in masked
