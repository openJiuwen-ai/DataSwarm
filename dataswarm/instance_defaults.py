# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Seed DataSwarm defaults in the selected instance, leaving the base template untouched."""
from __future__ import annotations

from pathlib import Path


def prepare_instance_config(root: Path, *, initialized: bool = False) -> None:
    """Preserve explicit settings, including false switches, zero temperatures and custom model windows."""
    from jiuwenswarm.common.config import config_write_lock, dump_yaml_round_trip, load_yaml_round_trip
    from jiuwenswarm.common.paths import _find_config_template_path

    path = root / "config" / "config.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    with config_write_lock(config_path=path):
        fresh = not path.exists()
        config = load_yaml_round_trip(_find_config_template_path() if fresh else path)
        if not isinstance(config, dict):
            return
        changed = fresh
        models = config.setdefault("models", {})
        if not isinstance(models, dict):
            return
        if "enable_free_models" not in models:
            models["enable_free_models"] = True
            changed = True
        defaults = models.get("defaults") or []
        if not defaults and isinstance(models.get("default"), dict):
            defaults = [models["default"]]
        for entry in defaults if isinstance(defaults, list) else ():
            if not isinstance(entry, dict):
                continue
            options = entry.setdefault("model_config_obj", {})
            if not isinstance(options, dict):
                continue
            if "context_window" not in options:
                options["context_window"] = 1_000_000
                changed = True
            if (fresh or initialized) and "temperature" not in options:
                options["temperature"] = 0.95
                changed = True
        if fresh or initialized:
            for name in ("vision", "audio", "video", "image_gen"):
                model = models.get(name)
                if isinstance(model, dict):
                    options = model.setdefault("model_config_obj", {})
                    if isinstance(options, dict) and "temperature" not in options:
                        options["temperature"] = 0.95
                        changed = True
        react = config.get("react")
        context = react.get("context_engine_config") if isinstance(react, dict) else None
        offloader = context.get("message_summary_offloader_config") if isinstance(context, dict) else None
        names = offloader.get("protected_tool_names") if isinstance(offloader, dict) else None
        if isinstance(names, list) and "analysis_task:read-results" not in names:
            names.append("analysis_task:read-results")
            changed = True
        if changed:
            dump_yaml_round_trip(path, config)
