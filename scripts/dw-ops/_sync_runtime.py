#!/usr/bin/env python3
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Explicit development sync, sharing exactly the service startup implementation."""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from dataswarm.skill_runtime import main  # noqa: E402

if __name__ == "__main__":
    main()
