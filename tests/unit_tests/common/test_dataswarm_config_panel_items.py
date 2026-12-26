# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""DataSwarm settings in the config panel: graph credentials are not managed by base config."""

from jiuwenswarm.common.config_panel import config_set_handlers as handlers
from jiuwenswarm.server.control import config_service


def test_graph_credentials_are_not_managed_by_base_config():
    graph_keys = {"semantic_uri", "semantic_username", "semantic_password", "semantic_database",
                  "semantic_graph_enabled"}
    assert graph_keys.isdisjoint(handlers.CONFIG_SET_ENV_MAP)
    assert graph_keys.isdisjoint(config_service._CONFIG_SET_ENV_MAP)
