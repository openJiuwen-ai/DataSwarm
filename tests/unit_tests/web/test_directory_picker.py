# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
from __future__ import annotations

import pytest
import sys
from types import SimpleNamespace

from jiuwenswarm.channels.web import directory_picker


def test_linux_directory_picker_fails_fast_without_graphical_display(monkeypatch):
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)

    with pytest.raises(RuntimeError, match="no graphical display"):
        directory_picker._select_directory_linux("/tmp")


def test_excel_picker_shows_workbooks_instead_of_executables(monkeypatch, tmp_path):
    captured = {}

    class FakeRoot:
        def __getattr__(self, name):
            return lambda *args, **kwargs: None

    selected = str(tmp_path / "sales.xlsx")

    def askopenfilename(**kwargs):
        captured.update(kwargs)
        return selected

    monkeypatch.setitem(
        sys.modules,
        "tkinter",
        SimpleNamespace(
            Tk=FakeRoot,
            filedialog=SimpleNamespace(askopenfilename=askopenfilename),
        ),
    )
    monkeypatch.setattr(directory_picker.sys, "platform", "win32")
    result = directory_picker.select_file_native(
        initial_dir=str(tmp_path),
        extensions=[".xlsx", ".xlsm", ".xls"],
    )
    assert result == selected
    assert captured["filetypes"] == [("Supported files", "*.xlsx *.xlsm *.xls")]


@pytest.mark.parametrize(
    "extensions", [[], "xlsx", ["xlsx"], [".*"], [".xlsx;*.exe"], [None]]
)
def test_file_picker_rejects_invalid_extension_filters(extensions):
    with pytest.raises(ValueError, match="extensions"):
        directory_picker.normalize_file_extensions(extensions)


@pytest.mark.parametrize(
    "backend",
    ["_try_zenity_file", "_try_yad_file", "_try_kdialog_file", "_select_file_macos"],
)
def test_native_file_backends_receive_format_filter(monkeypatch, backend, tmp_path):
    commands = []

    def capture(command):
        commands.append(command)
        return SimpleNamespace(
            returncode=0, stdout=str(tmp_path / "sales.xlsx"), stderr=""
        )

    monkeypatch.setattr(directory_picker, "_run_capture", capture)
    getattr(directory_picker, backend)(
        str(tmp_path), "Choose Excel file", (".xlsx", ".xls")
    )
    command = " ".join(commands[0])
    assert "xlsx" in command and "xls" in command
    assert "exe" not in command
