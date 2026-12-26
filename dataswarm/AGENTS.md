# DataSwarm 自研代码入口

本目录承载 DataSwarm 的启动引导、外部依赖适配和数据知识引擎，与基座 `jiuwenswarm/` 同级。全局协作规则见[仓库入口](../AGENTS.md)；进入子目录修改之前，继续读取目标目录就近的 `AGENTS.md`，按任务加载资料。

## 目录导航

| 路径 | 职责 | 进一步阅读 |
|---|---|---|
| `instance_defaults.py`、`resources/` | 目标实例初始化、模型默认值及产品自带的 OSSIE、本体和构建时 DDL | [F13](../docs/features/F_13_backend-system-extensions.md) |
| `boot.py` | `dataswarm*` CLI 启动引导，注入数据目录、端口和进程环境默认值，再转入基座入口 | [入口声明](../pyproject.toml)、[启动与适配迁移决策](../docs/features/F_04_reduce-base-runtime-patch.md) |
| `skills/`、`skill_runtime.py` | 产品技能唯一开发源、启动时自动部署及受管文件更新 | [技能指南](skills/AGENTS.md)、[S12](../docs/specs/S_12_product-skill-contract.md) |
| `extension/`、`extension_runtime.py` | 产品系统插件及启动时的首次部署，JiuwenSwarm V2 负责加载 | [插件目录](extension/AGENTS.md)、[F10](../docs/features/F_10_analysis-worker-extension.md)、[F14](../docs/features/F_14_settings-plugin-pages.md) |
| `adapters/jiuwenswarm/` | 面向 jiuwenswarm 的展示适配定制模块（分析依据面板插件与 iframe 页面） | [模块指南](adapters/jiuwenswarm/analysis_panel/AGENTS.md)、[F18](../docs/features/F_18_analysis-panel-adaptation.md) |
| `baseline.json` | 只恢复 `jiuwenswarm/` 的精确基线锁；通过普通 MR 修改 | [双路径开发](../docs/agent-guide/patch-only-development.md) |
| `upstream_patches/` | 对 openjiuwen 等外部依赖的运行时适配，包括 shell 环境、命令路由与空正文保护 | 各补丁模块说明、[迁移决策](../docs/features/F_04_reduce-base-runtime-patch.md) |
| `knowledge/engine/` | 数据接入、分析执行、语义、指标、术语、知识、工作空间与治理等业务实现 | [业务模块入口](knowledge/engine/AGENTS.md) |
| `knowledge/service/` | 知识引擎独立进程的入口、HTTP 分发、启动流程和内部分析会话协议 | [服务入口](knowledge/service/AGENTS.md) |
| `knowledge/client/` | 运行于 AgentServer 的会话 SDK 适配，通过内部 HTTP 调用知识引擎 | [客户端入口](knowledge/client/AGENTS.md) |

分析主管和取数通过 V2 系统插件接入。前端、空间提示和网关仍有位于 `jiuwenswarm/` 的接入点，直接修改生成基座 patch；本目录源码和技能通过普通 MR 合入开源仓。

## 架构边界与出处

- `knowledge/engine/` 与 `knowledge/service/` 不引用基座代码；`knowledge/client/` 可以适配基座 SDK。引擎与基座通过数据目录和进程间 HTTP 衔接。出处：[目录与依赖守护测试](../tests/unit_tests/knowledge_engine/test_guard_layout.py)、各子目录指南。
- 分析执行、预算和报告状态的修改归引擎进程；会话客户端经内部 HTTP 调用，不直接执行或修改本地分析状态。出处：[客户端指南](knowledge/client/AGENTS.md)、[进程归属验证](../tests/unit_tests/knowledge_engine/test_analysis_session_process.py)。
- 产品适配保留在自研模块，基座保留必要接入点；外部依赖补丁的安装方式及退役条件按模块说明核对。出处：[启动与适配迁移决策](../docs/features/F_04_reduce-base-runtime-patch.md)、[补丁安装入口](upstream_patches/__init__.py)。

数据只读、工作空间隔离、元库访问和连接器边界按业务模块指南及对应 spec 执行；本页不重复维护各子域契约。

## 当前的行为

- `boot.py` 在调用基座入口前设置默认环境，显式环境变量优先；具体默认值以源码和启动测试为准。直接运行基座模块不会经过这一引导。
- `upstream_patches/` 提供显式、幂等的安装函数；补丁文件存在不代表当前进程已经安装，需核对调用点及实际运行环境。
- 知识引擎的启动脚本、监听配置、日志与数据目录见[服务指南](knowledge/service/AGENTS.md)。源码变更、设计描述和进程是否已加载分别核验。

这些实现行为可以随功能调整；调整时同步更新本页涉及的导航与相应子目录指南。

## 验证入口

| 改动范围 | 优先核验 |
|---|---|
| 启动引导与默认环境 | `tests/unit_tests/test_dataswarm_boot.py`、`tests/unit_tests/test_dataswarm_boot_config.py` |
| 依赖补丁 | `tests/unit_tests/common/test_upstream_patches.py`、`test_shell_env_patch.py`、`test_file_coverage_patch.py`；命令路由另看 `tests/unit_tests/agents/test_powershell_routing.py`、`test_preferred_shell_routing.py`、`test_shared_shell_discovery.py` |
| 目录或依赖边界 | `tests/unit_tests/knowledge_engine/test_guard_layout.py` |
| 引擎业务、服务或客户端 | 对应子目录 `AGENTS.md` 所列的相关测试与运行验证 |

修改代码前按[开发与运行](../docs/agent-guide/development.md)和根入口加载相关规范；修改设计前读取对应 spec/feature。文档归档与同步规则见[文档体系](../docs/AGENTS.md)。本页只维护稳定实现导航；探索性草稿放贡献者在本机约定的仓库外资料目录，每个主题独立子目录；不把个人绝对路径写成团队要求。
