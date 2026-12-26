# 基座跟进 jiuwenswarm develop 与网关扩展适配

## 元信息

| 项 | 值 |
|---|---|
| 日期 | 2026-12-16 |
| 范围 | `dataswarm/baseline.json`、`dataswarm/knowledge/service/gateway_client.py`、`dataswarm/knowledge/service/gateway_notify.py`、`dataswarm/knowledge/engine/governance/`、`dataswarm/knowledge/engine/workspace/controller.py`、`deploy/schema/ddl/dw_inspection_runs.*`、`pyproject.toml`、`uv.lock`、`tests/`；基座补丁由独立的补丁归档 MR 提交 |
| 测试基线 | 见文末「验证」 |
| Refs | 依赖 F_08（基线锁定未打 tag 的上游提交） |

## 背景

基座锁定 jiuwenswarm develop 分支的提交 `c15e47c7c`（2026-12-09）。这一版上游把 Gateway 传输层拆成独立包
`agent-gateway`：消息处理、Web 方法处理器、目录选择器都在这个包里，Web 通道提供扩展入口 `bind_web_channel`。
新基座在导入时就解析配置目录和数据目录。

## 决策

- `baseline.json` 锁定 `c15e47c7cfaade49729b83fe30caa6f261da9b03`，`ref` 为 `develop-c15e47c7c`。上游这个提交没有 tag，
  按 F_08 的规则按 commit 取基座。
- 产品在 Gateway 上的能力集中在 DataSwarm Gateway 扩展里注册，上游的 Web 处理器保持原样：
  - `path.select_file`：按数据源类型过滤文件，Windows 上按后缀过滤；
  - `config.validate_embedding`：校验向量模型配置；
  - `/internal/struct-change/notify`：知识服务推送工作空间变更。分析更新自 [F18](F_18_analysis-panel-adaptation.md) 起由知识引擎通过 SSE 分发，
    保留的工作空间通知入口使用每实例内部令牌校验（`gateway/channel_manager/web/internal_http.py`）。
- 创建或切换工作空间的请求带 `session_id` 时，引擎在后台经 Gateway 向该会话的连接推送 `workspace.changed`，
  事件名为 `chat.struct_change`（见 S_08）。页面目前还不处理这个事件。
- 巡检批次记三项会话信息：发起会话、治理助手会话、发起会话被删除的时间。修复在治理助手会话里进行；发起会话被删除后，
  批次仍可查看和修复。`dw_inspection_runs` 增加 `assistant_session_id`、`origin_session_deleted_at` 两列，接口见
  `dataswarm/knowledge/engine/governance/AGENTS.md`。
- `gateway_client.GatewayWsClient` 提供后端服务使用的 Gateway WebSocket 客户端：共享一条连接创建会话、发消息、收集回复，
  每个请求有超时，断线后按退避重连。
- 下列行为采用上游实现：
  - 子进程输出按 UTF-8 解码，失败时回退系统编码；
  - A2UI 由配置或环境变量开关，产品默认配置 `a2ui.enabled: false`；
  - 流式请求失败（含重复 request_id）统一发 `chat.error` 并结束处理状态；
  - 模型列表与保存使用 `context_window_tokens`；
  - 桌面端拖放目录被拒绝，数据源目录通过「选择目录」按钮填写。
- 产品保留：数据技能由 `dataswarm.skill_runtime.ensure_product_skills` 部署；
  `dataswarm*` 入口经 `dataswarm.boot` 启动。
- `tests/conftest.py` 在收集测试之前把 `HOME`、数据目录、配置目录指向私有临时目录，测试导入基座时不读写真实用户目录。
- 依赖跟随上游：`openjiuwen`、`agent-gateway`、`openjiuwen-e2a` 等按上游锁定版本，`uv.lock` 重新生成。
- 交付拆成两个 MR，按顺序合入：普通 MR（产品代码、测试、文档和 `baseline.json`），补丁归档 MR（只含
  `dataswarm/patch/dataswarm.patch`，在普通 MR 合入后由 `archive_delta.py` 生成）。

## 拒绝的方案

- **改用上游已有 tag `v0.2.11.beta1`**：这是从 develop 分出的发布线，与 `c15e47c7c` 相差约 1300 个文件，Gateway 扩展
  所需的接口要按发布线重新适配。
- **`baseline.json` 保持 `workswarm0.2.6`、上游改动进补丁**：补丁混入大量上游代码，评审无法区分产品改动，体积也可能
  超过托管平台的单文件限制。
- **继续在上游 Web 处理器里加产品分支**：每次跟进上游都要重新合并同一批文件；扩展入口能覆盖产品需要的方法和路由。
- **桌面端放开目录拖放**：要修改上游注入页面的拖放拦截脚本，跟进上游时冲突面大；选择目录按钮已能完成同样的输入。
- **保留产品对 A2UI 的强制关闭**：上游已提供配置开关，默认配置关闭即可满足产品要求。

## 验证

- 产品测试与交付工具测试：见普通 MR 描述中的结果与已知失败清单。
- 由 `baseline.json` 与补丁还原的基座树，与本次合并结果的基座树一致（`archive_delta.py --dry-run` 的组合校验）。
