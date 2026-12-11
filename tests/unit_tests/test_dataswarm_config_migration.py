# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""DataSwarm regressions extracted from base tests; unchanged base cases are excluded."""

from pathlib import Path
import yaml
from jiuwenswarm.common.config import migrate_config_from_template


def test_migrate_config_from_template_preserves_user_owned_fields(tmp_path: Path):
    """迁移不得清除模板没有的用户自定义段（2026-11-02 实测：版本号变更触发
    迁移曾把顶层 open_analysis_enabled 与 eval 段静默清空）。"""
    template_path = tmp_path / "template.yaml"
    user_config_path = tmp_path / "config.yaml"
    template_path.write_text(
        "\nconfig_version: 0.2.5.beta1\npreferred_language: zh\ndataagent:\n  disable_cron_tools: true\n",
        encoding="utf-8",
    )
    user_config_path.write_text(
        "\nconfig_version: 0.0.1.old\npreferred_language: en\nopen_analysis_enabled: true\neval:\n  mysql_host: 127.0.0.1\n  mysql_port: 33071\ndataagent:\n  disable_cron_tools: false\n  user_extra_key: kept\n",
        encoding="utf-8",
    )
    assert migrate_config_from_template(template_path, user_config_path) is True
    migrated = yaml.safe_load(user_config_path.read_text(encoding="utf-8"))
    assert migrated["open_analysis_enabled"] is True
    assert migrated["eval"]["mysql_port"] == 33071
    assert migrated["preferred_language"] == "en"
    assert migrated["dataagent"]["disable_cron_tools"] is False
    assert migrated["dataagent"]["user_extra_key"] == "kept"
