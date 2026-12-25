"""Install the independent wheel and exercise its real HTTP contract."""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import threading
import venv
import zipfile
from pathlib import Path

import pytest

from dataswarm.knowledge.engine.access.connectors import sqlalchemy_connector
from dataswarm.knowledge.engine.common import workspace_context as wc
from dataswarm.knowledge.engine.datasource import store
from dataswarm.knowledge.service import __main__ as engine

REPO = Path(__file__).resolve().parents[3]
SKILLS = REPO / "dataswarm/skills"


@pytest.fixture(scope="module")
def standalone_install(tmp_path_factory):
    """Build and install only the CLI, outside the checkout and product environment."""
    pytest.importorskip("build", reason="independent wheel verification requires the build package")
    directory = tmp_path_factory.mktemp("standalone-cli")
    wheels = directory / "wheels"
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "build",
            "--wheel",
            "--no-isolation",
            "--outdir",
            str(wheels),
            str(REPO / "packages/dwcli"),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    wheel = next(wheels.glob("*.whl"))
    with zipfile.ZipFile(wheel) as archive:
        names = archive.namelist()
        assert all(name.startswith(("dwcli/", "dataswarm_cli-")) for name in names)
        metadata = archive.read(next(name for name in names if name.endswith("/METADATA"))).decode()
        assert "Requires-Dist:" not in metadata
    env_dir = directory / "environment"
    venv.EnvBuilder(with_pip=True).create(env_dir)
    scripts = env_dir / ("Scripts" if os.name == "nt" else "bin")
    python = scripts / ("python.exe" if os.name == "nt" else "python")
    executable = scripts / ("dwcli.exe" if os.name == "nt" else "dwcli")
    subprocess.run(
        [str(python), "-I", "-m", "pip", "install", "--no-deps", "--no-index", str(wheel)],
        cwd=directory,
        capture_output=True,
        check=True,
        timeout=60,
    )
    check = subprocess.run(
        [
            str(python),
            "-I",
            "-c",
            "import importlib.util as u; "
            "assert u.find_spec('jiuwenswarm') is None; assert u.find_spec('dataswarm') is None",
        ],
        cwd=directory,
        capture_output=True,
        timeout=15,
    )
    assert check.returncode == 0, check.stderr
    return directory, python, executable


@pytest.fixture
def api(tmp_path, monkeypatch):
    """Real HTTP server, source registry and read-only SQLite business connector."""
    monkeypatch.setenv("JIUWENSWARM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("JIUWENSWARM_DATA_ROOTS", str(tmp_path))
    monkeypatch.delenv("JIUWENSWARM_DATASOURCE_DB", raising=False)
    monkeypatch.delenv("JIUWENSWARM_ORCH_DB", raising=False)
    records = [
        wc.WorkspaceContext(name, name, "", f"sqlite://{tmp_path / (name + '-meta.db')}") for name in ("sales", "other")
    ]
    monkeypatch.setattr(wc, "_workspace_records", lambda: records)
    for index, context in enumerate(records):
        path = tmp_path / f"{context.workspace_id}-orders.db"
        with sqlite3.connect(path) as connection:
            connection.execute("CREATE TABLE orders (amount INTEGER, label TEXT)")
            connection.execute("INSERT INTO orders VALUES (?, ?)", (10 + index, "销售✓"))
        store.insert_source(
            "orders", "sqlite", "Orders", {"path": str(path)}, f"sqlite://{path}", workspace_id=context.workspace_id
        )
    server = engine.create_server("127.0.0.1", 0)
    engine.install_handler(server)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}", tmp_path
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        sqlalchemy_connector.clear_engine_cache("orders")


def _run(installation, *arguments, body=None, env=None, executable=None, text=None):
    """Run the installed CLI. ``body`` is JSON written to stdin; ``text`` is raw stdin."""
    directory, python, _ = installation
    environment = {
        key: value for key, value in os.environ.items() if not key.startswith(("JIUWENSWARM_", "DWAGENT_", "PYTHON"))
    }
    environment["DWAGENT_BASE"] = "http://127.0.0.1:1"
    environment.update(env or {})
    command = executable or [str(python), "-I", "-m", "dwcli"]
    stdin = text.encode("utf-8") if text is not None else json.dumps(body, ensure_ascii=False).encode() if body else None
    result = subprocess.run(
        [*command, *arguments],
        input=stdin,
        cwd=directory,
        env=environment,
        capture_output=True,
        timeout=20,
    )
    return result, json.loads(result.stdout) if result.stdout.startswith(b"{") else None


