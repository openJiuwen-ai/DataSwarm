"""Exercise actual upstream read/write/edit code against an isolated local filesystem."""

from __future__ import annotations

import ast
import inspect
import types

import pytest

from dataswarm.upstream_patches import openjiuwen as patches


@pytest.fixture
def file_tools(monkeypatch):
    from openjiuwen.harness.tools import filesystem as fs

    original_write, original_edit = (
        fs.WriteFileTool.invoke,
        fs.EditFileTool._invoke_unlocked,
    )
    original_flags = set(patches._patched)
    patches.patch_openjiuwen_file_coverage()
    assert "openjiuwen.file_coverage" in patches._patched

    registry = {}
    write_closure = dict(
        zip(fs.WriteFileTool.invoke.__code__.co_freevars, fs.WriteFileTool.invoke.__closure__ or ())
    )
    transformed_write = write_closure.get("transformed")
    edit_globals = fs.EditFileTool._invoke_unlocked.__globals__
    monkeypatch.setattr(fs, "_FILE_READ_REGISTRY", registry)
    if transformed_write is not None:
        monkeypatch.setitem(transformed_write.cell_contents.__globals__, "_FILE_READ_REGISTRY", registry)
    monkeypatch.setitem(edit_globals, "_FILE_READ_REGISTRY", registry)
    monkeypatch.setattr(fs, "get_current_session", lambda: None)

    class LocalFS:
        async def read_file(self, path, mode="bytes", **kwargs):
            from pathlib import Path

            content = Path(path).read_bytes()
            return types.SimpleNamespace(
                code=fs.StatusCode.SUCCESS.code,
                data=types.SimpleNamespace(content=content),
                message="",
            )

        async def write_file(self, path, content, **kwargs):
            from pathlib import Path

            Path(path).write_bytes(content.encode(kwargs.get("encoding", "utf-8")))
            return types.SimpleNamespace(code=fs.StatusCode.SUCCESS.code, message="")

    operation = types.SimpleNamespace(fs=lambda: LocalFS())
    yield fs, fs.WriteFileTool(operation), fs.EditFileTool(operation)
    fs.WriteFileTool.invoke, fs.EditFileTool._invoke_unlocked = (
        original_write,
        original_edit,
    )
    patches._patched.clear()
    patches._patched.update(original_flags)


def test_ast_fingerprint_ignores_python_version_type_params():
    tree = ast.parse("async def invoke(self):\n    return None\n")
    function = tree.body[0]
    without_type_params = patches._stable_ast_fingerprint(tree)
    function.type_params = [ast.Name(id="T", ctx=ast.Load())]
    assert patches._stable_ast_fingerprint(tree) == without_type_params


@pytest.mark.parametrize("content", ["", "first\nsecond\n", "first\r\nsecond", "first"])
@pytest.mark.asyncio
async def test_write_then_overwrite_and_stale(file_tools, tmp_path, content):
    fs, writer, _editor = file_tools
    path = str(tmp_path / "report.md")
    assert (await writer.invoke({"file_path": path, "content": content})).success
    state = fs._FILE_READ_REGISTRY[path]
    assert state.total_lines == len(content.splitlines())
    assert (await writer.invoke({"file_path": path, "content": "replacement"})).success
    (tmp_path / "report.md").write_text("external modification", encoding="utf-8")
    refused = await writer.invoke({"file_path": path, "content": "lost"})
    assert not refused.success
    assert "modified since read" in refused.error


@pytest.mark.parametrize("fully_read", [True, False])
@pytest.mark.asyncio
async def test_edit_preserves_only_real_full_coverage(file_tools, tmp_path, fully_read):
    fs, writer, editor = file_tools
    path = tmp_path / "report.md"
    content = "first\nsecond\nthird"
    path.write_text(content, encoding="utf-8")
    stat = path.stat()
    fs._FILE_READ_REGISTRY[str(path)] = fs._FileReadState(
        mtime_ns=stat.st_mtime_ns,
        size_bytes=stat.st_size,
        is_partial=not fully_read,
        content=content,
        total_lines=3,
        read_ranges=[(1, 3)] if fully_read else [(2, 2)],
    )
    edited = await editor.invoke({"file_path": str(path), "old_string": "second", "new_string": "SECOND"})
    assert edited.success, edited.error
    overwritten = await writer.invoke({"file_path": str(path), "content": "replacement"})
    assert overwritten.success == fully_read
    if not fully_read:
        assert "Unread lines (1-based): 1-3" in overwritten.error


