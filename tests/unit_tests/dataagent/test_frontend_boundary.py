# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Guard: the iframe business frontend lives in product source and the base patch is clean."""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
FRONTEND_SRC = ROOT / "dataswarm" / "frontend" / "src"
PATCH = ROOT / "dataswarm" / "patch" / "dataswarm.patch"

FORBIDDEN_IMPORTS = (
    "jiuwenswarm/",
    "features/webui/",
    "services/webClient",
    "stores/sessionStore",
    "stores/chatStore",
    "features/settings/",
)
SIX_PAGE_PATCH_PREFIXES = (
    "jiuwenswarm/channels/web/frontend/src/features/data-management/",
    "jiuwenswarm/channels/web/frontend/src/features/datasource/",
    "jiuwenswarm/channels/web/frontend/src/features/metricsV2/",
    "jiuwenswarm/channels/web/frontend/src/features/semanticBrowser/",
    "jiuwenswarm/channels/web/frontend/src/features/dashboard/components/GlossaryApp",
    "jiuwenswarm/channels/web/frontend/src/features/dashboard/components/KnowledgeApp",
    "jiuwenswarm/channels/web/frontend/src/features/dashboard/components/KnowledgeReviewPage",
    "jiuwenswarm/channels/web/frontend/src/features/dashboard/components/TermListPage",
)


def test_product_frontend_has_no_host_frontend_imports():
    violations = []
    for path in FRONTEND_SRC.rglob("*"):
        if path.suffix not in {".ts", ".tsx", ".js", ".jsx"}:
            continue
        text = path.read_text(encoding="utf-8", errors="ignore")
        for marker in FORBIDDEN_IMPORTS:
            if marker in text:
                violations.append(f"{path.relative_to(FRONTEND_SRC)}: {marker}")
    assert violations == []


def test_product_frontend_contains_six_pages_and_embed_routes():
    embed = (FRONTEND_SRC / "EmbedApp.tsx").read_text(encoding="utf-8")
    for page_id in ("data-management", "data-source", "metrics-v2", "glossary",
                    "business-knowledge", "semantic-browser"):
        assert page_id in embed
    for component in ("DataManagementApp", "DataSourceApp", "MetricsV2App", "GlossaryApp",
                      "KnowledgeApp", "SemanticBrowserApp"):
        assert component in embed
    assert "workspace_id" in embed and "embed" in embed


def test_base_patch_has_no_six_page_frontend_files():
    paths = re.findall(r"^diff --git a/(\S+) b/", PATCH.read_text(encoding="utf-8", errors="replace"), re.MULTILINE)
    offending = [p for p in paths if p.startswith(SIX_PAGE_PATCH_PREFIXES)]
    assert offending == []


def test_base_patch_only_touches_base_source():
    paths = re.findall(r"^diff --git a/(\S+) b/", PATCH.read_text(encoding="utf-8", errors="replace"), re.MULTILINE)
    outside = [p for p in paths if not p.startswith("jiuwenswarm/")]
    assert outside == []


def test_analysis_panel_and_notifications_stay_out_of_base_patch():
    patch = PATCH.read_text(encoding="utf-8")
    additions = "\n".join(line for line in patch.splitlines() if line.startswith("+"))
    for marker in (
        "gateway/channel_manager/web/analysis_http.py",
        "attach_analysis_routes",
        "/internal/analysis/notify",
        "chat.analysis_updated",
        "features/analysisWorkbench/",
        "features/analysisTrace/",
        "dataswarm.analysis.panel",
    ):
        assert marker not in additions, marker