def test_independent_entrypoints_and_offline_help(standalone_install):
    _, _, executable = standalone_install
    for arguments in (("--help",), ("--version",)):
        for entry in (None, [str(executable)]):
            result, _ = _run(standalone_install, *arguments, executable=entry)
            assert result.returncode == 0, result.stderr
            assert result.stdout.decode("utf-8")


def test_context_comes_from_server_and_is_workspace_scoped(standalone_install, api):
    base, _ = api
    for workspace in ("sales", "other"):
        result, payload = _run(standalone_install, "--base", base, "datasource", "current", "--workspace-id", workspace)
        assert result.returncode == 0, payload
        assert payload["workspace_id"] == workspace
        assert payload["source_count"] == 1
        assert payload["sources"] == [
            {"source_id": "orders", "type": "sqlite", "dialect": "sqlite", "database": f"{workspace}-orders.db"}
        ]
        assert payload["metadata"] == {"type": "sqlite", "database": f"{workspace}-meta.db", "dialect": "sqlite"}
        assert not any(key.endswith("_ref") or key == "config_path" for key in payload)
    result, payload = _run(
        standalone_install, "datasource", "meta", env={"DWAGENT_BASE": base, "JIUWENSWARM_WORKSPACE_ID": "sales"}
    )
    assert result.returncode == 0 and payload["metadata"]["database"] == "sales-meta.db"
    assert "sources" not in payload


def test_stdin_query_utf8_and_readonly_failure(standalone_install, api):
    base, directory = api
    before = (directory / "sales-orders.db").read_bytes()
    command = ("--base", base, "sql", "run", "--workspace-id", "sales", "--source-id", "orders", "--sql-file", "-")
    result, payload = _run(standalone_install, *command, text="SELECT amount, label AS 中文 FROM orders")
    assert result.returncode == 0, payload
    assert payload["rows"] == [[10, "销售✓"]]
    assert payload["columns"] == ["amount", "中文"]
    assert not {"request_id", "trace_id", "data", "error"} & set(payload), "the answer is the data of the envelope"
    result, payload = _run(standalone_install, *command, text="DELETE FROM orders")
    assert result.returncode == 1, payload
    assert payload["status"] == "error" and "rows" not in payload
    assert (directory / "sales-orders.db").read_bytes() == before


def test_workspace_errors_and_connection_exit_codes(standalone_install, api):
    base, _ = api
    result, payload = _run(standalone_install, "--base", base, "datasource", "current")
    assert result.returncode == 2 and payload["error"] == "WORKSPACE_CONTEXT_REQUIRED"
    assert payload["details"] == {"workspaces": ["sales", "other"]}
    result, payload = _run(standalone_install, "--base", base, "datasource", "current", "--workspace-id", "missing")
    assert result.returncode == 1 and payload["error"] == "WORKSPACE_NOT_FOUND"
    assert payload["workspace_id"] == "missing" and payload["request_id"].startswith("req_")
    result, payload = _run(standalone_install, "datasource", "current")
    assert result.returncode == 2 and "connection failed" in payload["error"]


def test_lists_are_fetched_to_the_last_page(standalone_install, api):
    """列表接口是游标分页的：命令把后面的页取完再输出，调用方只读 items。"""
    base, directory = api
    for name in ("orders_bis", "orders_ter"):
        path = directory / f"{name}.db"
        shutil.copyfile(directory / "sales-orders.db", path)
        spec = {"source_id": name, "type": "sqlite", "path": str(path)}
        result, created = _run(standalone_install, "--base", base, "datasource", "create", "--workspace-id", "sales",
                               "--json-file", "-", body=spec)
        assert result.returncode == 0, created
    result, payload = _run(standalone_install, "--base", base, "datasource", "list", "--workspace-id", "sales",
                           "--page-size", "1")
    assert result.returncode == 0, payload
    assert sorted(item["source_id"] for item in payload["items"]) == ["orders", "orders_bis", "orders_ter"]
    assert payload["next_page_token"] == "" and "page_error" not in payload


