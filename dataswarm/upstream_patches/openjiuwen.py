# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""外部依赖的运行时 monkey patch（显式、幂等、git 追踪）。

定位：外部依赖（openjiuwen 等 pip 包）的问题不走「直改依赖文件」（不可追踪、
重装即丢、掩盖问题），两条正路：上游仓库修复（根治）或本模块的运行时补丁
（随本仓交付，上游修复落地后按补丁头的标记删除）。

纪律：每个补丁必须绑定一个实测失败（编号/现象）写进 docstring；函数幂等
（重复应用无副作用）；能检测上游已修时自动跳过（no-op），避免上游修复后
补丁与修复版冲突。
"""

from __future__ import annotations

import inspect
import logging
import ast
import copy
import functools
import hashlib
import textwrap

logger = logging.getLogger(__name__)

_patched: set[str] = set()


def _stable_ast_fingerprint(tree: ast.AST) -> str:
    """Hash AST semantics without interpreter-version-only fields."""
    def normalize(node):
        if isinstance(node, ast.AST):
            fields = (
                (field, normalize(getattr(node, field)))
                for field in node._fields
                if field != "type_params"
            )
            return node.__class__.__name__, tuple(fields)
        if isinstance(node, list):
            return tuple(normalize(item) for item in node)
        return node

    return hashlib.sha256(repr(normalize(tree)).encode()).hexdigest()


def _file_coverage_patch(mod) -> bool:
    """Patch only the two reviewed upstream methods, retaining their other checks."""
    # Reviewed shapes: openjiuwen 0.1.17 and 0.1.22, including the 0.1.22 builds whose registrations
    # keep no file content and whose edits send a content hash only to conditional-write backends.
    # All of them register writes/edits without read_ranges.
    supported = {
        "write": {
            "8ae688a586e2ddc866846657f8c81bd8252dd1429e2be2b5ebf2cc167a1b880e",
            "3d383086bdc569c2843d63b1a9ca596766387549d80788a09fb0e7065cdad0de",
            "fbb4393da360cd8e4099b1a63ec0f6a00d0f888c19a02b2a46104c83cab4f2af",
        },
        "edit": {
            "519e33a41bb0318615a357b2e6a214b32e2b0ce6d102f2f2518d9dd93e9bdc20",
            "d2fa52567c72976efe37ea94d5c75092a3dad2591c718eff85e743b4554e2ebe",
            "160daba39d663123fcb270c640c79b60370b123f258c1411b05686c0192a5c9b",
            "5a8b4e7eb1aacd04fec700a4e85cbe4317b356e725dbfcb9dd3985f8ce9fe7cf",
        },
    }
    targets = {
        "write": mod.WriteFileTool.invoke,
        "edit": mod.EditFileTool._invoke_unlocked,
    }
    trees = {}
    for kind, method in targets.items():
        tree = ast.parse(textwrap.dedent(inspect.getsource(method)))
        digest = _stable_ast_fingerprint(tree)
        if digest not in supported[kind]:
            # Upstream complete registrations and corrected diagnostics need no patch.
            registrations = [
                node
                for node in ast.walk(tree)
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "_FileReadState"
            ]
            if registrations and all(any(k.arg == "read_ranges" for k in node.keywords) for node in registrations):
                continue
            logger.warning(
                "[upstream-patches] file_coverage: unsupported %s implementation; unchanged",
                kind,
            )
            return False
        trees[kind] = tree
    if not trees:
        return True

    def complete(state):
        return bool(
            state is not None
            and state.read_ranges is not None
            and (
                state.total_lines > 0
                and mod._ranges_cover(state.read_ranges, 1, state.total_lines)
                or state.total_lines == 0
                and not state.content
                and state.size_bytes == 0
            )
        )

    def coverage(content, known):
        count = mod.ReadFileTool._raw_line_count(content)
        return {
            "total_lines": count,
            "read_ranges": [(1, count)] if known and count else [],
        }

    def unread_message(state):
        total = state.total_lines
        cursor, gaps = 1, []
        for start, end in sorted(state.read_ranges or []):
            if start > cursor:
                gaps.append((cursor, min(total, start - 1)))
            cursor = max(cursor, end + 1)
        if cursor <= total:
            gaps.append((cursor, total))
        gaps = [(start, end) for start, end in gaps if start <= end]
        if not gaps:
            return "Error: Read coverage is unavailable. Read the file from offset=0 before writing."
        start, end = gaps[0]
        intervals = ", ".join(f"{lo}-{hi}" for lo, hi in gaps[:8])
        if len(gaps) > 8:
            intervals += ", ..."
        limit = min(end - start + 1, mod.ReadFileTool.MAX_LINES_TO_READ, 200)
        return (
            f"Error: File has not been fully read yet. Unread lines (1-based): {intervals}. "
            f"Read with offset={start - 1}, limit={limit}. "
            "offset is the number of lines to skip (0-based). "
            "If token limits are reached, use smaller windows; use edit_file for partial changes."
        )

    class CoverageTransform(ast.NodeTransformer):
        def __init__(self, kind):
            self.kind = kind
            self.written = None

        def visit_Assign(self, node):
            node = self.generic_visit(node)
            if self.kind == "write" and any(
                isinstance(t, ast.Name) and t.id == "is_logically_complete" for t in node.targets
            ):
                node.value = ast.parse("_dataswarm_complete(read_state)", mode="eval").body
            if self.kind == "write" and any(isinstance(t, ast.Name) and t.id == "msg" for t in node.targets):
                if isinstance(node.value, ast.JoinedStr) and "fully read" in ast.unparse(node.value):
                    node.value = ast.parse("_dataswarm_unread(read_state)", mode="eval").body
            return node

        def visit_Call(self, node):
            node = self.generic_visit(node)
            func = node.func
            if isinstance(func, ast.Attribute) and func.attr == "write_file" and len(node.args) >= 2:
                self.written = node.args[1]
            if isinstance(func, ast.Name) and func.id == "_FileReadState":
                content = next((k.value for k in node.keywords if k.arg == "content"), None)
                if content is None:
                    # A registration without content describes the text the method has just written.
                    if self.written is None:
                        raise ValueError("file_coverage: registration without a preceding write")
                    content = copy.deepcopy(self.written)
                known = "True" if self.kind == "write" else "old_str == '' or _dataswarm_complete(read_state)"
                extra = ast.Call(
                    func=ast.Name(id="_dataswarm_coverage", ctx=ast.Load()),
                    args=[content, ast.parse(known, mode="eval").body],
                    keywords=[],
                )
                node.keywords.append(ast.keyword(arg=None, value=extra))
            return node

    replacements = {}
    for kind, tree in trees.items():
        tree = ast.fix_missing_locations(CoverageTransform(kind).visit(tree))
        scope = {
            **targets[kind].__globals__,
            "_dataswarm_complete": complete,
            "_dataswarm_coverage": coverage,
            "_dataswarm_unread": unread_message,
        }
        exec(compile(tree, inspect.getfile(targets[kind]), "exec"), scope)  # noqa: S102
        replacements[kind] = scope[targets[kind].__name__]
    if "write" in replacements:
        transformed = replacements["write"]

        @functools.wraps(targets["write"])
        async def write(self, inputs, **kwargs):
            raw = inputs.get("file_path")
            if not raw:
                return await transformed(self, inputs, **kwargs)
            try:
                path = mod._resolve_tool_file_path(self.operation, raw)
            except ValueError:
                return await transformed(self, inputs, **kwargs)
            if mod._is_unc_path(path):
                return await transformed(self, inputs, **kwargs)
            # EditFileTool already holds this same per-path lock around _invoke_unlocked.
            async with mod._get_file_edit_lock(path):
                return await transformed(self, inputs, **kwargs)

        mod.WriteFileTool.invoke = write
    if "edit" in replacements:
        mod.EditFileTool._invoke_unlocked = replacements["edit"]
    return True


def patch_openjiuwen_file_coverage() -> None:
    """full-1109 exnw-14/ck-27: self-written spec rejected with '0 of 0'.

    exol-01: five partial-read refusals lacked explicit unread intervals. Never
    infer visible coverage from the internal full-content cache. Reviewed method
    AST fingerprints gate the patch; upstream complete registrations are skipped.
    """
    key = "openjiuwen.file_coverage"
    if key in _patched:
        return
    try:
        from openjiuwen.harness.tools import filesystem

        if _file_coverage_patch(filesystem):
            _patched.add(key)
            logger.info("[upstream-patches] file_coverage: applied or upstream already fixed")
    except Exception:
        logger.warning(
            "[upstream-patches] file_coverage failed; original guard retained",
            exc_info=True,
        )
