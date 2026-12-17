# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""DataSwarm settings in the config panel: the writer and the reader use the same keys."""

from jiuwenswarm.common.config_panel import config_set_handlers as handlers
from jiuwenswarm.server.control import config_service

_DATASWARM_ENV_KEYS = {
    "dw_onboarding_done": "DW_ONBOARDING_DONE",
}


def test_dataswarm_env_keys_are_shared_by_writer_and_reader():
    for param_key, env_key in _DATASWARM_ENV_KEYS.items():
        assert handlers.CONFIG_SET_ENV_MAP[param_key] == env_key
        assert config_service._CONFIG_SET_ENV_MAP[param_key] == env_key


def test_graph_credentials_are_not_managed_by_base_config():
    graph_keys = {"semantic_uri", "semantic_username", "semantic_password", "semantic_database",
                  "semantic_graph_enabled"}
    assert graph_keys.isdisjoint(handlers.CONFIG_SET_ENV_MAP)
    assert graph_keys.isdisjoint(config_service._CONFIG_SET_ENV_MAP)
