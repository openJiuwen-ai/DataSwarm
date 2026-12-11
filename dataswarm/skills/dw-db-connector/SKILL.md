---
name: dw-db-connector
description: 数据库连接与探查能力已上收服务端。当用户提到"探查数据库/看库里有哪些表/表结构/查看表定义/数据库结构/inspect schema/看看表/列信息/索引/连库/查表"时使用。本 skill 仅作文档索引——查询/探查/写库一律经 `dwcli sql|databases`(web API),skill 侧不再持有连接代码。连接层实现在 `dataswarm.knowledge.engine.access.db_connector`(服务端)。
allowed_tools: [bash, read_file]
---

# dw-db-connector · 数据库连接能力

已采集的字段画像与统计通过 nl2sql 的召回材料 field_context 获取；分析会话使用 analysis_task 返回材料。表结构探查不提供画像消费入口，不查询内部画像元表代替召回。

只问“有哪些表/表结构”时直接执行本技能的只读元数据命令，不进入完整分析或扫描业务值。缺少绑定返回现有配置缺口，不自动升级分析。“接入新数据源/建仓/写表”交对应功能并遵守现有授权，不能仅因出现“连库”就执行写操作。

## 现在怎么连库

**所有 DB 访问经 `dwcli` 走 web API**（`/api/dataagent/*`），skill 不自己连接数据库。产品对数据库只读：`dwcli` 只提供查询和预检，不提供建表、改表或写入数据的命令。

```bash
# 只读查询（SELECT/SHOW/DESCRIBE/PRAGMA/EXPLAIN）
dwcli sql run --source-id <source_id> --sql "SELECT ..."            # 返回 {ok, rows, columns, truncated, row_count, elapsed_ms, db_ref}
dwcli sql explain --source-id <source_id> --sql "SELECT ..."        # EXPLAIN 专用路径（不拼 LIMIT）

# 表/Schema 探查

dwcli databases tables --source-id <source_id>                # 表清单
#   row_count 为 null 表示「未统计」（sqlite 等无 information_schema 估算的库不做全表扫描），
#   不是「空表」——要真实行数用下一行的表详情
dwcli databases table --source-id <source_id> --table <name>  # 表详情（DDL+columns+pk+indexes+row_count 真实行数）
# schema-snapshot 是 json_body 路由，body 顶层含 source_id/tables/limit，须经 --json-file 传
dwcli databases schema-snapshot --json-file body.json       # 批量全表快照（G18），body 例：{"source_id": "<source_id>", "limit": 200}
```

> 简写兼容：`dwcli sql "<SQL>"` / `dwcli sql run "<SQL>"`（把 SQL 当位置参数）也会被自动重写为 `sql run --sql "<SQL>"`；但**推荐始终用上面 `--sql` 的正规写法**。

> 业务查询显式传 `--source-id`。先用 `dwcli datasource current` 获取当前工作空间的源清单。

### 多行/含引号 SQL 的传法

**不要用 shell 引号内联多行 SQL**：Windows 下 cmd 会把跨行参数拆散，报 `dwcli: error: unrecognized arguments`。统一走「写文件 + `--sql-file`」：

```bash
# 1) 把 SQL 写到文件（heredoc 首命令 cat 走 bash，正常执行；<<'SQL' 带引号分隔符不展开内容）
cat > query.sql <<'SQL'
SELECT *
FROM <table>
WHERE <condition>
SQL

# 2) 用 --sql-file 从文件读原文（不再经 shell 引号）；文件用绝对路径（bash cwd 可能不是写文件的目录）
dwcli sql run --source-id <source_id> \
    --sql-file /full/path/to/query.sql
```

`--sql-file` 同样适用于 `sql run`/`sql explain`（含换行/反引号的查询也推荐文件传）。单行 SQL 仍可直接 `--sql "..."`。

## 探查场景速查（被路由到本 skill 时直接用这些命令）

**不写 Python 连库代码**，全部用 `dwcli` bash 命令：

| 探查意图 | 命令 |
|---|---|
| 看库里有哪些表 | `dwcli databases tables --source-id <source_id>` |
| 看某张表结构（列/类型/PK/索引/真实行数） | `dwcli databases table --source-id <source_id> --table <name>`（返回 `row_count`；表清单里为 `null` 时用它确认是否有数据，**不要**把 null 当空表） |
| 列出所有可连数据库 | `dwcli databases list` |
| 表数据预览 | `dwcli databases preview --source-id <source_id> --table <name> --limit 10` |
| 批量全表快照（多表 schema + 预览） | `dwcli databases schema-snapshot --json-file <body.json>` |
| 任意只读 SQL（SELECT/SHOW/DESCRIBE/PRAGMA） | `dwcli sql run --source-id <source_id> --sql "..."` |
| EXPLAIN 执行计划（不拼 LIMIT） | `dwcli sql explain --source-id <source_id> --sql "..."` |

业务结果需要后续计算或报告时，用nl2sql的execute_sql.py保留完整CSV和预览。原始dwcli查询输出需缩短时，先保存完整JSON再解析预览，不截断JSON作为结果。

### 数据工作空间（必读）

**禁止手动传 workspace 参数覆盖**：bash 子进程已自动注入 `JIUWENSWARM_WORKSPACE_ID`（= 用户在界面选中的数据工作空间），dwcli 会自动读取。任何手动传 `--workspace` / `--workspace-id` 的行为都会覆盖用户选择，属于错误操作。

```bash
dwcli datasource current    # workspace_id / sources / source_count / metadata / summary
```

`sources` 按 `source_id` 标识源，并附类型、方言和库名。选择与当前问题相关的已注册源，再传给库表和 SQL 命令。
`metadata` 只含元库 type/database/dialect，不返回原始连接串或配置路径。

## 给其他 skill 的复用约定

- skill 侧**禁止** `import sqlite3` / `import pymysql` / `import db_connector` / 自建 HTTP 客户端
- 一切 DB 访问经 `dwcli` 子进程；SQL 文本处理（纯函数）用 `_dw_common/scripts/dw_sql_utils.py`
- 连接池/只读护栏/占位符适配/`_translate_sql` 等逻辑全部在服务端 `dataswarm.knowledge.engine.access.db_connector`，skill 不再碰
