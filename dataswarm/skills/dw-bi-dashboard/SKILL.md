---
name: dw-bi-dashboard
description: BI 看板管理 skill——通过知识引擎的正式接口读写看板（维度 / 看板 / 卡片），支持从 dw-report 产出的 dashboard spec 直接导入固化为持久化看板。严禁直连元数据库写表，所有写入必须走 /v1/workspaces/{workspace_id}/dashboards 接口。指标定义/口径请用指标语义层（dw-metrics，/v1/workspaces/{workspace_id}/metrics）——看板侧不再有独立指标表。
allowed_tools: [bash, read_file]
---

# dw-bi-dashboard —— BI看板管理技能

> 本 skill 通过独立 `dwcli` 访问 DataSwarm API。可用 `DWAGENT_BASE` 指定地址。

## 用途
管理 BI看板的维度定义、看板和卡片。支持从 dw-report 产出直接导入看板。
指标定义/口径管理见 dw-metrics（指标语义层 V2）——卡片 SQL 引用业务表自行取数。

## 何时使用
- 用户要求将数据分析结果/报告固化为持久化看板
- 用户要求创建/编辑/删除维度、看板、卡片
- 用户在 dw-report 生成 dashboard 形状报告后，要求"保存到看板"

## ⚠️ 红线：禁止直接写库

看板数据（`dw_bi_dashboards` / `dw_bi_dimensions` / `dw_bi_dashboard_cards` 三张表；`dw_bi_metrics` 已随旧指标体系退役）**必须**通过知识引擎的 `/v1/workspaces/{workspace_id}/dashboards`、`/dimensions` 接口读写，**严禁**：

- 用 `sqlite3` 模块直接连 `~/.dataswarm/metadata.db` 写 INSERT
- 用 `pymysql` 直连 Doris bigdata 写 INSERT
- 用 `code` 工具手写 SQL 语句绕过 API

**唯一允许的写入路径**：
1. 调 `dashboard_tool.py` CLI（内部走 `dwcli dashboard`）
2. 直接调 `dwcli dashboard` 子命令

## 调用方式

### 从 dw-report 导入看板

```bash
python scripts/dashboard_tool.py import-report \
  --spec-path "~/.dataswarm/artifact/analysis/report_<ts>_spec.json" \
  [--dashboard-name "经营看板"] \
  --source-id "<source_id>"
```

注意：子命令是 `import-report`，**不要**加 `--action` 前缀。

### 选择卡片数据源

用 `dwcli datasource current` 列出当前空间的源。为含 SQL 的卡片选择 `sources` 中的 `source_id`。
导入后用 `dwcli dashboard cards --id <id>` 检查卡片绑定。

### 通过接口操作

优先用 `dwcli dashboard` 子命令（工作空间取自当前会话，写入自动带幂等键）：

```bash
dwcli dashboard dashboards                                  # 看板清单：{"items": [...], "total": N, ...}
dwcli dashboard dimensions                                  # 维度清单
dwcli dashboard dashboards-create --json-file body.json     # 新建看板，body 例：{"name": "经营看板"}
dwcli dashboard import-from-report --json-file body.json    # 从报告导入
dwcli dashboard cards --id <dash_id>                        # 看板下的卡片
dwcli dashboard render --dashboard-id <dash_id> --card-id <card_id> --json-file body.json   # 渲染一张卡片
```

直接调用 HTTP 时，地址是知识引擎的 `/v1/workspaces/<workspace_id>/dashboards...`，请求体只接受接口声明过的字段；
成功返回 `{"request_id", "trace_id", "data"}`，失败返回 `{"request_id", "trace_id", "error": {"code", "message", "retryable"}}`，按 `error.code` 分支：

```bash
# 新建看板（有副作用的 POST 必须带 Idempotency-Key；同一把键重发返回同一结果）
curl -X POST http://127.0.0.1:30003/v1/workspaces/<workspace_id>/dashboards \
  -H 'Content-Type: application/json' -H 'Idempotency-Key: <本次请求的唯一键>' \
  -d '{"name":"经营看板"}'

# 添加卡片（source_id 必须是已登记数据源的编号，sql_query 在该库执行）
curl -X POST http://127.0.0.1:30003/v1/workspaces/<workspace_id>/dashboards/<dash_id>/cards \
  -H 'Content-Type: application/json' -H 'Idempotency-Key: <本次请求的唯一键>' \
  -d '{"title":"GMV趋势","card_type":"chart","sql_query":"SELECT ...","chart_spec":{"type":"line","x":"month","y":"gmv"},"source_id":"<source_id>"}'
```

## 故障排查：dashboard_tool.py 失败时

**不要**在调用失败后改用 `sqlite3`/`pymysql` 直写库。按以下顺序排查：

1. **验证知识引擎存活**：
   ```bash
   dwcli dashboard dashboards
   # 期望: {"items": [...], "total": N, ...}；连接被拒绝 → 知识引擎没起，先启动它（restart-dev.sh）
   ```
2. **验证子命令语法**：必须是 `import-report`，不是 `--action import-report`
3. **验证 spec_path 存在且是合法 JSON**：
   ```bash
   python -c "import json; print(json.load(open('~/.dataswarm/artifact/analysis/spec_20260828.json'))['title'])"
   ```
