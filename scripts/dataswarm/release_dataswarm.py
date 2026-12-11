#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Build a DataSwarm wheel from a complete source tree.

Both ordinary public MRs and patch MRs first call assemble_build.py, which creates
a complete independent build repository from public product code and the pinned base subtree.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

# Windows 管道下 stdout 默认 cp936 会把中文输出变乱码——统一 UTF-8 边界
if sys.stdout.encoding and sys.stdout.encoding.lower() not in ("utf-8", "utf8"):
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")

SCRIPTS = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS))


def _run(script: str, *extra: str) -> None:
    print(f"\n>>> python scripts/dataswarm/{script} {' '.join(extra)}")
    proc = subprocess.run([sys.executable, str(SCRIPTS / script), *extra])
    if proc.returncode != 0:
        print(f"[FAIL] {script} 退出码 {proc.returncode}，发布中止", file=sys.stderr)
        sys.exit(proc.returncode)


def main() -> int:
    # 原样转发全部参数（--version / --skip-frontend-build 都由 build_dataswarm_dist.py
    # 自己解析）——此前只转发 --skip-frontend-build，CI 指定的 --version 被静默吞掉，
    # 产物版本恒为 pyproject 缺省值。
    _run("build_dataswarm_dist.py", *sys.argv[1:])

    print("\n[RELEASE] 门禁全过，产物就绪：")
    release_dir = SCRIPTS.parent.parent / "dist" / "dataswarm-release"  # 仓根/dist（SCRIPTS=scripts/dataswarm/）
    print("── 发布产物（跨平台 whl）──")
    for f in sorted(release_dir.glob("*")):
        print(f"  {f.name}  ({f.stat().st_size:,} bytes)")
    print("\n  安装: pip install <whl> -> dataswarm-init -> dataswarm-start")
    return 0


if __name__ == "__main__":
    sys.exit(main())
