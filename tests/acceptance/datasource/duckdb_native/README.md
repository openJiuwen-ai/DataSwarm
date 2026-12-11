# DuckDB 原生文件验收

脚本生成一个临时 `.duckdb` 数据库，包含 240 行订单、三个 schema、同名表、带引号和斜杠的表名，以及依赖内部表的视图。无需预先准备实例或配置密钥。

```bash
python tests/acceptance/datasource/duckdb_native/verify_gates.py --output artifact/datasource-validation/duckdb-native-result.json
```

需要安装项目依赖和 `duckdb` 驱动。脚本使用临时工作空间、SQLite 元数据和本地 DuckDB 文件，结束后关闭连接并清理本次生成的临时目录；JSON 报告保留在 `--output` 指定位置。

| 验收项 | 检查内容 |
| --- | --- |
| 接入生命周期 | 测试连接、创建并保存数据源、绑定另一工作空间、恢复原生文件引用。 |
| 结构与预览 | 多 schema、同名表、视图、特殊表名、主键、非空约束、默认值、注释、持久 DDL 和分页预览。 |
| SQL 数据分析 | 金额汇总、区域 Top 3、月度汇总、条件计数、空值率，共五道固定 SQL，结果逐值对比独立 Python/Decimal 基准。 |
| 知识候选 | 结构快照、候选派生、持久化和重复执行的幂等性。 |
| 只读约束 | 查询入口和公共写入入口拒绝修改，业务文件 SHA-256 保持一致。 |

API 验收调用进程内 handler、controller 和 service，不覆盖网络 HTTP 传输或浏览器操作。后台任务调度被收集，实际候选派生同步执行；SQL 为预先编写，没有调用 GLM 或其他 LLM API。