4. **看 web 后端日志的报错**（`~/.dataswarm/logs/logs/run/jiuwen.log` 里搜 `dataagent` / `dashboard`），定位是 `import_from_report` 解析报错还是连接 Doris 失败
5. 如果是 web 后端连 Doris 失败，修 `~/.dataswarm/config/datasource.yaml`，**不要**改代码绕过

## 导入流程

1. AI agent 使用 dw-report 生成 `shape=dashboard` 报告
2. dw-report 产出 spec JSON + data JSON 到 `~/.dataswarm/artifact/analysis/`
3. AI agent 调用 `POST /v1/workspaces/{workspace_id}/dashboards:import-from-report`，传入 spec_path
4. 后端解析 spec，提取每个 section 为卡片，创建看板
5. 用户在侧栏点击"BI看板"查看固化的看板

## ⚠️ 红线：导入看板时禁止改写 SQL

`import-from-report` 接受的 spec 应当是 **dw-report 产出的原 spec**，**不是** agent 重写过的副本。重写 SQL 会引入原 spec 没有的 bug（已发生过事故：agent 为了把 `chart` 字段从 ID 引用改成内联规格，顺手给 SQL 加了 `ROW_NUMBER() OVER(PARTITION BY ...) WHERE rn=1` 子查询，但子查询 SELECT 漏了外层 `GROUP BY` 引用的列，Doris 报 `Unknown column 'xxx' in 'table list' in AGGREGATE clause`）。

### 唯一允许的 SQL 改动：加时间范围参数

看板支持按时间范围动态查询时，需要把原 SQL 的固定 `WHERE dt = '...'` 改成参数化形式（如 `WHERE dt BETWEEN ?start AND ?end`），**这是唯一允许的改写**。其他改动一律禁止：
- ❌ 加子查询（`ROW_NUMBER()`、`LATERAL VIEW` 等）
- ❌ 改聚合维度（`GROUP BY` 的列）
- ❌ 改表名 / 加 JOIN
- ❌ 改列引用（`SELECT` 的列）
- ✅ 把字面量日期换成命名参数（`?start` / `?end`）

### chart 字段格式不匹配时怎么办

dw-report 的 spec 里 `chart` 字段可能是 ID 引用（`"chart": "segment_bar"`，指向 data JSON 的 option）或内联规格（`"chart": {"type": "bar", "x": "...", "y": "..."}`）。两种格式 `import_from_report` 都能处理——**不要**为了统一格式重写 spec。如果原 spec 的 chart 是 ID 引用但找不到对应 data JSON，应当**回到 dw-report 重新产出带内联规格的 spec**，而不是 agent 自己手写一份新 spec。

### KPI 必须带 sql

spec 的 `kpis` 数组每项**必须**含 `sql` 字段，不能只有 `label` + `value`：
```json
// ❌ 错误：只有静态 value，导入后看板无法动态刷新
"kpis": [{"label": "客户总数", "value": "95,420", "unit": "人"}]

// ✅ 正确：带 sql，看板渲染时执行 SQL 取最新值
"kpis": [{"label": "客户总数", "value": "95,420", "unit": "人",
          "sql": "SELECT COUNT(DISTINCT customer_unique_id) AS v FROM dws_user_rfm_1d WHERE dt=(SELECT MAX(dt) FROM dws_user_rfm_1d)"}]
```
缺少 sql 的 KPI 会在导入时被后端拒绝（返 `sql_validation_failed`）。原因：spec 里的 value 是报表生成时的快照，看板是持久化的，应当能随时反映最新数据；只填 value 不填 sql 的 KPI 卡片会显示空白。

KPI SQL 写法规约：
- 返回单行单列，列名建议 `v` 或 `value`
- 用 `ROUND(...)` 控制小数位（GMV 2 位、比率 2 位）
- 取最新日期的快照：`WHERE dt=(SELECT MAX(dt) FROM ...)` 或子查询 `ROW_NUMBER() OVER(PARTITION BY ...) WHERE rn=1`

导入时传 `--source-id "<source_id>"`（业务库），spec 里所有 SQL 统一落这个库——留空会全部落到元数据库，渲染时空白。

### 验证清单（导入前必跑）

导入前对 spec 里每条 `sql`（含 KPI 和 section）用 `explain_sql.py` 验证一次：
```bash
python {nl2sql_skill_dir}/scripts/explain_sql.py --sql "SELECT ..."
```
任何 SQL EXPLAIN 预检失败都不要导入，回上游修 spec 而不是在导入环节打补丁。后端 `import_from_report` 也会自动跑 `EXPLAIN` 校验，失败返 `sql_validation_failed`，但这不是省去人工验证的理由——后端校验是兜底，不是常态。

## 输出
- 返回创建的看板 JSON（含 dashboard_id, cards, dashboard_url 等）
- CLI stdout 末尾会输出一行 `看板链接: /dataagent/dashboard/dashboards?dashboard_id=xxx`（应用内相对路径），agent 抓取该行路径拼成 markdown 超链接（如 `[看板](/dataagent/dashboard/dashboards?dashboard_id=xxx)`）原样贴到回复里，用户点击直达看板。**禁止**给链接拼接 `http://localhost`、主机名、端口或协议——相对路径由 Chat 前端按当前访问域名自动解析，远程部署也能正确跳转
- 错误时返回 `{error: "..."}`
