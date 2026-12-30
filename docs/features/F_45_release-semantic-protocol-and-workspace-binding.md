# Release 语义协议与 Workspace Binding 重构

## 元信息

| 项 | 值 |
|---|---|
| 日期 | 2026-12-30 |
| 范围 | `dataswarm/knowledge/engine/release/`、物理影响传播、Session pin、EDKE Release API、Release 前端、Release DDL |
| 测试基线 | v2 protocol/archive/binding/publish/contract/capability 相关 40 项通过；前端 `npm run build` 通过 |
| Refs | S18、S19、S05、S08、S17 |

## 背景

初版 Release 将 Workspace、物理源、Snapshot 和物理版本混入发布包与 Release 状态，导致跨环境导入需要适配原环境身份，物理变化直接修改 Release 生命周期，并使 Release 消费路径和实时消费路径分叉。

## 决策

1. Release v2 使用独立语义内容协议，`release_id` 按 canonical 内容寻址。
2. 物理引用只保留同名 source/database/table/column，导入和发布后在目标 Workspace 建立 Binding。
3. Release 内容不因物理变化失效；`ready/unbound` 属于 Workspace 本地 Binding。
4. Binding 只读取当前已发布 Snapshot，不在绑定动作中直连业务数据库、不自动触发周期采集。
5. Publish、Import、Bind、Activate 分离；无法绑定的合法 Release 仍保留，不自动激活。
6. Verified SQL 是实时运行时优化材料，不进入 Release。
7. 旧 v1 包不进入公开导入路径，不提供迁移脚本。

## 拒绝的方案

- 保留 Workspace + Release 的单一状态模型：无法表达同一 Release 在多个 Workspace 中的独立绑定。
- Release 因物理变化永久 invalid：物理发现能力受限，且污染不可变语义制品。
- 导入时自动执行物理采集：将导入任务与外部数据库连接、采集重试和租约状态耦合。
- 继续把 Verified SQL 作为 Release 内容：验证状态依赖原环境 Snapshot、方言和授权，不能跨环境继承。
- 使用模糊的 AI 表列映射：首版以同名 source/table/column 为明确前提，避免不可审计的自动绑定。

## 验证

- v2 canonical digest、Release ID、旧本地物理 ID 拒绝。
- v2 ZIP 往返、Workspace 安装幂等、Binding ready/unbound、Session pin、重新绑定。
- 物理事件命中 Binding refs，不修改 Release 内容。
- 公开 Publish 使用 v2 协议，Binding ready 才激活。
- 前端无法绑定状态、原因展示和重新绑定按钮。
- 实时与 Release 共用指标服务，三指标依赖、已确认映射、SQL、参数与真实 SQLite 结果对照；旧包负例通过上传和 finalize 检查。
- 已选但无法绑定、重复安装不恢复、显式绑定后原会话恢复、跨工作空间导出/导入、工作台领域视图固定、任务租约丢失和负向重试。

## 收尾与边界

- 已移除旧台账 DDL、旧导入发布实现和独立的指标查询编译分支。历史工作空间不执行迁移或清库；内容版本号不改变 EDKE 的 `/v1` 命名空间。
- 绑定校验不主动连接业务源。对外部 DDL 的感知仍依赖采集或明确的源生命周期事件；未确认缺失不推断删除。Schema 向量是纯物理索引，术语向量仍隔离。Neo4j 的 Release 图拓展不在本次范围。
