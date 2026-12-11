# 数仓工程约定

Doris 使用陷阱、schema 双方言、skill 双目录与 release 形态默认值纪律。改到相关代码前先读本文件，具体写法以工程已有实现为准。

## release 形态优先（默认值纪律）

代码里的端口、目录等**默认值一律按 release（whl / 桌面）单实例形态写**；dev 源码形态与基座形态的差异用 env 注入表达（`dataswarm/boot.py`、`restart-dev.sh` 已做），不进代码默认值。

- **Web API base 默认 `http://127.0.0.1:16173`**（FRONTEND_PORT：release 单实例 app_web 静态 + `/api` 一体，是唯一恒在的监听）。`30002` 只是 dev 源码形态的独立 app_web 监听；`19002`/`5173` 是基座形态——回落/探测链永远 16173 在前，dev 差异靠 `WEB_API_PORT` 等 env 注入
- **数据目录回退默认 `~/.dataswarm`**（`JIUWENSWARM_DATA_DIR` 优先）。`dwcli` 不经 `dataswarm/boot.py` 的入口，在 `main()` 自行 setdefault 同值；skill 脚本路径解析统一走 `_dw_common/scripts/dw_paths.py`（同链）
- **SKILL.md / 对外文档的示例地址用双形态一致的值**（如 16173：dev 形态经 vite `/api` 代理可达，release 形态 app_web 一体服务），不写 dev 专属端口
- **判别法**：这个默认值在「whl 安装、无任何 env 的机器」上是否正确？正确才算 release 形态；dev-only 差异（独立 30002 监听、vite 代理目标）一律 env 化

## Doris 陷阱

- `VERSION()` 恒返回 `5.7.99`，能力判定必须取 `@@version_comment`（参考技能公共库 `_dw_common/scripts/capability.py` 的写法）
- `SHOW` / `DESCRIBE` / 聚合查询禁止追加 `LIMIT`；`information_schema` 查询禁止占位符参数（Nereids arity bug），一律字面拼接
- Doris 无跨语句事务原子性：批量写入按行收集失败并汇总重试指引，不要宣称整批事务回滚
- 元数据库目标态是 MySQL（业务库才用 Doris）：新代码保持方言无关，禁用 Doris 特有语法
- 连接串只从运行时 config yaml 解析；展示时去除用户名、密码和敏感 query 参数

## schema 双方言

- `deploy/schema/ddl/` 是系统表 schema 唯一真相源，每张表两份：`.ddl.sqlite.sql` + `.ddl.mysql.sql`，**必须同时改**（doris 方言已退役，2026-10-24 删除全部 `.ddl.doris.sql`）
- 建表经 `ensure_system_schema` 幂等执行；改完跑 `python scripts/dw-ops/sync_schema.py` 校验
- 新增 DDL 模仿同方言已有脚本的写法

## skill 双目录

- 开发目录：`dataswarm/skills/`，修改通过普通 MR 直接合入开源仓。
- 运行目录：`$JIUWENSWARM_DATA_DIR/agent/workspace/skills/`，默认 `~/.dataswarm`；Python 启动入口自动调用 `dataswarm.skill_runtime` 同步，含 `_dw_common/`。重启生效，不提供热监听。显式调试使用 `python -m dataswarm.skill_runtime`。
- 改 skill 前先读同类 skill 的格式；SKILL.md 只写参数 / 命令 / 触发词等行为指令，不写解析链科普、硬编码库名或跨步骤教导（会反教模型）
- skill 脚本在 runtime 下 `_PROJECT_ROOT` 失效，`_dw_common` 须就近解析；Doris 查空列表也要走 fallback，不只捕获异常

## skill 文档纪律（通用方法论，非用例补丁）

skill 文档（SKILL.md / references / docs）的读者是产品 agent 在**所有场景**下的执行——
写可迁移的规范与方法论，不写从单个失败用例逆向出来的补丁（2026-10-29 立规，
当日已按此标准清理 dw-analysis / dw-report / data-insight 等六个 skill 的存量）：

