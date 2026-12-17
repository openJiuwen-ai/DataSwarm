# 数据知识引擎的公共模块（dataswarm/knowledge/engine/common/）

引擎里各个业务模块共用的部分。规约见 `docs/specs/S_08`、`docs/specs/S_11`。

## 模块构成

| 文件或目录 | 职责 |
|---|---|
| `meta_db.py` | 元库访问层：连接当前工作空间的元库、执行语句、取回结果；初始化时建表，并清理已退役的表 |
| `db.py` | 旧的业务子包共用的数据库入口，转出连接层和几个判断函数 |
| `schema/` | 建表脚本的应用逻辑：按数据目录、仓库、安装包的顺序找到建表脚本，幂等地建表 |
| `workspace_context.py`、`workspace_store.py` | 工作空间：登记、配置解析、按工作空间切换元库 |
| `timeutil.py`、`validation_feedback.py`、`digest.py`、`finding_identity.py` | 时间、校验反馈、摘要计算等工具 |
| `paths.py` | 定位数据目录：环境变量 `JIUWENSWARM_DATA_DIR` 优先，没有设置时用 `~/.dataswarm`。与基座共用同一个数据根目录 |
| `config.py` | 引擎自己的配置文件 `<数据目录>/config/knowledge.yaml`：对话模型、知识抽取模型、嵌入模型、上下文长度。文件不存在时，第一次启动从基座的 `config.yaml` 导入一次模型配置 |
| `redact.py` | 给日志和错误详情里的凭据脱敏：连接串里的用户名和密码、接口密钥、令牌 |
| `settings_store.py` | 图谱和向量设置的独立密钥及原子写入，不共用管理令牌 |
| `atomic_json.py` | JSON 文件的原子写：先写临时文件再替换目标文件，读的一方不会读到写了一半的内容 |
| `json_arguments.py` | 修复模型输出的、格式有误的工具参数 JSON（括号多出或缺少等），修复不成对象时保留原文 |

## 本地铁律

1. 初始化元库时先建表、后清理已退役的表：存量环境的运行时目录里可能还留着旧脚本的副本，先清理会把旧表重新建出来。
2. 元库是 SQLite/MySQL 双方言，占位符经 `_exec` 适配，业务代码不要自己拼方言。
3. 工作空间元库按请求携带的标识打开，不靠进程里的全局状态；用完要恢复上下文。
4. 产品对用户的数据库只读：这里只操作引擎自己的元库。
5. 引擎不引用基座的代码，也不读写基座的配置文件。取数据目录用 `paths.get_user_workspace_dir()`，读写模型配置用 `config.load_config()` 和 `config.update_config()`。改配置时通过这两个函数，不要直接解析 YAML，也不要在别处打开基座的 `config.yaml`（守护测试会检查）。
6. 配置文件里保留 `${变量名}` 占位符，读取时才用环境变量替换；写回时不要把环境变量的值写进文件。

## 当前的行为

- `set_current` 进入请求/任务作用域时完整解析工作空间，`current_workspace` 与同空间 `metadata_db_ref` 复用该结果；退出后恢复外层。显式 `resolve` 和下一作用域重新读取登记信息，供配置修改后立即读取。作用域复用不缓存数据源代际或快照有效性。契约见 S08，回归见 `tests/unit_tests/test_workspace_context.py` 和 `tests/unit_tests/dataagent/test_ontology_workbench.py`。

## 改哪里，验证哪里

- `tests/unit_tests/orchestration/`：元库访问层（`test_meta_db.py`）、多工作空间隔离（`test_workspace_isolation.py`）。
- `tests/unit_tests/web/test_ensure_dialect.py`：建表脚本两种方言是否成对。
- `tests/unit_tests/knowledge_engine/`：数据目录与配置文件（`test_engine_paths.py`、`test_engine_config.py`）、脱敏（`test_engine_redact.py`）、引擎与基座的边界（`test_guard_layout.py`）。
- 改建表逻辑后跑 `python scripts/dw-ops/sync_schema.py` 同步运行时目录里的副本。

## 文档同步

改表结构时同时修改两份方言的 DDL，并同步修订 `docs/specs/S_11`；提交方式见 `docs/AGENTS.md`。
