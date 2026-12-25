# 批 17：本地 API 分发、分析与知识候选验收

[verify_gates.py](verify_gates.py) 用 `KnowledgeEngineClient` + `LocalTransport` 进程内调用 `/v1` 接口，完成数据源创建、更新、目录、详情和预览，并核对跨空间访问与已退役的绑定入口被拒绝，再用 `db_connector.query` 比较五题并实际派生、持久化知识候选。

默认选择 DDL、Parquet、CSV、JSON、认证 Redis，共 15 项检查。本脚本验证进程内 API 分发，不启动网络 HTTP 或浏览器，不调用 LLM。

## 运行

从仓库根目录执行，`python` 指项目虚拟环境：

```sh
python -I tests/acceptance/datasource/batch1/make_fixture.py artifact/datasource-validation/fixture

# 文件与 DDL，执行对应的 12 项检查。
python tests/acceptance/datasource/batch17/verify_gates.py --sources ddl,parquet,csv,json

# 包含 Redis 的全部 15 项；使用已安装的二进制，不下载或安装软件。
python tests/acceptance/datasource/batch17/verify_gates.py --redis-server "<redis-server>"

# 单独检查 DDL 与 Parquet，共 6 项。
python tests/acceptance/datasource/batch17/verify_gates.py --sources ddl,parquet --output artifact/datasource-validation/batch17-ddl-parquet-result.json
```

| 参数 | 含义 |
| --- | --- |
| `--fixture-dir` | 既有 fixture 目录，默认 `artifact/datasource-validation/fixture` |
| `--sources` | 所选类型的逗号列表，默认 `ddl,parquet,csv,json,redis` |
| `--redis-server` | 显式二进制路径；省略时仅搜索 PATH 中的 `redis-server` |
| `--output` | 默认 `artifact/datasource-validation/batch17-result.json` |

不含 Redis 的组合不要求 Redis。所选类型含 Redis 而缺少二进制时，在读取 fixture、探测端口或启动服务前阻断。缺 fixture 或其他前提返回 `blocked` / 退出 `2`；检查失败退出 `1`；所选检查全部通过退出 `0`。`GATE_TOTALS` 分别输出 passed、failed、blocked、boundaries。

## 检查契约

| 范围 | 断言 |
| --- | --- |
| 独立基准 | 标准库 CSV + Decimal 核对 50,000 行、3,571 个金额空值、299 个哨兵行、唯一 ID 1..50000 和固定五题答案。 |
| 保存与绑定 | 创建/更新配置并绑定另一临时工作空间，源归属保持原空间；非 Redis 更新后 ref 改变，Redis 空密码更新保留已有密码。 |
| 目录与预览 | 用 GET 目录返回的 name 请求表清单、详情及 limit=3/offset=1 预览；覆盖完整 ref 的 URL 编码和 DDL `sales/orders` 斜杠路由。 |
| 能力与计数 | DDL 拒绝数据预览；Redis 保留未知总行数和 `has_more`，允许内部 key 列但七个业务字段必须齐全。 |
| 分析 | Parquet / CSV / JSON / Redis 分别比较五题；Redis 物化不完整则该题失败。DDL 只验建模。 |
| 知识候选 | snapshot 保留业务字段，在消费者工作空间实际派生及 SQLite 落库；校验 candidate 状态、source scope、数量与幂等。 |

## 隔离与边界

- workspace registry、元数据库和 CSV warehouse 位于专属临时目录；退出前关闭连接并删除目录，报告记录 `temporary_directory_removed`。原 fixture 只读，CSV 副本只写入临时目录。
- Redis 使用随机端口、随机密码、loopback 监听并关闭持久化；只向本批自建进程写入 50,000 个 fixture hash，不执行 FLUSH、不连接已有 Redis。结束后停止自建进程，记录 `owned_peer_stopped`，密码不输出。
- Redis 对端为单节点、无持久化的本地进程；集群、远程 TLS/ACL 和不同协议版本的兼容性需要独立测试。
- 绑定时后台派生只收集任务，避免线程越过临时目录生命周期；候选门同步执行真实 `derive_candidates` 和 store，持久化目标为临时 SQLite，不写入默认 Doris 元库。
- 不支持的可选索引/DDL 能力保留明确 snapshot 状态；采样和有限预览不代表全量。网络 HTTP、浏览器和 LLM 不在本批范围。

## 已有 PostgreSQL 实例补验

[verify_postgres_browsing.py](verify_postgres_browsing.py) 使用已有专用 PostgreSQL 实例和批 2 的 `dataswarm_batch2.fact_orders`。在临时 SQLite 保存配置，清除测试进程中的 `POSTGRES_*` 后经进程内 `/v1` 接口调用，检查元数据不触发分析查询、列结构、预览首末窗口、原表行数/金额与五题，共 9 项。

```sh
python tests/acceptance/datasource/batch17/verify_postgres_browsing.py --pg-root "<postgres-test-root>" --pg-config "<private-pg-config.json>" --output artifact/datasource-validation/postgres-browsing-result.json
```

私有 JSON 格式：

```json
{"user": "<专用验收用户名>", "password": "<专用验收密码>"}
```

- `--pg-root` 必须显式提供，包含已有 `pgsql/bin/pg_ctl.exe` 和已初始化的 `pgdata`；默认端口 `55432`，可用 `--port` 修改。
- JSON 配置优先于环境变量；不传 `--pg-config` 时必须同时提供 `POSTGRES_USER`、`POSTGRES_PASSWORD`，没有默认账号或密码。`"password":""` 表示显式空密码，缺少该键才算未配置。部分 PowerShell 版本会删除空环境值，此时使用 JSON。
- 缺根目录或凭据时，探测端口和调用 `pg_ctl` 前返回 `blocked` / `2`；不安装软件、初始化数据库或改写表。端口被其他进程占用时拒绝启动。
- 仅当专用实例原先停止时启动并负责停止；原本运行的实例保持运行。报告记录 `started_postgres`、`owned_postgres_stopped`。
- `--output` 指定本地 JSON 报告路径；省略时写入 `artifact/datasource-validation/logs/` 下的默认文件。
- 不验证密码拒绝行为；末页是 10,000 行预览窗口的末页，不能解释为整张表末页。同样不覆盖网络 HTTP、浏览器或 LLM。