@pytest.mark.parametrize(
    "ranges,expected,offset",
    [([(2, 3)], "1-1", 0), ([(1, 1), (3, 3)], "2-2", 1), ([(1, 2)], "3-3", 2)],
)
@pytest.mark.asyncio
async def test_partial_internal_cache_never_grants_coverage(file_tools, tmp_path, ranges, expected, offset):
    fs, writer, _editor = file_tools
    path = tmp_path / "report.md"
    content = "first\nsecond\nthird"
    path.write_text(content, encoding="utf-8")
    stat = path.stat()
    fs._FILE_READ_REGISTRY[str(path)] = fs._FileReadState(
        mtime_ns=stat.st_mtime_ns,
        size_bytes=stat.st_size,
        is_partial=True,
        content=content,
        total_lines=3,
        read_ranges=ranges,
    )
    result = await writer.invoke({"file_path": str(path), "content": "overwrite"})
    assert not result.success
    assert f"Unread lines (1-based): {expected}" in result.error
    assert f"offset={offset}, limit=1" in result.error
    assert path.read_text(encoding="utf-8") == content


def test_patch_idempotence_and_unknown_version(file_tools, monkeypatch):
    fs, _writer, _editor = file_tools
    before = fs.WriteFileTool.invoke
    patches.patch_openjiuwen_file_coverage()
    assert fs.WriteFileTool.invoke is before
    monkeypatch.setattr(
        patches.inspect,
        "getsource",
        lambda method: "async def unknown(self, inputs): pass",
    )
    assert not patches._file_coverage_patch(fs)
    assert fs.WriteFileTool.invoke is before


def test_upstream_complete_registration_is_not_replaced(monkeypatch):
    source = """async def invoke(self, inputs):
    return _FileReadState(content='', total_lines=0, read_ranges=[])
"""
    namespace = {}
    exec(compile(ast.parse(source), "upstream_fixed", "exec"), namespace)
    method = namespace["invoke"]
    module = types.SimpleNamespace(
        WriteFileTool=types.SimpleNamespace(invoke=method),
        EditFileTool=types.SimpleNamespace(_invoke_unlocked=method),
    )
    monkeypatch.setattr(inspect, "getsource", lambda fn: source)
    assert patches._file_coverage_patch(module)
    assert module.WriteFileTool.invoke is method


@pytest.mark.asyncio
async def test_edit_creation_and_large_file_diagnostic(file_tools, tmp_path):
    fs, writer, editor = file_tools
    path = str(tmp_path / "created.md")
    created = await editor.invoke({"file_path": path, "old_string": "", "new_string": "known\ncontent"})
    assert created.success
    assert (await writer.invoke({"file_path": path, "content": "new"})).success
    from pathlib import Path

    large = Path(path)
    content = "line\n" * 3000
    large.write_text(content, encoding="utf-8")
    stat = large.stat()
    fs._FILE_READ_REGISTRY[path] = fs._FileReadState(
        mtime_ns=stat.st_mtime_ns,
        size_bytes=stat.st_size,
        is_partial=True,
        content=content,
        total_lines=3000,
        read_ranges=[(1, 1)],
    )
    refused = await writer.invoke({"file_path": path, "content": "overwrite"})
    assert not refused.success
    assert "offset=1, limit=200" in refused.error
    assert "token limits" in refused.error


def test_agentserver_main_applies_coverage_patch():
    from pathlib import Path

    source = (Path(__file__).resolve().parents[3] / "jiuwenswarm/server/app_agentserver.py").read_text(encoding="utf-8")
    main = next(node for node in ast.parse(source).body if isinstance(node, ast.FunctionDef) and node.name == "main")
    assert any(
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "patch_openjiuwen_file_coverage"
        for node in ast.walk(main)
    )
