# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""DataSwarm regressions extracted from base tests; unchanged base cases are excluded."""

from pathlib import Path
import pytest

webview = pytest.importorskip("webview")
if not hasattr(webview, "FileDialog"):
    pytest.skip("pywebview not installed (stub module only)", allow_module_level=True)
from jiuwenswarm.channels.desktop import desktop_app  # noqa: E402


def _runtime() -> desktop_app.DesktopRuntime:
    return desktop_app.DesktopRuntime(
        frontend_host="127.0.0.1",
        ports={"app": 19001, "web": 19000, "frontend": 5173, "tui": 19002, "third_party": 19003},
    )


def test_datasource_file_picker_passes_extensions_and_current_directory(tmp_path):
    runtime = _runtime()
    captured = {}

    class FakeWindow:
        def create_file_dialog(self, *args, **kwargs):
            captured.update(kwargs)
            return [str(tmp_path / "sales.xlsx")]

    runtime.window = FakeWindow()
    result = runtime.select_local_file_path(initial_path=str(tmp_path), extensions=[".xlsx", ".xlsm", ".xls"])
    assert result == str(tmp_path / "sales.xlsx")
    assert captured["directory"] == str(tmp_path)
    assert captured["file_types"] == ("Supported files (*.xlsx;*.xlsm;*.xls)",)


def test_desktop_drop_dispatches_directory_path(monkeypatch, tmp_path: Path):
    runtime = _runtime()
    directory = tmp_path / "incoming"
    directory.mkdir()
    dispatched: dict[str, object] = {}
    monkeypatch.setattr(runtime, "describe_local_files", lambda paths: [])

    def capture(source, files, **kwargs):
        dispatched.update(source=source, files=files, **kwargs)

    monkeypatch.setattr(runtime, "_dispatch_local_files_event", capture)
    runtime._on_desktop_drop(
        {"clientX": 12, "clientY": 34, "dataTransfer": {"files": [{"pywebviewFullPath": str(directory)}]}}
    )
    assert dispatched == {
        "source": "drop",
        "files": [],
        "directories": [str(directory.resolve())],
        "client_x": 12,
        "client_y": 34,
    }
