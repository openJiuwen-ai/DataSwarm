"""守护测试：产品不提供数据开发能力，对用户的数据库只读，不发送结构变更通知。

全部是静态检查，不启动服务；运行服务层面的检查由 ST 用例 st-data-dev-removed 负责。
"""

from __future__ import annotations

import ast
import pathlib
import re

import pytest

REPO = pathlib.Path(__file__).resolve().parents[3]
J = REPO / "jiuwenswarm"
WEB = J / "channels" / "web"
ENGINE = REPO / "dataswarm" / "knowledge" / "engine"
FRONTEND_SRC = WEB / "frontend" / "src"
SKILLS = REPO / "dataswarm" / "skills"
DDL = REPO / "deploy" / "schema" / "ddl"

# ---------------------------------------------------------------------------
# 被删除的东西
# ---------------------------------------------------------------------------

REMOVED_FILES = (
    "channels/web/orchestration/api.py",
    "channels/web/orchestration/artifact.py",
    "channels/web/orchestration/node_graph.py",
    "channels/web/orchestration/scheduler.py",
    "channels/web/orchestration/workflow_engine.py",
    "channels/web/orchestration/seed_etl_tasks.py",
    "channels/web/orchestration/seed_orchestration_demo.py",
    "channels/web/dataagent/struct_notify.py",
    "gateway/channel_manager/web/struct_change_http.py",
)
REMOVED_DIRS = (
    "channels/web/orchestration/executors",
    "channels/web/orchestration/lineage",
    "channels/web/dataagent/plan",
    "channels/web/dataagent/builder",
    "channels/web/dataagent/lineage",
    "channels/web/dataagent/orchestration",
)
REMOVED_CLI_GROUPS = ("plan", "task", "workflow", "instance", "lineage", "builder")
REMOVED_SKILLS = (
    "dw-task-define",
    "dw-task-execute",
    "dw-task-orchestration",
    "dw-task-schedule",
    "dw-workflow-define",
    "dw-warehouse-build",
    "dw-warehouse-design",
)
REMOVED_TABLES = (
    "dw_tasks",
    "dw_task_runs",
    "dw_task_instances",
    "dw_workflows",
    "dw_workflow_nodes",
    "dw_layer_registry",
    "table_lineage",
    "column_lineage",
    "plan",
    "plan_table",
)
REMOVED_FRONTEND = (
    "features/dataAsset",
    "components/StructChangePanel",
    "stores/structChangeStore.ts",
)

# 源码里不得再出现的引用：模块路径、接口路径、函数名
REMOVED_REFERENCES = (
    re.compile(
        r"channels\.web\.orchestration\.(api|scheduler|workflow_engine|executors|lineage|artifact|node_graph|seed_\w+)"
    ),
    re.compile(
        r"channels/web/orchestration/(api|scheduler|workflow_engine|executors|lineage|artifact|node_graph|seed_\w+)"
    ),
    re.compile(r"dataagent[./](orchestration|plan|builder|lineage)\b"),
    re.compile(r"/api/orchestration\b"),
    re.compile(r"dataagent/(orchestration|plan|builder|lineage)\b"),
    re.compile(r"\bstruct_notify\b"),
    re.compile(r"\bexecute_ddl\b"),
    re.compile(r"\bcreate_database\b|create-database"),
)
# 保留的技能里不得再教的命令
REMOVED_SKILL_COMMANDS = re.compile(r"dwcli\s+(plan|task|workflow|instance|lineage|builder|sql\s+ddl)\b")
# 这些基座文件不承载表结构变更通知
BASELINE_FILES_TOUCHED_FOR_STRUCT_CHANGE = (
    "server/runtime/session/session_history.py",
    "common/schema/message.py",
    "server/wire_truncate.py",
)
STRUCT_CHANGE_IN_BASELINE = re.compile(r"struct_change|StructChange|struct-change")


