# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""timeutil 契约测试：格式矩阵 + 长度 + 往返 + 排序同构（时区策略统一的硬门禁）。

锁死四件事：
- now_iso 产出 25 字符 ``+HH:MM`` 格式（VARCHAR(30) 契约，勿加微秒）
- now_db_datetime 产出 19 字符 naive 空格格式（B 族 MySQL DATETIME 硬约束）
- parse_ts 全格式矩阵：naive / +0800 / +08:00 / Z / 空格 / 小数秒，naive 按本地
- 字符串排序与时刻排序同构（策略 C2 的核心性质，前缀 19 字符决定次序）
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

import pytest

from dataswarm.knowledge.engine.common import timeutil

TZ_PLUS_8 = timezone(timedelta(hours=8))


# ==========================================================================
# now_iso / now_db_datetime：产出格式契约
# ==========================================================================

class TestNowFormats:
    def test_now_iso_shape(self):
        v = timeutil.now_iso()
        assert len(v) == 25
        assert re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}[+-]\d{2}:\d{2}", v), v

    def test_now_iso_roundtrip_parseable(self):
        v = timeutil.now_iso()
        dt = timeutil.parse_ts(v)
        assert dt is not None and dt.tzinfo is not None
        # 与当前时刻差不超过 2 秒（截秒 + 执行耗时）
        assert abs((dt - datetime.now().astimezone()).total_seconds()) <= 2

    def test_now_db_datetime_shape(self):
        v = timeutil.now_db_datetime()
        assert len(v) == 19
        assert re.fullmatch(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}", v), v
        assert "T" not in v and "+" not in v and "Z" not in v  # MySQL DATETIME 可收


# ==========================================================================
# parse_ts：格式矩阵（naive 按本地）
# ==========================================================================

class TestParseTsMatrix:
    def test_naive_iso_means_local(self):
        assert timeutil.parse_ts("2026-10-27T12:00:00") == datetime(2026, 10, 27, 12, 0, 0).astimezone()

    def test_naive_space_separated_means_local(self):
        assert timeutil.parse_ts("2026-10-27 12:00:00") == datetime(2026, 10, 27, 12, 0, 0).astimezone()

    def test_offset_with_colon(self):
        assert timeutil.parse_ts("2026-10-27T12:00:00+08:00") == datetime(
            2026, 10, 27, 12, 0, 0, tzinfo=TZ_PLUS_8)

    def test_offset_without_colon(self):
        assert timeutil.parse_ts("2026-10-27T12:00:00+0800") == datetime(
            2026, 10, 27, 12, 0, 0, tzinfo=TZ_PLUS_8)

    def test_utc_z_suffix(self):
        assert timeutil.parse_ts("2026-10-27T04:00:00Z") == datetime(
            2026, 10, 27, 4, 0, 0, tzinfo=timezone.utc)

    def test_fractional_seconds_with_basic_offset(self):
        dt = timeutil.parse_ts("2026-10-27T09:46:03.250+0800")
        assert dt == datetime(2026, 10, 27, 9, 46, 3, 250000, tzinfo=TZ_PLUS_8)

    def test_empty_and_garbage_return_none(self):
        assert timeutil.parse_ts(None) is None
        assert timeutil.parse_ts("") is None
        assert timeutil.parse_ts("   ") is None
        assert timeutil.parse_ts("not-a-timestamp") is None

    def test_result_always_aware(self):
        for v in ("2026-10-27T12:00:00", "2026-10-27T12:00:00+08:00", "2026-10-27 12:00:00"):
            assert timeutil.parse_ts(v).tzinfo is not None


# ==========================================================================
# parse_ts_strict：失败即 ValueError
# ==========================================================================

class TestParseTsStrict:
    def test_ok_value(self):
        assert timeutil.parse_ts_strict("2026-10-27T12:00:00+08:00") == datetime(
            2026, 10, 27, 12, 0, 0, tzinfo=TZ_PLUS_8)

    @pytest.mark.parametrize("bad", [None, "", "not-a-timestamp"])
    def test_bad_raises(self, bad):
        with pytest.raises(ValueError):
            timeutil.parse_ts_strict(bad)


# ==========================================================================
# 策略 C2 核心性质：字符串排序与时刻排序同构
# ==========================================================================

class TestSortInvariants:
    def test_string_sort_matches_moment_sort(self):
        rows = [
            "2026-10-27T12:00:00+08:00",
            "2026-10-27T11:59:59+0800",
            "2026-10-27T12:00:01",
            "2026-10-26T23:59:59Z",
        ]
        assert sorted(rows) == sorted(rows, key=lambda s: timeutil.parse_ts(s))

    def test_prefix_identical_across_formats(self):
        same_moment = [
            "2026-10-27T12:00:00+08:00",
            "2026-10-27T12:00:00+0800",
            "2026-10-27T12:00:00",  # 本地 = +08:00 时同刻
        ]
        # 前 19 字符（墙钟）完全一致——SQL 字符串比较/ORDER BY 的兼容根基
        assert len({s[:19] for s in same_moment}) == 1
