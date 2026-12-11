# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Run result calculations with a small process environment and I/O capability guard.

This guards normal Python I/O; it is not a kernel sandbox for hostile native code.
Algorithms and imports are not selected from a whitelist.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys


def run(folder: Path, code: str, inputs: dict, params: dict, timeout: float) -> None:
    """Archive and execute a calculation, exposing only its inputs and scratch folder."""
    folder = folder.resolve()
    payload = folder / "inputs.json"
    payload.write_text(json.dumps({"inputs": inputs, "params": params}, ensure_ascii=False), encoding="utf-8")
    (folder / "calculation.py").write_text(code, encoding="utf-8")
    bootstrap = folder / "compute.py"
    bootstrap.write_text(_BOOTSTRAP, encoding="utf-8")
    # Do not inherit model keys, workspace/config paths, proxy credentials or PYTHONPATH.
    env = {key: value for key, value in os.environ.items()
           if key.upper() in {"SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "LANG", "LC_ALL"}}
    env.update(PYTHONUTF8="1", PYTHONIOENCODING="utf-8:replace", PYTHONDONTWRITEBYTECODE="1",
               HOME=str(folder), USERPROFILE=str(folder), TMP=str(folder), TEMP=str(folder),
               OPENBLAS_NUM_THREADS="1", OMP_NUM_THREADS="1", MPLCONFIGDIR=str(folder / ".matplotlib"))
    with (folder / "stdout.log").open("w", encoding="utf-8") as stdout, (
            folder / "stderr.log").open("w", encoding="utf-8") as stderr:
        try:
            completed = subprocess.run([sys.executable, "-I", "-B", str(bootstrap)], cwd=folder,
                env=env, stdin=subprocess.DEVNULL, stdout=stdout, stderr=stderr, timeout=timeout,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except subprocess.TimeoutExpired as exc:
            raise ValueError("computation timed out; narrow the calculation or use existing results") from exc
    if completed.returncode:
        detail = (folder / "stderr.log").read_text(encoding="utf-8")[-3000:]
        raise ValueError("computation failed: " + detail)


_BOOTSTRAP = r'''
import json
import os
from pathlib import Path
import runpy
import sys
import sysconfig
import ctypes  # Runtime initialization must finish before native-call restrictions.
import importlib

# Initialize the installed analytical runtime before restricting its later I/O.
# This is warmup, not an import/method whitelist for the calculation.
for package in ("numpy", "pandas", "scipy.stats"):
    try:
        importlib.import_module(package)
    except ImportError:
        pass

root = Path(__file__).resolve().parent
protected = {root / name for name in ("inputs.json", "calculation.py", "compute.py", "helpers.py")}
data = json.loads((root / "inputs.json").read_text(encoding="utf-8"))
code = (root / "calculation.py").read_text(encoding="utf-8")
runtime = {Path(value).resolve() for key, value in sysconfig.get_paths().items()
           if key in {"stdlib", "platstdlib", "purelib", "platlib"}}
runtime.add(Path(sys.base_prefix).resolve() / "DLLs")

def audit(event, args):
    if event == "open":
        path, mode, flags = args
        if isinstance(path, int):
            return
        target = Path(os.fsdecode(path)).resolve()
        writing = bool(flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND))
        if target.is_relative_to(root):
            if writing and target in protected:
                raise PermissionError("calculation inputs and code are read-only")
            return
        # Library loading remains available. Arbitrary runtime data and config do not.
        if (not writing and target.suffix.lower() in {".py", ".pyc", ".pyd", ".so", ".dll", ".zip"}
                and any(target.is_relative_to(base) for base in runtime)):
            return
        raise PermissionError("calculation file access is limited to its scratch directory")
    if event.startswith(("socket.", "subprocess.", "ctypes.", "winreg.")) or event in {
            "os.system", "os.fork", "os.forkpty", "os.posix_spawn", "os.exec", "os.spawn", "os.startfile",
            "os.kill", "os.killpg", "os.link", "os.symlink", "os.chdir"}:
        raise PermissionError("network, process and external system access are unavailable in calculations")
    if event in {"os.listdir", "os.scandir"}:
        target = Path(os.fsdecode(args[0] or ".")).resolve()
        if not target.is_relative_to(root) and not any(target.is_relative_to(base) for base in runtime):
            raise PermissionError("calculation cannot inspect external directories")
    if event in {"os.remove", "os.rmdir", "os.mkdir", "os.chmod", "os.truncate"}:
        target = Path(os.fsdecode(args[0])).resolve()
        if not target.is_relative_to(root) or target in protected:
            raise PermissionError("calculation filesystem access is limited to its scratch directory")
    if event in {"os.rename", "os.replace"}:
        if any(not Path(os.fsdecode(p)).resolve().is_relative_to(root) or Path(os.fsdecode(p)).resolve() in protected
               for p in args[:2]):
            raise PermissionError("calculation cannot move files outside its scratch directory")

sys.addaudithook(audit)
helpers = runpy.run_path(str(root / "helpers.py"))
scope = {"inputs": data["inputs"], "params": data["params"], "helpers": helpers, "__name__": "__calculation__"}
exec(compile(code, str(root / "calculation.py"), "exec"), scope)
if "output" not in scope and callable(scope.get("run")):
    scope["output"] = scope["run"](scope["inputs"], scope["params"], scope["helpers"])
if "output" not in scope:
    raise ValueError("Set output={columns:[...], rows:[...]} or define run(inputs, params, helpers) returning it")
with (root / "output.json").open("w", encoding="utf-8") as stream:
    json.dump(scope["output"], stream, ensure_ascii=False, allow_nan=False)
'''