def _py_files(*roots: pathlib.Path):
    for root in roots:
        for path in root.rglob("*.py"):
            if "__pycache__" not in path.parts:
                yield path


def _is_extension_test(path: pathlib.Path) -> bool:
    """扩展包自带的测试，按扩展自己的用语命名，不属于产品源码。"""
    try:
        parts = path.relative_to(J / "extensions").parts
    except ValueError:
        return False
    return "tests" in parts


def _imported_modules(tree: ast.AST):
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            yield node.module
            for alias in node.names:
                yield f"{node.module}.{alias.name}"
        elif isinstance(node, ast.Import):
            for alias in node.names:
                yield alias.name


def _routes() -> dict:
    # The independent package is the single source of truth; the jiuwenswarm
    # module remains only as a compatibility entry point.
    source = REPO / "packages" / "dwcli" / "src" / "dwcli" / "main.py"
    tree = ast.parse(source.read_text(encoding="utf-8"))
    for node in tree.body:
        target = node.target if isinstance(node, ast.AnnAssign) else (
            node.targets[0] if isinstance(node, ast.Assign) else None
        )
        if getattr(target, "id", "") == "ROUTES" and isinstance(node, (ast.Assign, ast.AnnAssign)):
            return ast.literal_eval(node.value)
    raise AssertionError("dwcli.py 里找不到 ROUTES")


# ---------------------------------------------------------------------------
# 数据开发相关的文件、接口和引用都不存在
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("rel", REMOVED_FILES)
def test_removed_file_is_gone(rel: str):
    assert not (J / rel).exists(), f"{rel} 应当已删除"


@pytest.mark.parametrize("rel", REMOVED_DIRS)
def test_removed_dir_is_gone(rel: str):
    assert not (J / rel).exists(), f"{rel} 应当已删除"


def test_no_source_references_removed_modules():
    """引擎和脚本里不得再引用被删除的模块、接口和函数（按语法树和字符串两种方式查）。"""
    offenders: list[str] = []
    for path in _py_files(J, REPO / "scripts", REPO / "dataswarm"):
        if _is_extension_test(path):
            continue
        text = path.read_text(encoding="utf-8-sig", errors="replace")
        try:
            tree = ast.parse(text)
        except SyntaxError:
            tree = None
        if tree is not None:
            for name in _imported_modules(tree):
                for pattern in REMOVED_REFERENCES[:5]:
                    if pattern.search(name):
                        offenders.append(f"{path.relative_to(REPO)}: import {name}")
        for pattern in REMOVED_REFERENCES:
            for match in pattern.finditer(text):
                offenders.append(f"{path.relative_to(REPO)}: {match.group(0)}")
    assert not offenders, "还有地方引用已删除的内容：\n" + "\n".join(sorted(set(offenders))[:30])


def test_dwcli_has_no_removed_groups_and_no_ddl():
    routes = _routes()
    left = [group for group in REMOVED_CLI_GROUPS if group in routes]
    assert not left, f"dwcli 里还有数据开发的命令组：{left}"
    assert "ddl" not in routes.get("sql", {}), "dwcli 的 sql 命令组里还有 ddl"


def test_removed_skills_are_gone():
    left = [name for name in REMOVED_SKILLS if (SKILLS / name).exists()]
    assert not left, f"技能目录里还有被删除的技能：{left}"


def test_kept_skills_do_not_teach_removed_commands():
    offenders: list[str] = []
    for path in SKILLS.rglob("*"):
        if not path.is_file() or path.suffix not in {".py", ".md"}:
            continue
        if any(part in REMOVED_SKILLS for part in path.parts):
            continue
        for line_no, line in enumerate(path.read_text(encoding="utf-8-sig", errors="replace").splitlines(), 1):
            if REMOVED_SKILL_COMMANDS.search(line):
                offenders.append(f"{path.relative_to(SKILLS)}:{line_no}")
    assert not offenders, "保留的技能里还在教被删除的命令：\n" + "\n".join(offenders[:20])


