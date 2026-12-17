# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""DataSwarm Gateway extension: WebChannel methods and the file-type filtered picker."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from jiuwenswarm.channels.file_dialog_filters import normalize_file_extensions
from jiuwenswarm.extensions.dataswarm_gateway.extension import DataSwarmGatewayExtension
from jiuwenswarm.gateway.channel_manager.web import dataswarm_methods


class FakeChannel:
    def __init__(self) -> None:
        self.methods: dict[str, Any] = {}
        self.responses: list[dict[str, Any]] = []

    def register_method(self, method: str, handler: Any, **_kwargs: Any) -> None:
        self.methods[method] = handler

    async def send_response(self, _ws: Any, req_id: str, **kwargs: Any) -> None:
        self.responses.append({"id": req_id, **kwargs})


def _bound_channel(monkeypatch: pytest.MonkeyPatch) -> FakeChannel:
    channel = FakeChannel()
    monkeypatch.setattr(
        "jiuwenswarm.extensions.dataswarm_gateway.extension.install_http_routes",
        lambda: None,
    )
    DataSwarmGatewayExtension().bind_web_channel(channel, services=None)
    return channel


def test_binding_registers_dataswarm_methods(monkeypatch):
    channel = _bound_channel(monkeypatch)
    assert "path.select_file" in channel.methods
    assert "config.validate_embedding" not in channel.methods


def test_extension_filter_is_normalised_and_deduplicated():
    assert normalize_file_extensions([".XLSX", ".xls", ".xlsx"]) == (".xlsx", ".xls")
    assert normalize_file_extensions(None) == ()


@pytest.mark.parametrize("extensions", [[], "xlsx", ["xlsx"], [".*"], [".xlsx;*.exe"], [None], [".a"] * 21])
def test_invalid_extension_filters_are_rejected(extensions):
    with pytest.raises(ValueError, match="extensions"):
        normalize_file_extensions(extensions)


def test_windows_dialog_lists_only_the_requested_suffixes(monkeypatch, tmp_path):
    captured: dict[str, Any] = {}
    selected = tmp_path / "sales.xlsx"

    class FakeRoot:
        def __getattr__(self, _name):
            return lambda *args, **kwargs: None

    def askopenfilename(**kwargs):
        captured.update(kwargs)
        return str(selected)

    monkeypatch.setitem(
        sys.modules,
        "tkinter",
        SimpleNamespace(Tk=FakeRoot, filedialog=SimpleNamespace(askopenfilename=askopenfilename)),
    )
    monkeypatch.setattr(dataswarm_methods.sys, "platform", "win32")

    result = dataswarm_methods.select_file(
        initial_dir=str(tmp_path),
        title=None,
        suffixes=(".xlsx", ".xlsm", ".xls"),
    )

    assert result == str(selected.resolve())
    assert captured["filetypes"] == [("Supported files", "*.xlsx *.xlsm *.xls")]
    assert captured["initialdir"] == str(tmp_path)


def test_unfiltered_or_non_windows_picks_use_the_gateway_picker(monkeypatch, tmp_path):
    calls: list[dict[str, Any]] = []

    def fake_native(**kwargs):
        calls.append(kwargs)
        return str(tmp_path / "a.csv")

    monkeypatch.setattr(
        "agent_gateway.channel_manager.web.directory_picker.select_file_native",
        fake_native,
    )
    monkeypatch.setattr(dataswarm_methods.sys, "platform", "linux")
    assert dataswarm_methods.select_file(initial_dir=None, title="Pick", suffixes=(".csv",)) == str(tmp_path / "a.csv")
    monkeypatch.setattr(dataswarm_methods.sys, "platform", "win32")
    dataswarm_methods.select_file(initial_dir=None, title=None, suffixes=())
    assert calls == [
        {"initial_dir": None, "title": "Pick"},
        {"initial_dir": None, "title": "Select File"},
    ]


def test_select_file_rejects_invalid_filter_before_opening_a_dialog(monkeypatch):
    channel = _bound_channel(monkeypatch)
    monkeypatch.setattr(
        dataswarm_methods,
        "select_file",
        lambda **_: pytest.fail("invalid filters must not open a dialog"),
    )
    asyncio.run(channel.methods["path.select_file"](object(), "r1", {"extensions": [".xlsx;*.exe"]}, "s"))
    assert channel.responses[-1]["ok"] is False
    assert channel.responses[-1]["code"] == "BAD_REQUEST"


@pytest.mark.parametrize("initial_is_dir", [True, False])
def test_select_file_opens_in_the_given_directory_or_the_files_directory(monkeypatch, tmp_path, initial_is_dir):
    channel = _bound_channel(monkeypatch)
    picked = tmp_path / "sales.xlsx"
    picked.write_text("x", encoding="utf-8")
    captured: dict[str, Any] = {}

    def fake_select(**kwargs):
        captured.update(kwargs)
        return str(picked)

    monkeypatch.setattr(dataswarm_methods, "select_file", fake_select)
    initial_path = tmp_path if initial_is_dir else picked
    asyncio.run(
        channel.methods["path.select_file"](
            object(),
            "r2",
            {"initial_path": str(initial_path), "extensions": [".xlsx", ".xls"]},
            "s",
        )
    )
    assert captured["initial_dir"] == str(tmp_path)
    assert captured["suffixes"] == (".xlsx", ".xls")
    assert channel.responses[-1] == {
        "id": "r2",
        "ok": True,
        "payload": {"path": str(picked), "cancelled": False},
    }


def test_select_file_reports_cancel_and_unavailable_picker(monkeypatch):
    channel = _bound_channel(monkeypatch)
    monkeypatch.setattr(dataswarm_methods, "select_file", lambda **_: None)
    asyncio.run(channel.methods["path.select_file"](object(), "r3", {}, "s"))
    assert channel.responses[-1]["payload"] == {"path": None, "cancelled": True}

    def unavailable(**_):
        raise RuntimeError("file picker unavailable: no display")

    monkeypatch.setattr(dataswarm_methods, "select_file", unavailable)
    asyncio.run(channel.methods["path.select_file"](object(), "r4", {}, "s"))
    assert channel.responses[-1]["ok"] is False
    assert channel.responses[-1]["code"] == "UNSUPPORTED"


def test_dialog_start_dir_falls_back_to_home(tmp_path):
    assert dataswarm_methods._dialog_start_dir(str(tmp_path / "missing")) == str(Path.home())
    assert dataswarm_methods._dialog_start_dir(str(tmp_path)) == str(tmp_path)
