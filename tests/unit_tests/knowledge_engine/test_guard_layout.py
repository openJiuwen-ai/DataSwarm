# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""守护测试（第 2 步）：数据域的代码都在 dataswarm/knowledge 下，基座目录里不再有数据域的业务代码。

对应落地方案的守护测试 G1、G2、G3、G4、G6。全部是静态检查，不启动服务。
"""

from __future__ import annotations

import ast
import pathlib

import pytest

REPO = pathlib.Path(__file__).resolve().parents[3]
BASE = REPO / "jiuwenswarm"
ENGINE = "dataswarm.knowledge"

# 数据域代码原来的位置。搬迁之后，这些位置不能再有源码。
OLD_LOCATIONS = (
    "channels/web/dataagent",
    "channels/web/orchestration",
    "channels/web/schema",
    "channels/web/timeutil.py",
    "channels/web/inspection_service.py",
) + tuple(
    f"common/{name}.py"
    for name in (
        "db_connector",
        "dialect_registry",
        "ref_codec",
        "sql_dialect_ops",
        "sql_accounting",
        "connection_options",
        "sql_parameters",
        "dw_layer",
        "workspace_context",
        "workspace_store",
        "validation_feedback",
        "internal_auth",
        "digest",
        "finding_identity",
    )
)

# 基座里允许引用引擎代码的文件（相对 jiuwenswarm/）。新增条目要说明原因。
BASE_FILES_USING_ENGINE = {
    # 网关内部通知入口（分析有更新、工作空间变更）的公共校验，校验令牌时用引擎的函数
    "gateway/channel_manager/web/internal_http.py",
    "agents/harness/common/rails/runtime_prompt_rail.py",  # 会话流程读取工作空间上下文
    # 技能脚本解析 agent 交来的 JSON，走引擎的统一入口 validation_feedback（只依赖标准库）
}

# 基座和独立 CLI 不直接引用元库访问层。
BASE_FILES_USING_META_DB: set[str] = set()

# 元库访问层：打开工作空间元库的代码。引擎之外不得引用。
META_DB_MODULES = (
    f"{ENGINE}.engine.common.meta_db",
    f"{ENGINE}.engine.common.db",
    f"{ENGINE}.engine.common.schema",
    f"{ENGINE}.engine.common.workspace_store",
)


def _py_files(*roots: pathlib.Path):
    for root in roots:
        for path in root.rglob("*.py"):
            if "__pycache__" not in path.parts:
                yield path


def _base_py_files():
    return list(_py_files(BASE))


def _imported_names(tree: ast.AST):
    """列出一条 import 语句可能指向的模块名（模块本身，以及 from X import Y 里的 X.Y）。"""
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield alias.name
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            yield node.module
            for alias in node.names:
                yield f"{node.module}.{alias.name}"


def _parse(path: pathlib.Path) -> ast.AST | None:
    try:
        return ast.parse(path.read_text(encoding="utf-8-sig", errors="replace"))
    except SyntaxError:
        return None


# ---------------------------------------------------------------------------
# G3：数据域的代码都在新包里
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("rel", OLD_LOCATIONS)
def test_old_location_has_no_source(rel: str):
    path = BASE / rel
    if path.is_file():
        assert False, f"{rel} 应当已经搬到 {ENGINE} 下"
    if path.is_dir():
        left = sorted(
            str(p.relative_to(BASE)).replace("\\", "/") for p in path.rglob("*.py") if "__pycache__" not in p.parts
        )
        assert not left, f"{rel} 下还有源码：{left}"


def test_engine_package_exists():
    assert (REPO / "dataswarm" / "knowledge" / "engine" / "__init__.py").is_file()
    assert (REPO / "dataswarm" / "knowledge" / "service" / "__init__.py").is_file()


def test_base_code_references_engine_only_in_registered_files():
    offenders: list[str] = []
    for path in _base_py_files():
        tree = _parse(path)
        if tree is None:
            continue
        if any(name == ENGINE or name.startswith(ENGINE + ".") for name in _imported_names(tree)):
            rel = str(path.relative_to(BASE)).replace("\\", "/")
            if rel not in BASE_FILES_USING_ENGINE:
                offenders.append(rel)
    assert not offenders, f"基座里有未登记的文件引用了引擎代码：{offenders}"


def test_registered_files_still_exist():
    """名单里的文件都要真实存在，避免名单里留着已经删掉的条目。"""
    missing = sorted(rel for rel in BASE_FILES_USING_ENGINE if not (BASE / rel).is_file())
    assert not missing, f"名单里的文件已经不存在，请从名单里去掉：{missing}"


# ---------------------------------------------------------------------------
# G6：打开工作空间元库的代码只在引擎里
# ---------------------------------------------------------------------------


def test_meta_db_access_lives_only_in_engine():
    offenders: list[str] = []
    for path in _base_py_files():
        tree = _parse(path)
        if tree is None:
            continue
        hit = [
            name
            for name in _imported_names(tree)
            if any(name == m or name.startswith(m + ".") for m in META_DB_MODULES)
        ]
        rel = str(path.relative_to(BASE)).replace("\\", "/")
        if hit and rel not in BASE_FILES_USING_META_DB:
            offenders.append(rel)
    assert not offenders, f"引擎之外还有代码引用元库访问层：{offenders}"


# ---------------------------------------------------------------------------
# G4：引擎不引用基座的代码
# ---------------------------------------------------------------------------

# 引擎里允许引用基座代码的地方：(文件, 基座模块)。文件写 "*" 表示任意文件。
# 引擎不引用基座的任何代码，所以这份名单是空的。确实需要新增例外时，在这里登记并写明原因。
ENGINE_EXCEPTIONS: dict[tuple[str, str], str] = {}


def test_engine_does_not_import_base_code():
    offenders: list[str] = []
    for path in _py_files(REPO / "dataswarm" / "knowledge" / "engine", REPO / "dataswarm" / "knowledge" / "service"):
        tree = _parse(path)
        if tree is None:
            continue
        rel = str(path.relative_to(REPO / "dataswarm")).replace("\\", "/")
        package = ".".join(path.relative_to(REPO).parent.parts)
        for name in _absolute_imports(tree, package):
            if name != "jiuwenswarm" and not name.startswith("jiuwenswarm."):
                continue
            module = name
            allowed = any(
                (r == "*" or rel == r) and (module == m or module.startswith(m + ".")) for (r, m) in ENGINE_EXCEPTIONS
            )
            if not allowed:
                offenders.append(f"{rel}: {module}")
    assert not offenders, "引擎里还有对基座代码的引用：\n" + "\n".join(sorted(set(offenders)))


def test_analysis_execution_does_not_use_the_knowledge_extraction_model():
    """The knowledge pipeline retains its provider, but analysis may not borrow it for agent turns."""
    forbidden = (f"{ENGINE}.engine.knowledge.extraction_llm", f"{ENGINE}.engine.metrics.llm",
                 "openjiuwen.core.foundation.llm", "openai", "anthropic")
    paths = [*_py_files(REPO / "dataswarm/knowledge/engine/analysis"),
             REPO / "dataswarm/knowledge/service/analysis_session.py"]
    for path in paths:
        tree = _parse(path)
        assert tree is not None
        package = ".".join(path.relative_to(REPO).parent.parts)
        for name in _absolute_imports(tree, package):
            assert not any(name == p or name.startswith(p + ".") for p in forbidden), (path, name)


def test_chat_adapter_cannot_execute_or_mutate_analysis_locally():
    """SDK adapters may share pure schemas, but execution must cross HTTP."""
    forbidden = (f"{ENGINE}.engine.analysis.task_store", f"{ENGINE}.engine.analysis.budget_service",
                 f"{ENGINE}.engine.analysis.session_runtime", f"{ENGINE}.engine.analysis.runtime_api",
                 f"{ENGINE}.engine.analysis.worker", f"{ENGINE}.service.analysis_session")
    offenders = []
    for path in _py_files(REPO / "dataswarm" / "knowledge" / "client"):
        tree = _parse(path)
        assert tree is not None
        package = ".".join(path.relative_to(REPO).parent.parts)
        for name in _absolute_imports(tree, package):
            if any(name == prefix or name.startswith(prefix + ".") for prefix in forbidden):
                offenders.append(f"{path.name}: {name}")
        for node in ast.walk(tree):
            if isinstance(node, ast.Name) and node.id in {"WorkerBatch", "ThreadPoolExecutor"}:
                offenders.append(f"{path.name}: {node.id}")
    assert not offenders, offenders


def test_engine_exception_list_has_no_stale_entries():
    """例外名单里的每一条都要仍然成立，做完一项就从名单里去掉。"""
    stale = []
    for rel, module in ENGINE_EXCEPTIONS:
        trees = []
        if rel == "*":
            trees = [(path, _parse(path)) for path in _py_files(REPO / "dataswarm")]
            trees = [(path, tree) for path, tree in trees if tree is not None]
        else:
            path = REPO / "dataswarm" / rel
            tree = _parse(path) if path.is_file() else None
            trees = [(path, tree)] if tree is not None else []
        if not any(n == module or n.startswith(module + ".") for _, tree in trees for n in _imported_names(tree)):
            stale.append((rel, module))
    assert not stale, f"这些例外已经不成立，请从名单里去掉：{stale}"


# ---------------------------------------------------------------------------
# 基座的配置文件：引擎只在第一次启动时导入一次
# ---------------------------------------------------------------------------

# 引擎读写的是自己的配置文件 knowledge.yaml（common/config.py）。基座的 config.yaml
# 只允许在 common/config.py 里出现：引擎的配置文件不存在时，从它复制一次模型配置。
BASE_CONFIG_NAME = "config.yaml"
ENGINE_CONFIG_MODULE = "engine/common/config.py"


def test_base_config_file_is_touched_only_by_the_config_module():
    offenders: list[str] = []
    for rel, text in _engine_sources():
        if rel == ENGINE_CONFIG_MODULE or rel.startswith("engine/access/"):
            continue
        if BASE_CONFIG_NAME in text:
            offenders.append(rel)
    assert not offenders, f"这些文件提到了基座的配置文件 {BASE_CONFIG_NAME}，引擎只读自己的配置文件：{offenders}"


# ---------------------------------------------------------------------------
# G1：打开业务库连接的代码只在接入模块里
# ---------------------------------------------------------------------------

ENGINE_DIR = REPO / "dataswarm" / "knowledge" / "engine"

# 数据库驱动和连接池：调用它们就是打开了数据库连接
DRIVER_MODULES = frozenset({"sqlite3", "pymysql", "psycopg", "psycopg2", "pyodbc", "duckdb", "sqlalchemy"})

# 引擎自己的登记库（工作空间列表）不是业务库，由这个模块直接打开
ENGINE_OWN_DATABASE_FILES = frozenset({"engine/common/workspace_store.py"})


def _engine_sources() -> list[tuple[str, str]]:
    """引擎里全部的 Python 源码：(相对 dataswarm/knowledge 的路径, 源码)。"""
    sources = []
    for path in _py_files(ENGINE_DIR):
        rel = str(path.relative_to(REPO / "dataswarm" / "knowledge")).replace("\\", "/")
        sources.append((rel, path.read_text(encoding="utf-8-sig", errors="replace")))
    return sources


def _opens_database_connection(tree: ast.AST) -> list[int]:
    """找出打开数据库连接的调用和引入数据库驱动的 import，返回行号。"""
    lines: list[int] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            if any(alias.name.split(".")[0] in DRIVER_MODULES for alias in node.names):
                lines.append(node.lineno)
        elif isinstance(node, ast.ImportFrom) and node.module and node.module.split(".")[0] in DRIVER_MODULES:
            lines.append(node.lineno)
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "connect":
            if isinstance(node.func.value, ast.Name) and node.func.value.id in DRIVER_MODULES:
                lines.append(node.lineno)
    return sorted(lines)


def test_business_db_connections_open_only_in_access():
    offenders: list[str] = []
    for rel, text in _engine_sources():
        if rel.startswith("engine/access/") or rel in ENGINE_OWN_DATABASE_FILES:
            continue
        tree = _parse(ENGINE_DIR.parent / rel)
        assert tree is not None, f"{rel} 无法解析"
        for lineno in _opens_database_connection(tree):
            offenders.append(f"{rel}:{lineno}")
    assert not offenders, (
        "接入模块 engine/access/ 之外有代码打开数据库连接或引用数据库驱动，"
        "请改调接入模块的函数（例外登记在 ENGINE_OWN_DATABASE_FILES）：\n" + "\n".join(offenders)
    )


# ---------------------------------------------------------------------------
# G2：接入层以外的代码只调用接入接口，不直接引用连接器实现
# ---------------------------------------------------------------------------

# 接入层由两部分组成：连接器（access/）和数据源登记（datasource/）。
# 数据源登记按数据源类型创建连接器，所以它和 access/ 一样属于接入层。
ACCESS_LAYER = ("engine/access/", "engine/datasource/")
ACCESS_PREFIX = f"{ENGINE}.engine.access."

# 接入层对外的契约和入口。接入层以外的代码只能引用这些，新增条目要说明原因。
ACCESS_CONTRACTS = frozenset(
    {
        "db_connector",  # 连接串解析、查询、表结构等取数入口
        "dialect_registry",
        "ref_codec",
        "sql_dialect_ops",
        "sql_accounting",
        "connection_options",
        "sql_parameters",
        "connectors.base",  # 连接器的基类和数据结构
        "connectors.errors",
        "connectors.manager",  # 按数据源取到连接器
        "connectors.database_scope",
        "connectors.paths",  # 本地文件路径的解析规则
        "connectors.sql_guard",  # 只读 SQL 的校验
        "business_data",  # 包的出口只有 get_dao
        "business_data.base",
    }
)


def _absolute_imports(tree: ast.AST, file_package: str) -> list[str]:
    """一条 import 语句解析之后指向的全部绝对模块名，相对引用按文件所在的包换算。"""
    names: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0:
                base = node.module or ""
            else:
                parts = file_package.split(".")
                anchor = ".".join(parts[: len(parts) - (node.level - 1)])
                base = f"{anchor}.{node.module}" if node.module else anchor
            if base:
                names.append(base)
                names.extend(f"{base}.{alias.name}" for alias in node.names)
    return names


def _is_access_contract(name: str) -> bool:
    return any(name == ACCESS_PREFIX + item or name.startswith(ACCESS_PREFIX + item + ".") for item in ACCESS_CONTRACTS)


def test_connector_implementations_referenced_only_in_access_layer():
    offenders: list[str] = []
    for rel, text in _engine_sources():
        if rel.startswith(ACCESS_LAYER):
            continue
        tree = _parse(ENGINE_DIR.parent / rel)
        assert tree is not None, f"{rel} 无法解析"
        file_package = ".".join([ENGINE, *pathlib.PurePosixPath(rel).parts[:-1]])
        for name in _absolute_imports(tree, file_package):
            if name.startswith(ACCESS_PREFIX) and not _is_access_contract(name):
                offenders.append(f"{rel}: {name[len(ACCESS_PREFIX) :]}")
    assert not offenders, (
        "接入层（engine/access/、engine/datasource/）以外的代码直接引用了连接器实现，"
        "请改调接入层的接口（见 ACCESS_CONTRACTS）：\n" + "\n".join(sorted(set(offenders)))
    )


# ---------------------------------------------------------------------------
# G7、G8：接口服务（web 进程）不处理数据域的请求；数据域的请求由页面直接发给引擎
# ---------------------------------------------------------------------------

WEB_PROCESS = BASE / "channels" / "web" / "app_web.py"
WEB_HANDLER = "_SpaStaticHandler"
# 数据域的地址前缀
DATA_DOMAIN_PREFIXES = ("/api/dataagent/", "/api/inspection")
# 接口服务里不允许出现的数据域处理方法（名字的前缀）
DATA_DOMAIN_HANDLERS = ("_handle_inspection", "_handle_fix", "_inspection_", "_resolve_inspection", "_finding_detail")


def _web_process():
    """接口服务的源码、语法树和按行拆分的源码。"""
    source = WEB_PROCESS.read_text(encoding="utf-8-sig")
    tree = _parse(WEB_PROCESS)
    assert tree is not None
    return source, tree, source.splitlines()


def _web_handler(tree: ast.AST) -> ast.ClassDef:
    return next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == WEB_HANDLER)


def test_web_process_does_not_import_the_engine():
    """G8：接口服务不引用引擎的任何代码。数据域的请求由页面直接发给引擎进程。"""
    _source, tree, _lines = _web_process()
    offenders = sorted(name for name in _imported_names(tree) if name == ENGINE or name.startswith(ENGINE + "."))
    assert not offenders, f"接口服务引用了引擎的代码：{offenders}"


def test_web_process_does_not_touch_data_requests():
    """G8：数据域的请求由页面直接发给引擎，接口服务里没有数据域的地址，也没有转发给引擎的代码。"""
    _source, _tree, lines = _web_process()
    unexpected = []
    for number, line in enumerate(lines, start=1):
        if line.lstrip().startswith("#"):
            continue
        if any(prefix in line for prefix in DATA_DOMAIN_PREFIXES) or "engine" in line.lower():
            unexpected.append(f"{number}: {line.strip()}")
    assert not unexpected, (
        "接口服务里不应该出现数据域的地址或转发给引擎的代码：" + "\n" + "\n".join(unexpected)
    )


def test_web_process_has_no_data_domain_handlers():
    """G7：接口服务里没有处理数据域请求的方法，也没有打开业务库连接的代码。"""
    _source, tree, lines = _web_process()
    handler = _web_handler(tree)
    names = [node.name for node in handler.body if isinstance(node, ast.FunctionDef)]
    offenders = [name for name in names if name.startswith(DATA_DOMAIN_HANDLERS)]
    assert not offenders, f"接口服务里还有数据域的处理方法：{offenders}"
    # 接口服务不经过引擎，也就不会打开业务库连接：源码里不再出现数据库驱动和连接池
    for path in (BASE / "channels" / "web").glob("*.py"):
        text = path.read_text(encoding="utf-8-sig")
        assert "create_engine(" not in text, f"{path.name} 里出现了创建数据库连接池的代码"
        assert "pymysql.connect(" not in text, f"{path.name} 里出现了直接连接 MySQL 的代码"
        assert "psycopg.connect(" not in text, f"{path.name} 里出现了直接连接 PostgreSQL 的代码"


def test_web_process_starts_no_engine_code():
    """接口服务启动时不执行引擎的启动流程（建表、后台定时循环），这些由引擎进程自己做。"""
    _source, tree, _lines = _web_process()
    main = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "main")
    called = {
        ast.unparse(node.func)
        for node in ast.walk(main)
        if isinstance(node, ast.Call) and isinstance(node.func, (ast.Attribute, ast.Name))
    }
    offenders = sorted(name for name in called if "bootstrap" in name or "migrate_file_source_refs" in name)
    assert not offenders, f"接口服务启动时还在调用引擎的启动代码：{offenders}"
