# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""引擎写出 JSON：业务模块产生的数值要能写成普通的 JSON 数字。

向量检索的分数等值来自第三方数值库，不是内置的 float。写出时原样返回的话，
JSON 编码会把它误判成循环引用，整个接口变成 400。
"""

from __future__ import annotations

import datetime
import decimal
import json

import numpy
import pytest

from dataswarm.knowledge.service.handler_base import json_safe


def test_numeric_library_scalars_are_written_as_plain_numbers():
    payload = {"score": numpy.float32(0.87), "hits": [{"rank": numpy.int64(3)}]}
    text = json.dumps(payload, default=json_safe)
    assert json.loads(text) == {"score": pytest.approx(0.87), "hits": [{"rank": 3}]}


def test_plain_values_are_left_alone():
    assert json_safe(None) is None
    assert json_safe(3) == 3 and json_safe(2.5) == 2.5 and json_safe(True) is True
    assert json_safe("文本") == "文本"


def test_dates_decimals_and_bytes_are_still_converted():
    assert json_safe(datetime.date(2026, 12, 8)) == "2026-12-08"
    assert json_safe(decimal.Decimal("1.25")) == 1.25
    assert json_safe(b"ok") == "ok"
