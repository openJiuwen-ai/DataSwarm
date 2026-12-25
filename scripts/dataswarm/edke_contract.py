#!/usr/bin/env python3
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""导出数据知识引擎 ``/v1`` 接口的契约文件，并核对仓库里的文件和代码一致。

OpenAPI 文档和「旧地址 → /v1 接口」映射表都由接口登记生成，不手工维护::

    python scripts/dataswarm/edke_contract.py            # 写入 docs/specs/（S_17 契约产物）
    python scripts/dataswarm/edke_contract.py --check    # 只核对；不一致时退出码为 1

``--check`` 用在提交前和流水线里：改了接口却忘记重新导出时，这里会报出来。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
SPEC_DIR = REPO_ROOT / "docs" / "specs"
OPENAPI_FILE = SPEC_DIR / "S_17_edke-v1.openapi.json"
MAPPING_FILE = SPEC_DIR / "S_17_edke-v1-legacy-mapping.md"


def build_documents() -> tuple[str, str]:
    """Return the OpenAPI document and the legacy-route mapping as text."""
    from dataswarm.knowledge.service.v1 import openapi, registry
    from dataswarm.knowledge.service.v1.retired import RETIRED_LEGACY_ROUTES

    router = registry.load()
    document = openapi.build_document(router)
    rows = openapi.legacy_mapping(router)
    lines = [
        "# 旧地址 → `/v1` 接口映射表",
        "",
        "> 本文件由 `scripts/dataswarm/edke_contract.py` 从接口登记生成，不要手工修改。",
        "> 「取代的旧地址」写在每个 `/v1` 接口的 `legacy` 声明里；退役清单在",
        "> `dataswarm/knowledge/service/v1/retired.py`。",
        "",
        f"共 {len(rows)} 条映射、{len(RETIRED_LEGACY_ROUTES)} 条退役。",
        "一条旧接口拆成多个 `/v1` 接口时（例如按请求体里的 `action` 拆分），旧地址会在多行里出现。",
        "",
        "## 接手的旧地址",
        "",
        "| 旧地址 | `/v1` 接口 | operationId | 用途 |",
        "|---|---|---|---|",
    ]
    lines.extend(
        f"| `{row['legacy_method']} {row['legacy_path']}` | `{row['method']} {row['path']}` | "
        f"`{row['operation_id']}` | {row['summary']} |"
        for row in rows
    )
    lines += [
        "",
        "## 退役的旧地址",
        "",
        "| 旧地址 | 原因 |",
        "|---|---|",
    ]
    lines.extend(f"| `{route}` | {reason} |" for route, reason in sorted(RETIRED_LEGACY_ROUTES.items()))
    return openapi.dump(document), "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    """Write or check the contract files.

    Args:
        argv: Command-line arguments; ``--check`` compares instead of writing.

    Returns:
        The process exit code: 0 when the files are current, 1 when ``--check`` found a difference.
    """
    parser = argparse.ArgumentParser(prog="edke_contract", description="导出 /v1 接口契约（OpenAPI 与旧地址映射表）")
    parser.add_argument("--check", action="store_true", help="只核对仓库里的文件是否与代码一致，不写入")
    args = parser.parse_args(argv)
    SPEC_DIR.mkdir(parents=True, exist_ok=True)
    openapi_text, mapping_text = build_documents()
    stale: list[str] = []
    for path, text in ((OPENAPI_FILE, openapi_text), (MAPPING_FILE, mapping_text)):
        if args.check:
            current = path.read_text(encoding="utf-8") if path.is_file() else ""
            if current != text:
                stale.append(str(path.relative_to(REPO_ROOT)))
        else:
            path.write_text(text, encoding="utf-8")
            print(f"[OK] 已写入 {path.relative_to(REPO_ROOT)}")
    if stale:
        print(f"[FAIL] 契约文件与接口登记不一致，请运行 python scripts/dataswarm/edke_contract.py：{stale}",
              file=sys.stderr)
        return 1
    if args.check:
        print("[OK] 契约文件与接口登记一致")
    return 0


if __name__ == "__main__":
    sys.exit(main())
