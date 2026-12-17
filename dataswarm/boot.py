# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""DataSwarm 启动引导：dataswarm* CLI 入口统一经本模块注入默认运行时根目录与端口基准。

解决的问题：DataSwarm 与基座 jiuwenswarm 同机共存时，默认都落在 ``~/.jiuwenswarm``
会互相覆盖配置/会话/产物。核心服务本就支持 ``JIUWENSWARM_DATA_DIR`` 环境变量
（``jiuwenswarm.common.utils.get_user_workspace_dir``），缺的只是默认值——本模块
在入口处补上：

- ``JIUWENSWARM_DATA_DIR`` 默认 ``~/.dataswarm``（``JIUWENSWARM_HOME`` 设定时为
  ``<JIUWENSWARM_HOME>/.dataswarm``，与基座解析 ``~/.jiuwenswarm`` 的基准一致）。
  全部用 ``setdefault``：用户显式设置、多实例（``--name``）注入永远优先。
- 端口基准组整组 +11000：``agent_server=29092 / web=30000 / gateway=30001 /
  frontend=16173``。避开基座默认组（18092/19000/19001/5173）及其回退扫描段
  （index 0..9，即 agent 18xxx-27xxx、web/gateway 19xxx-28xxx、frontend
  5xxx-14xxx），也低于 Linux 临时端口段下沿 32768——与基座同跑时互不抢占，
  bind 探测回退降级为纯保险。
- ``JIUWENSWARM_DATA_LAYOUT`` 默认 ``legacy``：运行时根目录保持平铺布局，不做
  profile 分区迁移。分区迁移要建兼容符号链接，Windows 上缺少符号链接权限时会
  请求 UAC 提权、拒绝即中止启动，迁移前还会结束占用数据目录的其他进程。网关等
  子进程继承同一取值，保证各进程布局一致。

注意：
- 命名实例（``--name``）的端口组在 ``instances.yaml`` 里显式持久化，历史实例
  仍用旧基准的组；如与基座同跑冲突，重建实例或手改 yaml 端口组。
- ``dwcli`` / ``jiuwenbox*`` 入口不经本模块（Agent.md 对外标识约定不变）；
  ``dwcli`` 经 ``DWAGENT_BASE`` 与继承的进程环境发现服务。
- 直接 ``python -m jiuwenswarm.<module>`` 启动不经入口，需自行 export 同名
  环境变量（``scripts/dev/restart-dev.sh`` 已统一 export）。
