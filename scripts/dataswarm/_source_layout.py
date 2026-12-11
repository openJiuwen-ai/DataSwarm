# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Shared ownership boundary for upstream code and ordinary product documentation."""

from pathlib import PurePosixPath


BASE_SOURCE_DIRS = ("jiuwenswarm", "jiuwenbox")
BASE_SOURCE_PATHS = tuple(directory + "/" for directory in BASE_SOURCE_DIRS)


def is_base_source(path: str) -> bool:
    """Keep component documentation in ordinary MRs; retain executable skill/prompt resources."""
    item = PurePosixPath(path)
    documentation = "docs" in item.parts[1:] or item.name in {"AGENTS.md", "CONTRIBUTING.md"}
    documentation = documentation or item.name.upper().startswith(("README", "CHANGELOG"))
    return path.startswith(BASE_SOURCE_PATHS) and not documentation


# Public product delivery is explicit; upstream packaging/deployment tools stay in the base workspace.
PRODUCT_SCRIPT_DIRS = ("scripts/dataswarm/", "scripts/dev/", "scripts/dw-ops/", "scripts/verify/")
RETIRED_PRODUCT_SCRIPTS = {
    "scripts/dw-ops/migrate_metadata_to_bigdata.py",
    "scripts/dw-ops/token_report.py",
    "scripts/verify/verify_slimming.py",
}


def is_base_agent_guide(path: str) -> bool:
    """Base and companion trees never receive generated product AGENTS.md files."""
    return path.startswith(BASE_SOURCE_PATHS) and PurePosixPath(path).name == "AGENTS.md"


def is_product_delivery_path(path: str) -> bool:
    """Select ordinary product files without copying unrelated upstream root directories."""
    if path.startswith(BASE_SOURCE_PATHS):
        return False
    if path.startswith("deploy/"):
        return path.startswith("deploy/schema/")
    if path.startswith("packages/"):
        return path.startswith("packages/dwcli/")
    if path.startswith("scripts/"):
        return (path.startswith(PRODUCT_SCRIPT_DIRS) and path not in RETIRED_PRODUCT_SCRIPTS
                or path == "scripts/ci/run_ut_ci.sh")
    if path.startswith(".claude/"):
        return path.startswith(".claude/rules/")
    return path.startswith(("dataswarm/", "tests/", "docs/", "examples/", "third_party/playwright-mcp/")) or path in {
        ".gitattributes", ".gitignore", "AGENTS.md", "CONTRIBUTING.md", "LICENSE", "OPEN_SOURCE_SOFTWARE_NOTICE.md",
        "README.md", "README.zh.md", "SECURITY.md", "TESTING.md", "pyproject.toml", "pytest.ini", "uv.lock",
    }