- **禁止进 skill 的内容**：案例专名（评测用例 id、演示库名）、评测内部术语
  （真值 / 断言 / judge / result_checks 等仅评测侧消费的概念）、run 复盘叙述
  （「实测浪费 N 轮」「-1%~-35%」「某次事故」）——这些证据属评测 findings 台账
- **判别法**：去掉评测语境后这句话还成立吗？成立才留。结构 = 原则 + 机制/为什么
  （如「截断数据进证据链即失真」）；配通用示例可以，规则按例子写不行
- **量纲 / 键格式等评测侧形态约定**留在评测资产（用例 YAML notes、eval skill
  自身的文档），不进产品 skill
- **修复优先级**：能修代码（别名 / 校验 / 判定逻辑）不加提示词；确需新增提示词
  规则，加完走正常回归验证行为确有改善，否则回滚——提示词手段可能无效（F-008
  两轮提示词修复均无效的实证），堆多了稀释注意力
- **行为声明对着实际存在的东西写**：命令、参数、输出字段先核实再用，禁止想当然
  写不存在的字段（2026-10-29 清理时曾把臆想的 samples 字段写进 lineage 规则，
  核实后改回真实字段）

## dwcli 约定

- 无 params 通道，SQL 一律字面拼接（`LIMIT ?` 会双重 LIMIT 报错）
- 服务端新增查询参数必须同步 `dwcli query` 白名单，漏了会 exit 2 被静默吞成空结果
- `ROUTES` 是 dict 字面量，重复键会静默覆盖前键；`invalid choice` 先查 SKILL.md 与 ROUTES 是否失配

## 编码统一约定（UTF-8 everywhere，2026-11-06 立规）

进程树单一编码策略 = UTF-8，不随 Windows locale（GBK）漂移。理由：跨进程/落盘
数据的编码不能交给部署环境（Linux/macOS 本就是 UTF-8，等于把 Windows 拉齐
多数派）；GBK 装不下 ✓/emoji 等 agent 链路字符会直接崩。三层防线：

- **L1 进程树 env**：`dataswarm/boot.py` 的 `_apply_defaults` 与 `scripts/dev/restart-dev.sh`
  setdefault `PYTHONUTF8=1` + `PYTHONIOENCODING=utf-8:replace`（显式设置永远优先）
- **L2 单点自兜底**：`dwcli.main()` 入口 reconfigure stdout/stderr——dwcli 不经
  boot 入口，可能被裸环境调起，不依赖父进程 env
- **L3 数据边界**：文件 IO 必须显式 `encoding=`；外部数据文件（GBK CSV 等）按
  内容嗅探显式声明，与内部协议编码无关

可执行规则：

1. print JSON 的 CLI 入口必须 reconfigure(encoding="utf-8", errors="replace")
2. subprocess 消费一律 `decode("utf-8", errors="replace")`
3. 文件 IO 必须显式 `encoding="utf-8"`，禁止省略（Windows 默认 GBK 乱码；
   `read_text("utf-8")` 位置参数形式同样算显式）
4. `PYTHONUTF8=1` 会改 `open()` 默认编码（Windows: GBK→UTF-8）——新增代码不
   受影响（规则 3 已显式），但存量隐式调用须审计显式化后环境才可切换
5. 回归防线：`tests/unit_tests/cli/test_dwcli.py::test_stdout_is_utf8_in_pipe_mode`
   （剥 env 继承裸跑管道，中文 Windows 上删掉 L2 必红）

## LLM 面输出打点（站立约定）

- skill 脚本任何进 LLM 对话的 stdout 输出必须记体量：`analysis_flow._emit(payload, manifest, step)`
  模式——`stdout_trace` 追加 `{step, at, stdout_chars}`，恒开启不随 `ANALYSIS_LLM_TRACE` 门控
  （2026-10-21 会话 plan 命令 stdout 128K 尖峰因无打点靠事后解剖才发现，方案
  既有打点方案 §2）
- 新增 LLM 面命令/接口时同款打点；给 LLM 的素材只出**消费所需字段**——审计出处
  （sha256/parser/文档路径等）只落 manifest/存储层，不进 LLM 上下文（单条规则出处
  734 字符 = 正文 5 倍的教训）
