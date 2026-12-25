# 治理巡检（dataswarm/knowledge/engine/governance/）

巡检功能的接口和结果存储：发起一次巡检，查看巡检批次和发现的问题，生成修复方案，保存巡检结果和修复记录。巡检本身由产品技能 `dw-inspection-orchestrator` 的脚本执行，修复方案由 `dw-anomaly-fixer` 的脚本生成；这个目录负责启动脚本、读取结果文件，并把结果存进元数据库。目前没有专门描述巡检的设计规约。

巡检查的对象原本是 ETL 任务。数据开发功能删除之后，巡检暂时没有可以检查的对象，代码保留。

## 模块构成

| 文件 | 职责 |
|---|---|
| `inspection_api.py` | 巡检的业务实现：批次列表与发起、批次摘要/清单/维度结果、检索发现、读取与生成修复方案、修复上下文、会话绑定、持久化入口和库解析 |
| `inspection_service.py` | 巡检结果写入元数据库：批次、发现的问题、修复记录，以及按条件查询 |

## 接口

HTTP 接口在 `../../service/v1/domains/inspection.py`，负责声明参数、组装 `data` 并把引擎的错误翻译成稳定错误码；业务实现在本目录。地址都在 `/v1/workspaces/{workspace_id}` 之下：

| 地址 | 用途 |
|---|---|
| `POST .../inspection-runs` | 发起一次巡检（202，异步接受） |
| `GET .../inspection-runs`、`GET .../inspection-runs/{run_id}/summary`、`.../manifest`、`.../artifacts/{dimension}` | 巡检批次的列表、摘要、清单和维度结果 |
| `GET .../inspection-findings`、`GET .../inspection-findings/{uid}` | 查询发现的问题 |
| `POST .../inspection-results:persist` | 把一次巡检的结果存进元数据库 |
| `POST .../inspection-runs/{run_id}:bind-session` | 记下发起这次巡检的会话，用来追溯巡检来源 |
| `POST .../inspection-runs/{run_id}:assistant-session` | 记下修复这次巡检用的治理助手会话 |
| `POST .../inspection-runs/{run_id}:origin-session-deleted` | 标记发起会话已被删除 |
| `GET .../inspection-fix-plans/{run_id}`、`POST .../inspection-fix-plans` | 读取、生成修复方案 |
| `POST .../inspection-fix-plans/{run_id}:context` | 准备修复方案需要的上下文 |
| `POST .../inspection-fixes:persist` | 保存修复记录 |
| `POST .../inspection-fix-plans/{run_id}:execute` | 不提供。请求恒得到 403 `ACCESS_DENIED` |

## 本地铁律

1. 产品对用户的数据库只读，引擎不提供「执行修复」，`inspection-fix-plans/{run_id}:execute` 返回 403 `ACCESS_DENIED`。（产品决定）
2. 批次号只能由字母、数字、连字符、下划线组成；读取结果文件之前，先确认路径没有超出巡检结果目录。（安全约束）

## 当前的行为

这一节描述代码目前怎么做，不是产品层面的约束。扩展功能时可以调整；调整之后更新这一节和对应的设计规约。

- 生成修复方案是只读的，可以继续使用。
- 同一时间只能有一个巡检在运行。
- 保存巡检结果（`inspection_service.persist_run`）不向外抛出异常：存储出了问题时返回失败状态和原因，不影响巡检的主流程。
- 巡检结果先写成文件，位置是 `<数据目录>/artifact/inspection/runs/<批次号>/`，再存进元数据库的 `dw_inspection_runs`、`dw_inspection_findings`、`dw_inspection_fixes` 三张表。
- 每个批次在 `dw_inspection_runs` 里记三项会话信息：发起会话、治理助手会话（`assistant_session_id`）、发起会话被删除的时间（`origin_session_deleted_at`）。修复在治理助手会话里进行，不回到发起会话；发起会话被删除后，批次仍可查看和修复。

## 改哪里，验证哪里

- `tests/unit_tests/knowledge_engine/v1/test_edke_v1_inspection.py`、`tests/unit_tests/orchestration/test_inspection_endpoints.py`、`test_inspection_runs.py`、`test_inspection_service.py`：接口、批次列表和结果存储。
- `tests/unit_tests/orchestration/test_inspection_session_binding.py`：批次的会话绑定。

## 文档同步

改表结构时，同步修订 `docs/specs/S_11`；提交方式见 `docs/AGENTS.md`。
