# 元库 Schema（deploy/schema/）

系统表 schema 唯一真相源。规约见 `docs/specs/S_11`。

## 目录职责

- `deploy/schema/ddl/` 每张表两份：`<table>.ddl.sqlite.sql` + `<table>.ddl.mysql.sql`，**必须同时改**。当前约 50 张表 × 2 方言。
- 建表经 `ensure_system_schema` **幂等执行**；改完跑 `python scripts/dw-ops/sync_schema.py` 校验。
- 工作空间元库准备：`scripts/dw-ops/ensure_workspace_meta.py`。

## 本地铁律

1. 元库目标态是 **MySQL**（生产/演示）+ **SQLite**（本地/单测）；Doris 仅作业务库连接器，**元库 doris 方言已退役**。
2. 新代码保持方言无关，**禁用 Doris 特有语法**：`VERSION()` 恒返回 `5.7.99`（能力判定取 `@@version_comment`）；`SHOW`/`DESCRIBE`/聚合禁止追加 `LIMIT`；`information_schema` 禁止占位符参数。
3. 新增 DDL 模仿同方言已有写法。
4. 连接串只从运行时 config yaml 解析；展示去除用户名、密码和敏感 query 参数；`metadata_db_ref` 不写死。
5. 不做旧分析协议迁移或兼容；不因新 schema 需要而擅自清库/重建用户空间。

## 改哪里，验证哪里

- `python scripts/dw-ops/sync_schema.py`。
- `tests/unit_tests/` 下对应表/方言的回归；双方言 fixture 同时验证。

## 文档同步

新增/修改表或方言约束时同步修订 `docs/specs/S_11`（及依赖该表的 S05/S08/S10）；`feat` 三连提交见 `docs/AGENTS.md`。