def test_removed_tables_have_no_ddl():
    left = sorted(p.name for p in DDL.glob("*.sql") if any(p.name.startswith(table + ".") for table in REMOVED_TABLES))
    assert not left, f"建表脚本里还有数据开发的表：{left}"


@pytest.mark.parametrize("rel", REMOVED_FRONTEND)
def test_removed_frontend_is_gone(rel: str):
    assert not (FRONTEND_SRC / rel).exists(), f"前端 {rel} 应当已删除"


def test_frontend_wiring_is_cleaned():
    """保留的前端文件里不再接线到已删除的页面和面板。"""
    checks = {
        "App.tsx": re.compile(
            r"StructChange|structChange|dataAsset|parseDevelopmentRoute|parseWorkflowRunRoute|DataAssetApp|WorkflowRunPage"
        ),
        "components/ToolPanel/index.tsx": re.compile(r"StructChange|structChange"),
        "features/historyRestore.ts": re.compile(r"struct_change|StructChange|structChange"),
        "hooks/useWebSocket.ts": re.compile(r"struct_change|StructChange|structChange"),
        "stores/index.ts": re.compile(r"structChange|StructChange"),
        "multi-session/routing/useChatRoute.ts": re.compile(r"parseDevelopmentRoute|dataAsset"),
        "multi-session/routing/route.ts": re.compile(r"DataManagementPage = [^'\n]*'lineage'"),
    }
    offenders = []
    for rel, pattern in checks.items():
        text = (FRONTEND_SRC / rel).read_text(encoding="utf-8-sig", errors="replace")
        for match in pattern.finditer(text):
            offenders.append(f"{rel}: {match.group(0)}")
    assert not offenders, "前端里还有残留的接线：\n" + "\n".join(offenders[:20])


# ---------------------------------------------------------------------------
# 结构变更通知：基座文件不承载结构变更通知
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("rel", BASELINE_FILES_TOUCHED_FOR_STRUCT_CHANGE)
def test_baseline_files_no_longer_carry_struct_change(rel: str):
    text = (J / rel).read_text(encoding="utf-8-sig", errors="replace")
    hits = sorted({match.group(0) for match in STRUCT_CHANGE_IN_BASELINE.finditer(text)})
    assert not hits, f"{rel} 里还有结构变更通知的内容：{hits}"


# ---------------------------------------------------------------------------
# 产品对用户的数据库只读，引擎不提供写入口
# ---------------------------------------------------------------------------


def _top_level_functions(path: pathlib.Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8-sig", errors="replace"))
    return {node.name for node in tree.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}


def test_sql_service_only_reads():
    names = _top_level_functions(ENGINE / "sql" / "service.py")
    assert not names & {"execute_ddl", "_emit_struct_change", "_is_ddl_sql"}, names
    assert {"run_sql", "explain_sql"} <= names, "查询和预检要保留"


def test_datasource_service_does_not_create_database():
    names = _top_level_functions(ENGINE / "datasource" / "service.py")
    assert "create_database" not in names


def test_skill_client_does_not_write():
    names = _top_level_functions(SKILLS / "_dw_common" / "scripts" / "dw_client.py")
    assert "execute" not in names, "技能公共库不应当再提供写数据库的函数"
    assert {"query", "query_dict", "business_read"} <= names, "读取的函数要保留"


def test_frontend_has_no_create_database():
    offenders = []
    for path in (FRONTEND_SRC / "features" / "datasource").rglob("*"):
        if path.is_file() and path.suffix in {".ts", ".tsx"}:
            text = path.read_text(encoding="utf-8-sig", errors="replace")
            if re.search(r"create-database|createDatabase|CreateDatabase", text):
                offenders.append(str(path.relative_to(FRONTEND_SRC)))
    assert not offenders, f"数据源页面的创建数据库入口还在：{offenders}"
