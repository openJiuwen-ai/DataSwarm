from __future__ import annotations

import pytest

from dataswarm.knowledge.engine.release import archive


def test_package_release_rejects_legacy_content() -> None:
    with pytest.raises(archive.PackageFormatError, match="只支持当前"):
        archive.package_release({"format_version": 1, "assets": {}, "physical_refs": {"source_ids": []}})
