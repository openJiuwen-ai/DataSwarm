#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Thin JSON client for the task service; no local orchestration or mutable ledger."""
from __future__ import annotations

import sys
from pathlib import Path

# flow 包就近解析（与 _dw_common 同一原则）：脚本目录 = 包父目录，dev
# （resources/.../scripts/）与 runtime（~/.dataswarm/.../scripts/）布局一致。
sys.path.insert(0, str(Path(__file__).resolve().parent))

from flow.runtime_cli import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
