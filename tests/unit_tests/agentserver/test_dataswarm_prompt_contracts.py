# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""DataSwarm regressions extracted from base tests; unchanged base cases are excluded."""

from jiuwenswarm.agents.harness.common.prompt.prompt_builder import build_agent_identity_prompt


def test_build_agent_identity_prompt_contains_data_access_red_lines():
    prompt_cn = build_agent_identity_prompt(language="zh")
    assert "## 数据访问红线（不可绕过）" in prompt_cn
    assert "dw-*" in prompt_cn and "dwcli" in prompt_cn
    assert "大声失败" in prompt_cn
    assert "禁止" in prompt_cn


def test_build_agent_identity_prompt_contains_data_access_red_lines_en():
    prompt_en = build_agent_identity_prompt(language="en")
    assert "## Data-Access Red Lines (non-negotiable)" in prompt_en
    assert "MUST" in prompt_en and "dw-*" in prompt_en
    assert "Fail loudly" in prompt_en
    assert "Never" in prompt_en


def test_build_agent_identity_prompt_contains_skill_usage_red_lines():
    prompt_cn = build_agent_identity_prompt(language="zh")
    assert "## skill 使用红线（不可绕过）" in prompt_cn
    assert "SKILL.md" in prompt_cn and "源码" in prompt_cn
    assert "问用户" in prompt_cn and "报错" in prompt_cn


def test_build_agent_identity_prompt_contains_skill_usage_red_lines_en():
    prompt_en = build_agent_identity_prompt(language="en")
    assert "## Skill-Usage Red Lines (non-negotiable)" in prompt_en
    assert "SKILL.md" in prompt_en and "source code" in prompt_en
    assert "ask the user" in prompt_en
