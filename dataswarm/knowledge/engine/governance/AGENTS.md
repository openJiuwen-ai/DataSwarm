# 治理巡检（dataswarm/knowledge/engine/governance/）

巡检功能的接口和结果存储：发起一次巡检，查看巡检批次和发现的问题，生成修复方案，保存巡检结果和修复记录。巡检本身由产品技能 `dw-inspection-orchestrator` 的脚本执行，修复方案由 `dw-anomaly-fixer` 的脚本生成；这个目录负责启动脚本、读取结果文件，并把结果存进元数据库。目前没有专门描述巡检的设计规约。

巡检查的对象原本是 ETL 任务。数据开发功能删除之后，巡检暂时没有可以检查的对象，代码保留。

## 模块构成

| 文件 | 职责 |
|---|---|
| `http.py` | `/api/inspection/*` 的接口。它是一组处理方法，由引擎的请求处理器使用（见 `../../service/handler_base.py` 和 `../../service/__main__.py`） |
| `inspection_service.py` | 巡检结果写入元数据库：批次、发现的问题、修复记录，以及按条件查询 |

## 接口

| 地址 | 用途 |
|---|---|
| `POST /api/inspection/runs` | 发起一次巡检 |
| `GET /api/inspection/runs`、`GET /api/inspection/runs/{run_id}` | 巡检批次的列表和详情 |
| `GET /api/inspection/findings`、`GET /api/inspection/findings/{uid}` | 查询发现的问题 |
| `POST /api/inspection/persist` | 把一次巡检的结果存进元数据库 |
| `POST /api/inspection/runs/{run_id}/bind-session` | 把一次巡检和发起它的会话关联起来 |
| `GET /api/inspection/fix/plan`、`POST /api/inspection/fix/plan` | 读取、生成修复方案 |
| `POST /api/inspection/fix/context` | 准备修复方案需要的上下文 |
| `POST /api/inspection/fix/persist` | 保存修复记录 |
| `POST /api/inspection/fix/execute` | 不提供。请求得到 403 和说明 |

## 本地铁律

1. 产品对用户的数据库只读，引擎不提供「执行修复」，`fix/execute` 返回 403。（产品决定）
2. 批次号只能由字母、数字、连字符、下划线组成；读取结果文件之前，先确认路径没有超出巡检结果目录。（安全约束）

## 当前的行为

这一节描述代码目前怎么做，不是产品层面的约束。扩展功能时可以调整；调整之后更新这一节和对应的设计规约。

- 生成修复方案是只读的，可以继续使用。
- 同一时间只能有一个巡检在运行。
- 保存巡检结果（`inspection_service.persist_run`）不向外抛出异常：存储出了问题时返回失败状态和原因，不影响巡检的主流程。
- 巡检结果先写成文件，位置是 `<数据目录>/artifact/inspection/runs/<批次号>/`，再存进元数据库的 `dw_inspection_runs`、`dw_inspection_findings`、`dw_inspection_fixes` 三张表。

## 改哪里，验证哪里

- `tests/unit_tests/orchestration/test_inspection_endpoints.py`、`test_inspection_runs.py`、`test_inspection_service.py`：接口、批次列表和结果存储。

## 文档同步

改表结构时，同步修订 `docs/specs/S_11`；提交方式见 `docs/AGENTS.md`。
