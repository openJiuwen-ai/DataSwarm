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


def patch_openjiuwen_rwlock_release() -> None:
    """openjiuwen fs 读写锁跨 task 释放修复。

    实测失败（2026-11-02 dev42 whl 评测，smoke-whl 与 ck-27/ck-20）：agent 的
    read_file / write_file / skill_tool 报
    ``Cannot release a lock ... that is not held by this task through this
    wrapper``，单例 4/56 次工具调用失败、agent 降级 bash 绕过白烧 3-6 轮对话。

    根因：``HybridAsyncReadWriteLock._release_file`` 用 ``asyncio.create_task``
    把 ``release`` 转发到新 task，而 filelock 的 ``AsyncFileLock`` 按「当前
    asyncio task」校验持锁——正常路径必报错。
    上游修复标记：openJiuwen/agent-core 的
    ``core/sys_operation/local/_async_read_write_lock.py`` 的
    ``_release_file`` 改为直接 ``await self._file.release()`` 后，本补丁
    自动跳过（检测实现特征），随后应删除本补丁与调用点。
    """
    key = "openjiuwen.rwlock_release"
    if key in _patched:
        return
    try:
        from openjiuwen.core.sys_operation.local import _async_read_write_lock as mod

        cls = mod.HybridAsyncReadWriteLock
        source = inspect.getsource(cls._release_file)
        if "create_task" not in source:
            _patched.add(key)  # 上游已修，本补丁 no-op
            logger.info("[upstream-patches] rwlock_release: 上游已修复，跳过")
            return

        async def _release_file(self: object) -> None:
            # 在当前 task 释放：持锁与释放同 task 才能过 filelock 的校验。
            # 原实现的 shield 取消保护随之去除（原实现正常路径即报错，
            # 不存在行为回退；取消场景的释放语义上游修复时统一处理）。
            await self._file.release()  # type: ignore[attr-defined]

        cls._release_file = _release_file  # type: ignore[method-assign]
        _patched.add(key)
        logger.info("[upstream-patches] rwlock_release: 已应用（_release_file 当前 task 释放）")
    except Exception:  # noqa: BLE001 —— 补丁失败不阻断主路，问题照常暴露
        logger.warning("[upstream-patches] rwlock_release 应用失败（保持原实现，问题如实暴露）", exc_info=True)


def _file_coverage_patch(mod) -> bool:
    """Patch only the two reviewed upstream methods, retaining their other checks."""
    supported = {
        "write": "8ae688a586e2ddc866846657f8c81bd8252dd1429e2be2b5ebf2cc167a1b880e",
        "edit": "519e33a41bb0318615a357b2e6a214b32e2b0ce6d102f2f2518d9dd93e9bdc20",
    }
    targets = {
        "write": mod.WriteFileTool.invoke,
        "edit": mod.EditFileTool._invoke_unlocked,
    }
    trees = {}
    for kind, method in targets.items():
        tree = ast.parse(textwrap.dedent(inspect.getsource(method)))
        digest = _stable_ast_fingerprint(tree)
        if digest != supported[kind]:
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
                and state.content == ""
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
            if isinstance(node.func, ast.Name) and node.func.id == "_FileReadState":
                content = next(k.value for k in node.keywords if k.arg == "content")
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
