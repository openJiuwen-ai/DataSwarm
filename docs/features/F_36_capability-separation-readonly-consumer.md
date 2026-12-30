# 企业只读消费的能力分离验证（G5 第四批）

## 元信息

| 项 | 值 |
|---|---|
| 日期 | 2026-12-25 |
| 范围 | `dataswarm/knowledge/service/v1/router.py`、`dataswarm/knowledge/service/v1/registry.py`、测试 |
| 测试基线 | `pytest tests/unit_tests/knowledge_engine/v1` 614 项通过（新增 6 项：能力分类、写接口约束、全量禁止矩阵、生产登记校验、框架写能力约束、Release 只读消费端到端） |
| Refs | 设计 `docs/企业版v2/OntoNexus/07-验收Pipeline与决策记录.md` §3 企业权限、`02-EDKE接口与执行上下文.md` §3.2/§4、`05-DataSwarm适配与语义版本消费.md` §5；spec [S17](../specs/S_17_edke-v1-api.md)；前置 [F_31](F_31_ontology-release-model.md)、[F_35](F_35_analysis-chain-release-pin.md) |

## 背景

G5 要求企业只读消费主体的授权范围只覆盖消费，直接调用隐藏的编辑、发布、导入、配置或管理 API 也在服务端被拒绝；EDKE 不能只靠 UI 隐藏入口。盘点 `/v1` 现状：

- `router._dispatch` 已在分发第 2 步按 `Operation.capability` 检查 `request.principal.allows(...)`，缺能力统一回 `403 ACCESS_DENIED`，先于工作空间解析、参数/请求体校验、Release pin 和幂等；
- 全部登记接口都声明了能力，各业务域已有「读/写/管理」分拆用例（Release 发布/导入、指标发布、术语、看板、巡检、知识、数据源、Workbench、会话等）；
- 缺口在于：生产登记加载期不检查能力是否声明（漏声明的接口会变成无保护）；会改状态的接口可以被只挂只读能力；缺少一个覆盖**全部登记接口**的企业只读消费主体矩阵。

## 决策

1. **能力分离在分发第 2 步统一强制。** 不做按域开关或按接口特判：主体 capability 列表由身份适配器给出（个人本机为 `*`，企业由后续 ExecutionGrant 决定）；缺能力一律 `403 ACCESS_DENIED`，`details.operation` 给接口 ID，后续参数校验、工作空间上下文、Release pin、幂等和业务处理都不会执行，未授权调用不触碰任何数据面。
2. **生产登记加载期 fail-closed。** `registry.load()` 导入全部业务域后检查每条接口都声明了能力，缺失直接抛 `ValueError`，服务不会带着无保护接口启动。`Router.add` 拒绝把只读能力（能力动作后缀 `read` / `metadata-read`）挂在会改状态的接口上（`side_effects=True` 或 `PUT/PATCH/DELETE`），防止新写接口误用读能力。
3. **企业只读消费主体的基线能力。** 测试助手定义 `READONLY_CONSUMER_CAPABILITIES`：全部域只读能力（`analysis:read`、`dashboard:read`、`glossary:read`、`inspection:read`、`knowledge:read`、`metrics:read`、`release:read`、`semantic:read`、`session:read`、`source:read`、`workspace:metadata-read`、`workspace:read`）加消费必需的 `session:manage`（建/关自己的会话）与 `analysis:run`（发起分析）。不含任何 `:write` / `:publish` / `:import` / `:admin`、`source:configure`、`semantic:curate`/`collect`、`settings:manage`、`working-copy:write`、`analysis:host`。能力分类必须在测试里完整覆盖，新增能力漏归类会直接失败。
4. **全量禁止矩阵代替零散列举。** `test_edke_v1_capabilities.py` 用只读消费主体遍历所有「主体不含其能力」的登记接口（覆盖全部 18 种写/管理/宿主能力），即使不带请求体、请求体不合法或带合法幂等键，也在能力检查处 403 且 `details.operation` 对应当前接口；同时核对允许的副作用接口只有 `createSession` / `closeSession`，读接口的只读能力全部保留。Release 域补充端到端：只读消费主体能读 Working Copy 与 Release 列表，但不能发布、干跑校验或导入，拒绝后元库无 Release 记录。
5. **本批只验证能力级分离，不提前实现企业身份。** `Principal` 的能力模型与 `LocalTransport(principal=...)` / 测试 `call_on(principal=...)` 是服务端强制点；ExecutionGrant 的签发、验签、过期/伪造拒绝和 Workspace/source 资源范围属于后续企业认证与授权阶段（G6/G11），HTTP 本地适配当前固定为本机全能力主体不变。

## 拒绝的方案

- **只在 UI 隐藏编辑/发布按钮。** 设计明确禁止：直接调用 API 必须同样被拒绝。
- **只靠各业务域已有用例。** 新增接口时容易漏归类或误挂读能力；全量矩阵加加载期校验把缺口变成加载/测试失败。
- **在 EDKE 里内置「只读用户」角色。** 角色到能力的映射属于企业控制面/BFF 与 ExecutionGrant，EDKE 只按主体携带的能力检查；测试基线集合只用于验证，不成为业务角色。
- **为每个接口再加回调式权限函数。** 现有声明式 capability 已足够，重复门禁会分散来源；本批只补登记约束与全量回归。

## 验证

- `pytest tests/unit_tests/knowledge_engine/v1/test_edke_v1_capabilities.py -q`：能力分类完整（32 种能力）；改状态接口不复用只读能力；只读消费主体对全部禁止接口 403 `ACCESS_DENIED` 且不进入参数/幂等/数据面；生产登记缺失能力时加载失败。
- `pytest tests/unit_tests/knowledge_engine/v1/test_edke_v1_framework.py -q`：`PATCH` / 有副作用 `POST` 挂只读能力在登记期被拒绝；原有分发顺序与缺能力用例保持通过。
- `pytest tests/unit_tests/knowledge_engine/v1/test_edke_v1_releases.py -q`：只读消费主体可读 Working Copy/Release 列表，发布、干跑校验、导入均 403 且无 Release 写入；原发布/导入能力用例保持通过。
- `pytest tests/unit_tests/knowledge_engine/v1 -q`：614 项通过（全量 v1 回归）。
- `python scripts/dataswarm/edke_contract.py --check`：[OK]。
- ruff：改动文件零告警；mypy：改动文件零新增告警。

## 已知遗留

1. **企业 ExecutionGrant 身份适配（G11）。** 验签、过期/伪造拒绝、主体/授权代次与资源范围注入 HTTP 传输；本批只验证能力分离与 Principal 注入路径。
2. **资源级授权（G6/G11）。** 当前只能按能力与工作空间拒绝；按 source / 对象范围的授权和「未授权 source」拒绝随凭据与企业身份适配落地。
3. **HTTP 本机传输默认 `*`。** 个人版本机形态保持不变；企业远程传输启用前，HTTP 层仍以本机全能力主体调用。
