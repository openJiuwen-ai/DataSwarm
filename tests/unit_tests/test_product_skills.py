# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Product assets are deployed independently of the base and without overwriting user state."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import shutil

import pytest

from dataswarm.skill_runtime import ensure_product_skills


@pytest.fixture
def assets(tmp_path):
    source = tmp_path / "source"
    for name in ("demo", "hidden", "_dw_common"):
        path = source / name
        path.mkdir(parents=True)
        (path / "shared.py").write_text("version one\n", encoding="utf-8")
        if not name.startswith("_"):
            (path / "SKILL.md").write_text(f"---\nname: {name}\ndescription: test\n---\n# Skill\n", encoding="utf-8")
    (source / "catalog.json").write_text(json.dumps({"hidden": ["hidden"], "shared": ["_dw_common"]}), encoding="utf-8")
    return source


def test_deploy_update_remove_and_preserve_user_files(assets, tmp_path):
    data = tmp_path / "data"
    runtime = data / "profile/agent/workspace/skills"
    first = ensure_product_skills(data, source=assets)
    assert first["skills"] == 1
    assert (runtime / "demo/SKILL.md").is_file()
    assert (runtime / "_dw_common/shared.py").is_file()
    assert not (runtime / "hidden").exists()
    assert ensure_product_skills(data, source=assets)["updated"] == 0
    (runtime / "demo/evolutions.json").write_text("user evolution", encoding="utf-8")
    (runtime / "user-skill").mkdir()
    (runtime / "demo/shared.py").write_text("user edited static file", encoding="utf-8")
    (assets / "demo/shared.py").write_text("version two\n", encoding="utf-8")
    changed = ensure_product_skills(data, source=assets)
    assert changed["backed_up"] == 1
    backups = list((data / "backups/skills").glob("*/demo/shared.py"))
    assert backups[0].read_text(encoding="utf-8") == "user edited static file"
    (assets / "demo/shared.py").unlink()
    removed = ensure_product_skills(data, source=assets)
    assert removed["removed"] == 1
    assert not (runtime / "demo/shared.py").exists()
    assert (runtime / "demo/evolutions.json").read_text(encoding="utf-8") == "user evolution"
    assert (runtime / "user-skill").is_dir()


def test_existing_visibility_is_not_reset(assets, tmp_path):
    data = tmp_path / "data"
    runtime = data / "profile/agent/workspace/skills"
    runtime.mkdir(parents=True)
    before = {
        "installed_plugins": [{"name": "demo", "enabled": False}],
        "disabled_skills": ["demo"],
        "local_skills": ["user"],
    }
    (runtime / "skills_state.json").write_text(json.dumps(before), encoding="utf-8")
    ensure_product_skills(data, source=assets)
    assert json.loads((runtime / "skills_state.json").read_text(encoding="utf-8")) == before


def test_concurrent_startup_is_idempotent(assets, tmp_path):
    data = tmp_path / "data"
    with ThreadPoolExecutor(max_workers=3) as pool:
        reports = list(pool.map(lambda _: ensure_product_skills(data, source=assets), range(3)))
    assert sum(x["updated"] for x in reports) == 3
    state = json.loads((data / "profile/agent/workspace/skills/skills_state.json").read_text(encoding="utf-8"))
    assert [x["name"] for x in state["installed_plugins"]] == ["demo"]


def test_removed_skill_unregisters_only_product_owned_entries(assets, tmp_path):
    data = tmp_path / "data"
    ensure_product_skills(data, source=assets)
    shutil.rmtree(assets / "demo")
    ensure_product_skills(data, source=assets)
    state = json.loads((data / "profile/agent/workspace/skills/skills_state.json").read_text(encoding="utf-8"))
    assert state["installed_plugins"] == []


def test_path_in_state_cannot_escape_runtime(assets, tmp_path):
    data = tmp_path / "data"
    runtime = data / "profile/agent/workspace/skills"
    runtime.mkdir(parents=True)
    (runtime / ".dataswarm-skills.json").write_text(
        json.dumps({"files": {"../../escape.py": "a"}, "skills": []}), encoding="utf-8"
    )
    with pytest.raises(ValueError, match="leaves runtime"):
        ensure_product_skills(data, source=assets)