def test_writes_are_idempotent_across_commands_with_the_same_key(standalone_install, api):
    """连接在写入后断开时调用方重试：带同一把幂等键，引擎重放第一次的结果，不再登记一次。"""
    base, directory = api
    command = ("--base", base, "datasource", "create", "--workspace-id", "sales", "--idempotency-key", "retry-me",
               "--json-file", "-")
    # 另一个库文件：同一个物理库不能登记两次（SOURCE_ALREADY_BOUND）
    path = directory / "sales-retry.db"
    shutil.copyfile(directory / "sales-orders.db", path)
    spec = {"source_id": "orders_retry", "type": "sqlite", "path": str(path)}
    first, first_payload = _run(standalone_install, *command, body=spec)
    again, again_payload = _run(standalone_install, *command, body=spec)
    assert first.returncode == again.returncode == 0, (first_payload, again_payload)
    assert again_payload == first_payload
    other, other_payload = _run(standalone_install, *command, body={**spec, "source_id": "orders_other"})
    assert other.returncode == 1 and other_payload["error"] == "IDEMPOTENCY_CONFLICT"
    _result, listed = _run(standalone_install, "--base", base, "datasource", "list", "--workspace-id", "sales")
    assert sorted(item["source_id"] for item in listed["items"]) == ["orders", "orders_retry"]


def test_rejected_write_names_the_field(standalone_install, api):
    base, directory = api
    spec = {"source_id": "orders_bad", "type": "sqlite", "path": str(directory / "sales-orders.db"), "colour": "red"}
    result, payload = _run(standalone_install, "--base", base, "datasource", "create", "--workspace-id", "sales",
                           "--json-file", "-", body=spec)
    assert result.returncode == 1, payload
    assert payload["http_code"] == 422 and payload["error"] == "VALIDATION_FAILED"
    [field] = payload["details"]["fields"]
    assert (field["name"], field["reason"]) == ("body.colour", "unknown_field")


def test_registry_failure_is_an_error_without_secret_detail(standalone_install, api, monkeypatch):
    base, _ = api

    def unavailable(workspace_id=None):
        raise ConnectionError("mysql://private-user:private-password@private-host/meta")

    monkeypatch.setattr(store, "list_sources_readonly", unavailable)
    result, payload = _run(standalone_install, "--base", base, "datasource", "current", "--workspace-id", "sales")
    assert result.returncode == 1 and payload["http_code"] == 500
    assert "sources" not in payload and "private-" not in result.stdout.decode()


def test_console_entrypoint_calls_same_http_client(standalone_install, api):
    base, _ = api
    result, payload = _run(
        standalone_install,
        "--base",
        base,
        "datasource",
        "current",
        "--workspace-id",
        "sales",
        executable=[str(standalone_install[2])],
    )
    assert result.returncode == 0 and payload["workspace_id"] == "sales", result.stderr


def test_skill_launcher_supports_standalone_executable(standalone_install, monkeypatch):
    _, _, executable = standalone_install
    spec = importlib.util.spec_from_file_location("standalone_launcher", SKILLS / "_dw_common/scripts/dw_cli.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setenv("DWCLI_BIN", str(executable))
    assert module.command("--version") == [str(executable), "--version"]
    monkeypatch.setenv("DWCLI_BIN", str(executable.parent / "missing.exe"))
    with pytest.raises(FileNotFoundError, match="install dataswarm-cli"):
        module.command("--version")


@pytest.mark.parametrize(
    "script",
    [
        "_dw_common/scripts/dw_client.py",
        "dw-analysis/scripts/flow/dwcli_client.py",
        "dw-metrics/scripts/metric_query.py",
        "dw-bi-dashboard/scripts/dashboard_tool.py",
    ],
)
def test_skill_consumers_call_independent_cli(standalone_install, api, monkeypatch, script):
    base, _ = api
    _, _, executable = standalone_install
    monkeypatch.setenv("DWCLI_BIN", str(executable))
    monkeypatch.setenv("DWAGENT_BASE", base)
    monkeypatch.setenv("JIUWENSWARM_WORKSPACE_ID", "sales")
    monkeypatch.syspath_prepend(str(SKILLS / "_dw_common/scripts"))
    spec = importlib.util.spec_from_file_location("standalone_consumer", SKILLS / script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    args = ["datasource", "current"]
    payload = module._dwcli(*args) if script.startswith(("_dw_common", "dw-bi-dashboard")) else module._dwcli(args)
    assert payload["workspace_id"] == "sales" and payload["source_count"] == 1
