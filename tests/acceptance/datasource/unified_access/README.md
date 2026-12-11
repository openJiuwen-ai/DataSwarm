# 统一业务读访问的本地联程验收

在仓库根目录、使用已安装项目依赖的Python执行：

```powershell
python tests/acceptance/datasource/unified_access/verify_local.py --output-dir "D:/job/plan/数据源分析与NL2SQL全覆盖/HTTP联程验收"
```

脚本创建临时runtime、元库和业务fixture，复制当前checkout的`_dw_common`及`nl2sql`技能，启动独立回环HTTP测试服务，实际运行技能脚本子进程与dwcli，并通过产品controller/service访问业务源。结束后关闭测试服务和连接，临时目录自动清理；不修改已有开发服务及用户runtime。

覆盖SQLite、CSV、JSON、Parquet、Excel、原生DuckDB的召回、字段、维值、COUNT、预检、查询及CSV；比较同SQL从分析execute入口取得的值与范围。DDL验证结构读取及仅静态生成模式。输出逐步JSON、CSV、report.json及运行技能哈希。

本验收不调用真实模型，不替代MySQL/Doris/PG/Hologres/SQL Server、NoSQL实例、对象存储和远端文件的部署验收。sampled的输入截断和预检跳过由`test_unified_business_access.py`的真实DuckDB物化加确定性Store测试覆盖。