"""
from __future__ import annotations

import logging
import os
import re
import sys
from pathlib import Path

logger = logging.getLogger("dataswarm-boot")

_DATA_DIR_NAME = ".dataswarm"

# 上下文卸载的受保护名单条目：分析流程取回的结果保持原文，不卸载成摘要
_PROTECTED_RESULT_READ = "analysis_task:read-results"
_OFFLOADER_SECTION_RE = re.compile(r"^[ \t]*message_summary_offloader_config:", re.MULTILINE)
_PROTECTED_LIST_RE = re.compile(r"^[ \t]+protected_tool_names:[ \t]*\[(?P<items>[^\]]*)\]", re.MULTILINE)

# 端口基准组：基座 BASE_PORTS 整组 +11000（组内偏移关系不变）
_DEFAULT_PORT_BASES = {
    "JIUWENSWARM_AGENT_SERVER_PORT": "29092",
    "JIUWENSWARM_WEB_PORT": "30000",
    "JIUWENSWARM_GATEWAY_PORT": "30001",
    "JIUWENSWARM_FRONTEND_PORT": "16173",
}


def _default_data_dir() -> Path:
    """默认运行时根目录：``<JIUWENSWARM_HOME 或 home>/.dataswarm``。"""
    env_home = os.getenv("JIUWENSWARM_HOME")
    base = Path(env_home).expanduser() if env_home else Path.home()
    return base / _DATA_DIR_NAME


def _protect_analysis_results(config_file: Path) -> bool:
    """确保用户配置的卸载受保护名单里有「读取分析结果」这一项。

    分析流程取回的结果要基于原始数据，不能被上下文卸载成摘要。这一项写在配置模板的
    名单里；基座迁移配置时保留用户已有的名单，存量配置不会自动补上，所以在启动时补。
    配置里没有卸载这一段时不处理，基座迁移时会从模板补上整段。

    Args:
        config_file: 用户数据目录下的 ``config/config.yaml``。

    Returns:
        文件被改写时返回 True；条目已存在、文件不存在或无法识别时返回 False。
    """
    try:
        raw = config_file.read_bytes()
    except OSError:
        return False
    text = raw.decode("utf-8")
    section = _OFFLOADER_SECTION_RE.search(text)
    if section is None:
        return False
    section_indent = len(section.group(0)) - len(section.group(0).lstrip())
    match = _PROTECTED_LIST_RE.search(text, section.end())
    if match is None:
        return False
    if len(match.group(0)) - len(match.group(0).lstrip()) <= section_indent:
        return False  # 名单不在卸载配置这一段里
    if _PROTECTED_RESULT_READ in match.group("items"):
        return False
    items = match.group("items")
    addition = f', "{_PROTECTED_RESULT_READ}"' if items.strip() else f'"{_PROTECTED_RESULT_READ}"'
    new_text = text[: match.end("items")] + addition + text[match.end("items") :]
    try:
        config_file.write_bytes(new_text.encode("utf-8"))
    except OSError as exc:
        logger.warning("[dataswarm-boot] 补卸载受保护名单失败: %s", exc)
        return False
    return True


def _apply_defaults() -> None:
    """注入 DATA_DIR 与端口基准默认值（setdefault，显式设置优先）。"""
    # 编码统一（UTF-8 everywhere）L1 进程树注入：Windows 中文系统的 stdio
    # （管道/重定向模式）与 open() 默认编码回落 locale（GBK），跨进程/落盘
    # 数据的编码不能交给部署环境——服务树内统一 UTF-8（Linux/macOS 本就是
    # UTF-8，等于把 Windows 拉齐多数派）。setdefault：显式设置、调试场景
    # 永远优先。dwcli 另有入口级 reconfigure 兜底（被裸环境调起不依赖本注入）。
    os.environ.setdefault("PYTHONUTF8", "1")
    os.environ.setdefault("PYTHONIOENCODING", "utf-8:replace")
    # PYTHONUTF8 是解释器启动时读取的，本进程已启动不生效——入口进程自己的
    # stdio 运行时 reconfigure 补齐（dataswarm-web 等直启形态进程内跑服务，
    # 管道/重定向输出同样要 UTF-8）；open() 默认编码启动时已定、运行中不可改，
    # 由「文件 IO 必须显式 encoding」规则兜底。控制台形态 reconfigure 为 no-op
    # （_WindowsConsoleIO 本就按 UTF-8 字节消费）。
    for _stream in (sys.stdout, sys.stderr):
        if hasattr(_stream, "reconfigure"):
            _stream.reconfigure(encoding="utf-8", errors="replace")
    if "JIUWENSWARM_DATA_DIR" not in os.environ:
        data_dir = _default_data_dir()
        os.environ["JIUWENSWARM_DATA_DIR"] = str(data_dir)
        logger.info("[dataswarm-boot] JIUWENSWARM_DATA_DIR 默认注入: %s", data_dir)
    for key, value in _DEFAULT_PORT_BASES.items():
        os.environ.setdefault(key, value)
    # 运行时根目录保持平铺布局（见模块说明）；显式设置优先。
    os.environ.setdefault("JIUWENSWARM_DATA_LAYOUT", "legacy")
    # 分析链路 shell 统一：Windows 上模型混用 bash/PowerShell 会导致
    # heredoc、$var、引号语义漂移报错——偏好 bash 时系统提示与
    # shell_type=auto 路由统一走 Git Bash（不可用的机器自动回退现状判定）。
    # setdefault：基座裸跑/显式关闭（设为 auto）不受影响
    os.environ.setdefault("JIUWENSWARM_SHELL_PREFERENCE", "bash")
    # Data-domain routes are served by the engine, independent of the UI port.
    port = os.getenv("DATASWARM_ENGINE_PORT") or "30003"
    os.environ.setdefault("DATASWARM_ENGINE_URL", f"http://127.0.0.1:{port}")
    os.environ.setdefault("DWAGENT_BASE", os.environ["DATASWARM_ENGINE_URL"])
    # agent 的 bash 工具继承本进程 PATH：把服务自身的 Python 目录前置，保证
    # skill 文档教的 `python -m dwcli` 解析到服务的 Python，
    # 避免 PATH 只含系统 Python 时 agent 首次调用找不到模块。
    exe_dir = os.path.dirname(os.path.abspath(sys.executable))
    path_sep = ";" if os.name == "nt" else ":"
    if exe_dir and exe_dir not in (os.environ.get("PATH") or "").split(path_sep):
        os.environ["PATH"] = exe_dir + path_sep + (os.environ.get("PATH") or "")
        logger.info("[dataswarm-boot] PATH 前置服务 Python 目录: %s", exe_dir)
    if _protect_analysis_results(Path(os.environ["JIUWENSWARM_DATA_DIR"]) / "config" / "config.yaml"):
        logger.info("[dataswarm-boot] 配置的卸载受保护名单已补上 %s", _PROTECTED_RESULT_READ)


def main() -> None:
    """dataswarm（CLI 总入口）引导。"""
    _apply_defaults()
    _prepare_extensions()
    from jiuwenswarm.channels.cli.main import main as cli_main

    cli_main()


def process_main() -> None:
    """dataswarm-process 引导。"""
    _apply_defaults()
    _prepare_extensions()
    from jiuwenswarm.channels.process_cli.main import main as target

    target()


def _prepare_extensions(*, initialized: bool = False) -> None:
    """Resolve the selected instance before the host scans its V2 installation directory."""
    import argparse

    from dataswarm.extension_runtime import ensure_product_extensions
    from dataswarm.instance_defaults import prepare_instance_config
    from dataswarm.skill_runtime import ensure_product_skills

    parser = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
    parser.add_argument("--name")
    parser.add_argument("--restart", nargs="?", const="default")
    args, rest = parser.parse_known_args(sys.argv[1:])
    if any(arg.split("=")[0] in {"--list", "--stop", "--status", "--help", "-h"} for arg in rest):
        return
    name = args.name or args.restart
    if name and name != "default":
        from jiuwenswarm.instance_manager import get_instance_config

        instance = get_instance_config(name)
        if not instance or not instance.workspace.is_dir():
            return
        root = instance.workspace
    else:
        root = Path(os.environ["JIUWENSWARM_DATA_DIR"])
    prepare_instance_config(root, initialized=initialized)
    ensure_product_skills(root)
    ensure_product_extensions(root)


def app_main() -> None:
    """dataswarm-app 引导。"""
    _apply_defaults()
    _prepare_extensions()
    from jiuwenswarm.app import main as target

    target()


def agentserver_main() -> None:
    """dataswarm-agentserver 引导。"""
    _apply_defaults()
    _prepare_extensions()
    from jiuwenswarm.server.app_agentserver import main as target

    target()


def gateway_main() -> None:
    """dataswarm-gateway 引导。"""
    _apply_defaults()
    from agent_gateway.app_gateway import main as target

    target()


def web_main() -> None:
    """dataswarm-web 引导。"""
    _apply_defaults()
    from jiuwenswarm.channels.web.app_web import main as target

    target()


def start_main() -> None:
    """dataswarm-start 引导。"""
    _apply_defaults()
    _prepare_extensions()
    from jiuwenswarm.start_services import main as target

    target()


def stop_main() -> None:
    """dataswarm-stop 引导：停 ``dataswarm-start`` 起的常规实例（default）。

    停命名实例使用 ``dataswarm-start --stop <name>``。
    """
    _apply_defaults()
    from jiuwenswarm.start_services import main as target

    sys.argv = [sys.argv[0], "--stop", "default"]
    target()


def init_main() -> int:
    """dataswarm-init 引导。"""
    _apply_defaults()
    from jiuwenswarm.init_workspace import main as target

    result = target()
    if result == 0:
        _prepare_extensions(initialized=True)
    return result


def desktop_main() -> None:
    """dataswarm-desktop 引导。"""
    _apply_defaults()
    _prepare_extensions()
    from jiuwenswarm.channels.desktop.desktop_app import main as target

    target()


def acp_main() -> None:
    """dataswarm-acp 引导。"""
    _apply_defaults()
    _prepare_extensions()
    from jiuwenswarm.acp.provider import main as target

    target()


def acp_chat_main() -> None:
    """dataswarm-acp-chat 引导。"""
    _apply_defaults()
    _prepare_extensions()
    from jiuwenswarm.acp.cli import main as target

    target()
