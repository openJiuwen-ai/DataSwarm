# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""引擎读自己的配置文件 ``<数据目录>/config/knowledge.yaml``，不再读写基座的 ``config.yaml``。

文件里的节点名和原来从基座配置里读取的那几项保持一致。文件不存在时，
从基座的 ``config.yaml`` 复制一次模型相关的节点；之后只认引擎自己的文件。
"""

from __future__ import annotations

from pathlib import Path

import yaml

from dataswarm.knowledge.engine.common import config

BASE_CONFIG = """
gateway:
  port: 19001
models:
  enable_free_models: false
  defaults:
    - alias: main
      is_default: true
      model_client_config:
        model_name: ${DW_TEST_MODEL}
        api_base: http://gw/
        api_key: ${DW_TEST_KEY}
        client_provider: OpenAI
      model_config_obj:
        temperature: 0.3
        max_tokens: 32768
        context_window: 131072
  video:
    model_client_config:
      model_name: video-model
react:
  max_iterations: 30
  model_name: react-model
  context_engine_config:
    enabled: true
    context_window_tokens: 150000
ai_analysis:
  model_name: a1
  api_key: ${DW_TEST_KEY}
knowledge_extraction:
  model_name: k1
  api_base: http://k/
  api_key: kk
embed:
  embed_api_key: ${DW_TEST_EMBED_KEY}
  embed_base_url: http://emb/
  embed_model: bge-m3
endpoint_profile_overrides:
  gw.example: dashscope
