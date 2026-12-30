# Release 和工作空间绑定

设计见 [S18](../../../../docs/specs/S_18_ontology-release-model.md)、[S19](../../../../docs/specs/S_19_session-pin-and-request-context.md) 与 [F45](../../../../docs/features/F_45_release-semantic-protocol-and-workspace-binding.md)。

| 模块 | 职责 |
|---|---|
| `content.py`、`protocol.py` | 采集正式行、转换可移植语义、检查物理引用覆盖、canonical 编码与 digest、重建本地读取模型。`format_version` 只用于包协议，不建第二套 API。 |
| `archive.py`、`objects.py` | `manifest.json` + `content.json` 固定条目，检查大小、路径、内容摘要、派生 ID；内容寻址存储委托 `../storage/`。 |
| `install_store.py`、`store.py` | `dw_workspace_releases` 安装、绑定联查和分页、`dw_workspace_release_state` 选择指针。 |
| `binding.py`、`binding_store.py` | 用同名源和当前已发布快照精确解析契约，保存状态、原因和本地 refs。确认的物理变化按 refs 命中所有受影响版本。 |
| `binding_jobs.py` | `../jobs.py` 逐工作空间驱动；只补做无法绑定的状态更新，不自动重绑。 |
| `service.py`、`../tasks/` | 发布、导入、导出、显式绑定、激活、清空与校验。异步导入的任务成功必须与安装、初次绑定同事务，不能吞掉 `TaskFenceLost`。 |
| `context.py`、`reader.py` | 动作级 pin 和统一行来源；只缓存不可变文档，当前数据源地址和本地绑定不进缓存。 |

## 不变量

- 语义内容不带工作空间、物理 ID、连接、快照版本、原始文档或 Verified SQL。新增资产字段同步修改投影、契约校验、目标端还原和协议测试。
- 对象先写，元库再提交。导入不移动指针；重复安装不覆盖现有 Binding。发布和手动激活只有 ready 可选。只有显式绑定才可恢复 unbound。清空不删除安装记录或迁移会话；严格模式禁用清空。
- active 表示选择，不能替代 ready。不可绑定时可查看、导出、重绑，不可消费；宿主和 fork 不得静默改用实时或其他版本。
- 绑定不连接业务库，不发起采集。时间、采样缺失和暂时不可达不是已确认的物理变化。影响传播不读取内容对象；重试也无法登记时由上层事务回滚。

## 验证

`tests/unit_tests/knowledge_engine/v1/test_{release_*,edke_v1_release*,edke_v1_sessions,edke_v1_metrics,edke_v1_semantic}.py`、`tests/unit_tests/web/test_analysis_release_pin.py`、`tests/unit_tests/dataagent/test_analysis_fork_binding.py`、`tests/unit_tests/orchestration/test_jobs.py`。改接口重导 S17，改双方言 DDL 在独立目录验证 schema 同步。