"""


def _use_data_dir(monkeypatch, tmp_path: Path) -> Path:
    monkeypatch.setenv("JIUWENSWARM_DATA_DIR", str(tmp_path))
    (tmp_path / "config").mkdir(parents=True, exist_ok=True)
    return tmp_path / "config" / "knowledge.yaml"


def test_default_config_path_is_knowledge_yaml(monkeypatch, tmp_path):
    path = _use_data_dir(monkeypatch, tmp_path)
    assert config.default_config_path() == path


def test_resolve_env_vars_follows_shell_placeholder_semantics(monkeypatch):
    monkeypatch.setenv("DW_TEST_MODEL", "m-env")
    monkeypatch.delenv("DW_TEST_PROVIDER", raising=False)
    node = {
        "model_name": "${DW_TEST_MODEL}",
        "client_provider": "${DW_TEST_PROVIDER:-OpenAI}",
        "list": ["${DW_TEST_MODEL}"],
        "nested": {"api_key": "${DW_TEST_KEY}"},
        "max_tokens": 32768,
    }
    assert config.resolve_env_vars(node) == {
        "model_name": "m-env",
        "client_provider": "OpenAI",
        "list": ["m-env"],
        "nested": {"api_key": ""},
        "max_tokens": 32768,
    }
    # 与 bash 一致：变量设成了空串，也用默认值
    monkeypatch.setenv("DW_TEST_PROVIDER", "")
    assert config.resolve_env_vars("${DW_TEST_PROVIDER:-OpenAI}") == "OpenAI"


def test_load_config_reads_engine_file_and_resolves_placeholders(monkeypatch, tmp_path):
    path = _use_data_dir(monkeypatch, tmp_path)
    path.write_text("knowledge_extraction:\n  api_key: ${DW_TEST_KEY}\n", encoding="utf-8")
    monkeypatch.setenv("DW_TEST_KEY", "sk-test")
    assert config.load_config() == {"knowledge_extraction": {"api_key": "sk-test"}}
    # 原文保留占位符，写回时不会把环境变量的值固化进文件
    assert config.read_config()["knowledge_extraction"]["api_key"] == "${DW_TEST_KEY}"


def test_load_config_returns_empty_for_missing_explicit_file(tmp_path):
    missing = tmp_path / "nowhere.yaml"
    assert config.load_config(missing) == {}
    assert not missing.exists()


def test_load_config_tolerates_unreadable_file(tmp_path):
    broken = tmp_path / "broken.yaml"
    broken.write_text("a: [unclosed", encoding="utf-8")
    assert config.load_config(broken) == {}


def test_first_start_imports_model_nodes_from_base_config(monkeypatch, tmp_path):
    path = _use_data_dir(monkeypatch, tmp_path)
    (tmp_path / "config" / "config.yaml").write_text(BASE_CONFIG, encoding="utf-8")
    monkeypatch.setenv("DW_TEST_KEY", "sk-test")
    monkeypatch.setenv("DW_TEST_MODEL", "m1")
    monkeypatch.setenv("DW_TEST_EMBED_KEY", "emb-key")

    loaded = config.load_config()

    assert path.is_file()
    assert loaded["models"]["defaults"][0]["model_client_config"]["api_key"] == "sk-test"
    assert loaded["models"]["defaults"][0]["model_config_obj"]["context_window"] == 131072
    assert loaded["embed"] == {"api_key": "emb-key", "base_url": "http://emb/", "model": "bge-m3"}
    assert loaded["knowledge_extraction"] == {"model_name": "k1", "api_base": "http://k/", "api_key": "kk"}
    assert loaded["ai_analysis"]["model_name"] == "a1"
    assert loaded["endpoint_profile_overrides"] == {"gw.example": "dashscope"}
    assert loaded["context_window_tokens"] == 150000
    # 只有模型相关的节点被复制过来
    assert set(loaded) == {
        "models",
        "embed",
        "knowledge_extraction",
        "ai_analysis",
        "endpoint_profile_overrides",
        "context_window_tokens",
    }
    assert set(loaded["models"]) == {"defaults"}


def test_import_keeps_placeholders_instead_of_copying_secrets(tmp_path):
    imported = config.imported_base_nodes(yaml.safe_load(BASE_CONFIG))
    text = yaml.safe_dump(imported, allow_unicode=True, sort_keys=False)
    assert "${DW_TEST_KEY}" in text
    assert "${DW_TEST_EMBED_KEY}" in text
    assert "sk-test" not in text


def test_import_copies_react_model_node_when_present():
    base = yaml.safe_load(BASE_CONFIG)
    base["react"] = {
        "model_name": "react-model",
        "model_client_config": {"model_name": "react-client", "api_base": "http://react/", "api_key": "k"},
        "model_config_obj": {"max_tokens": 4096},
        "max_iterations": 30,
    }
    imported = config.imported_base_nodes(base)
    assert imported["react"] == {
        "model_name": "react-model",
        "model_client_config": {"model_name": "react-client", "api_base": "http://react/", "api_key": "k"},
        "model_config_obj": {"max_tokens": 4096},
    }


def test_base_config_is_read_only_and_imported_once(monkeypatch, tmp_path):
    path = _use_data_dir(monkeypatch, tmp_path)
    base = tmp_path / "config" / "config.yaml"
    base.write_text(BASE_CONFIG, encoding="utf-8")
    original = base.read_text(encoding="utf-8")
    config.load_config()
    # 导入不修改基座的配置文件
    assert base.read_text(encoding="utf-8") == original
    # 只导入一次：之后基座配置变了，引擎的配置不跟着变
    base.write_text(BASE_CONFIG + "\nai_analysis:\n  model_name: changed-in-base\n", encoding="utf-8")
    assert config.load_config()["ai_analysis"]["model_name"] == "a1"
    # 重新同步的办法：删掉引擎的配置文件，下次读取时重新导入
    path.unlink()
    assert config.load_config()["ai_analysis"]["model_name"] == "changed-in-base"


def test_nothing_is_imported_without_base_config(monkeypatch, tmp_path):
    path = _use_data_dir(monkeypatch, tmp_path)
    assert config.load_config() == {}
    assert not path.exists()


def test_nothing_is_imported_when_base_config_has_no_model_nodes(monkeypatch, tmp_path):
    path = _use_data_dir(monkeypatch, tmp_path)
    (tmp_path / "config" / "config.yaml").write_text("gateway:\n  port: 1\n", encoding="utf-8")
    assert config.load_config() == {}
    assert not path.exists()


def test_update_config_writes_node_and_keeps_other_placeholders(monkeypatch, tmp_path):
    path = _use_data_dir(monkeypatch, tmp_path)
    path.write_text(
        "models:\n  defaults:\n    - model_client_config:\n        api_key: ${DW_TEST_KEY}\n"
        "knowledge_extraction:\n  model_name: old\n",
        encoding="utf-8",
    )

    saved = config.update_config(lambda data: {**data, "knowledge_extraction": {"model_name": "new", "api_key": "k"}})

    assert saved["knowledge_extraction"] == {"model_name": "new", "api_key": "k"}
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert raw["models"]["defaults"][0]["model_client_config"]["api_key"] == "${DW_TEST_KEY}"
    assert raw["knowledge_extraction"] == {"model_name": "new", "api_key": "k"}


def test_update_config_can_delete_a_node_and_create_the_file(monkeypatch, tmp_path):
    _use_data_dir(monkeypatch, tmp_path)
    saved = config.update_config(lambda data: {"models": {"defaults": []}, "knowledge_extraction": {"model_name": "x"}})
    assert "knowledge_extraction" in saved
    saved = config.update_config(
        lambda data: {key: value for key, value in data.items() if key != "knowledge_extraction"}
    )
    assert "knowledge_extraction" not in saved
    assert "knowledge_extraction" not in config.load_config()


def test_update_config_leaves_file_untouched_when_mutator_returns_none(monkeypatch, tmp_path):
    path = _use_data_dir(monkeypatch, tmp_path)
    path.write_text("models:\n  defaults: []\n", encoding="utf-8")
    before = path.read_text(encoding="utf-8")
    result = config.update_config(lambda data: None)
    assert result == {"models": {"defaults": []}}
    assert path.read_text(encoding="utf-8") == before


def test_context_window_precedence(monkeypatch, tmp_path):
    _use_data_dir(monkeypatch, tmp_path)
    # 都没配置：交给核心库按模型名查内置表，查不到用 200000
    assert config.context_window_tokens("no-such-model", None) == 200000
    # 模型条目里写了 context_window
    assert config.context_window_tokens("no-such-model", "131072") == 131072
    # 引擎配置里直接写了长度，优先级最高
    config.update_config(lambda data: {**data, "context_window_tokens": 150000})
    assert config.context_window_tokens("no-such-model", "131072") == 150000


def test_endpoint_profile_override_follows_configured_hosts(monkeypatch, tmp_path):
    _use_data_dir(monkeypatch, tmp_path)
    assert config.endpoint_profile_override("http://gw.example/v1") is None
    config.update_config(lambda data: {**data, "endpoint_profile_overrides": {"gw.example": "dashscope"}})
    assert config.endpoint_profile_override("http://gw.example/v1") == "dashscope"
    assert config.endpoint_profile_override("http://other.example/v1") is None
    assert config.endpoint_profile_override("") is None


def test_startup_loads_engine_config_and_imports_model_settings_once(monkeypatch, tmp_path):
    """引擎启动时读取自己的配置：文件还不存在的话，在这一步从基座的配置文件导入。"""
    _use_data_dir(monkeypatch, tmp_path)
    (tmp_path / "config" / "config.yaml").write_text(BASE_CONFIG, encoding="utf-8")
    from dataswarm.knowledge.service import bootstrap

    bootstrap._load_engine_config()

    assert (tmp_path / "config" / "knowledge.yaml").is_file()


def test_startup_survives_a_config_file_that_cannot_be_written(monkeypatch, tmp_path, caplog):
    """配置文件写不进去时记下错误，启动流程继续。"""
    _use_data_dir(monkeypatch, tmp_path)
    (tmp_path / "config" / "config.yaml").write_text(BASE_CONFIG, encoding="utf-8")

    def _cannot_write(*_args):
        raise OSError("disk full")

    monkeypatch.setattr(config, "_write_config", _cannot_write)
    from dataswarm.knowledge.service import bootstrap

    with caplog.at_level("ERROR"):
        bootstrap._load_engine_config()

    assert "引擎的配置文件不可用" in caplog.text
    assert not (tmp_path / "config" / "knowledge.yaml").exists()
