---
name: ds-auto-explore
description: 数据科学·自主模型探索。当用户说"自主探索模型/自动迭代/自动调优/跑到收敛/让它自己试"
  时使用。在已生成数据集之上按「假设 → 试验 → 裁决」闭环自主迭代：服务端负责采样、展开、
  训练、裁决、预算与归档，Agent 只负责读上下文包、写假设与增量改动。
version: 0.3.0
tags: [data-science, ml, automl, exploration]
allowed_tools: [bash, read_file]
---

## dwcli 完整调用形式（先读——本文所有 `dwcli ...` 均为简写）

> **禁止直接执行裸 `dwcli`：它不在 PATH，会 `command not found`（127）失败，
> 然后被迫花多轮摸索正确调用方式（实测浪费 4-6 步）。**
> 本文所有 `dwcli <子命令>` 一律先展开为下面的完整形式再执行：

```bash
SKILLS="${JIUWENSWARM_DATA_DIR:-$HOME/.dataswarm}/agent/workspace/skills"
PY="$(python "$SKILLS/_ds_common/scripts/resolve_python.py")"
"$PY" -m jiuwenswarm.cli.dwcli <子命令>
```

# ds-auto-explore · 自主模型探索

用户给一个数据集和一句目标，Agent 与探索引擎配合把它迭代到收敛。分工是硬边界：

- **服务端（`ml/explore.py` + `dwcli ml explore-*`）**：抽样选臂、展开增量、提交训练、
  打分裁决、预算与停滞判定、写台账与报告。**不含任何大模型调用**。
- **Agent（本技能）**：读上下文包 → 写假设与增量改动 → 调 `explore-step`。**不写任何指标**。

本技能有两种**候选面（surface）**：`package`（默认，training_spec + delta 增量）与
`opencode`（代码树 + code_patch 补丁，沙箱执行——见下文「opencode 代码探索模式」）。

## 调用约定（先读）

```bash
SKILLS="${JIUWENSWARM_DATA_DIR:-$HOME/.dataswarm}/agent/workspace/skills"
PY="$(python "$SKILLS/_ds_common/scripts/resolve_python.py")"
"$PY" -m jiuwenswarm.cli.dwcli ml <subcommand>
```

裸 `dwcli` 不在 PATH、裸 `python` 没有三方包——**不要**再花轮次试探或搜索实现代码。
多行脚本写成临时 `.py` 文件执行，不要用 `python -c`。详见 `_ds_common`。
多 workspace 环境（服务端报 `workspace_id is required`）下，**所有** dwcli 命令显式带
`--workspace-id <workspace_id>`（工作区 id 从建会话参数或报错提示取）——单 workspace
环境可省，带上亦无害。

## 与 ds-auto-train 的分工

| 场景 | 用哪个 |
| --- | --- |
| 给定 training_spec（换框架 / 换算法 / 多候选对比） | `ds-auto-train` |
| 不给具体 spec，让它自己决定每轮改什么、跑到收敛 | 本技能 |

**状态与裁决词以服务端枚举为准**：`StudyStatus` / `TrialVerdict` / `EventKind` /
`RoundStatus` 定义在 `ml/core/types.py`；下文出现的 `running` / `finished` /
`protected` / `branched` 等只是行为说明，不复制枚举定义，取值一律以服务端返回为准。

## 第 0 步：复用检查（只查一次）

```bash
dwcli ml env-check                                 # 可用框架与依赖
dwcli ml dataset-plan --name <fs> --version <v>    # 数据集画像 + 建议框架
```

数据集已存在且切分合适 → 直接作为 `dataset` 建立会话，不回 `ds-data-prep`。
只有特征 / 样本 / 切分本身要改时才回上游（那是 `ds-data-prep` 的活）。

## 第 1 步：建会话

```bash
dwcli ml explore-create --json-file study.json
```

```json
{
  "name": "criteo_x1_ctr 自主探索",
  "dataset": {"name": "criteo_x1_ctr", "version": "v1"},
  "strategy": "dual_channel",
  "primary_metric": "auc",
  "metrics": ["auc", "ks"],
  "direction": "max",
  "guardrails": {"secondary_metrics": ["ks"], "secondary_drop_max": 0.05},
  "budget": {"max_rounds": 8, "max_trials": 32, "max_minutes": 120, "patience": 3},
  "baseline_value": 0.7882
}
```

- `base_spec` 可省略：服务端按 `dataset-plan` 的建议自动拼一份最小可用基座方案。
  要换起点（例如从某个历史任务的 spec 复制）时再显式传。
- **remote torch 探索**：与 local 一样支持模型结构 / 实验参数 / 目标口径自动探索。
  建会话时显式声明 `framework` 与 `backend`，服务端会按 `torch + ssh` 生成基座方案，
  并把 `backend` 持久化进 `base_spec`，后续每个 trial 都自动复用同一训练机：

```json
{
  "name": "criteo_x1_ctr remote 自主探索",
  "dataset": {"name": "criteo_x1_ctr", "version": "v1"},
  "framework": "torch",
  "backend": {
    "provider": "ssh",
    "host": "xxx",
    "user": "ssh-user",
    "port": 22
  },
  "strategy": "dual_channel",
  "primary_metric": "auc",
  "direction": "max",
  "budget": {"max_rounds": 8, "max_trials": 32, "max_minutes": 120, "patience": 3}
}
```

  `host/user/password/port` 也可省略（从 `train_backend.yaml` 或 `DS_REMOTE_*` 读取），
  但至少要有 host；否则建会话会直接 400，不会等到 SSH 连接时再失败。
  建会话前先 `dwcli ml remote-check` 做远端前置体检；数据集上传 / 远端 worker 启动 /
  ONNX 回收由服务端完成，不需要在提案里写路径。
- **`experience.advance_mode` 推进模式（委员会 opt-in，design 11 附录 C）**：用户在建会话时提到
  「委员会 / Planner / Critic / Coder / 多代理评审」→ payload 必须显式带
  `"experience": {"advance_mode": "committee"}`（**仅 strategy=dual_channel 支持**；可带
  三旋钮 `topk_arms` / `n_proposal` / `critic_threshold`）。**不传就是 classic——
  单靠会话名字或聊天语境里的「委员会」字样不生效**（实测教训：名字含「委员会」但
  advance_mode=None，整场探索从未派过子代理）。classic 会话想中途切换：先把
  `{"advance_mode":"committee"}` 落盘为 `settings.json`，再
  `dwcli ml explore-settings --id <study_id> --json-file settings.json`（`--json-file`
  只接受文件路径或 `-`（stdin），不能内联 JSON）。
- **方向子集（arms 过滤，opt-in）**：用户限定只探索某些方向（如「只探索
  architecture / scaling / objective / interaction」）→ payload 必须显式带
  `"arms": ["architecture", "scaling", "objective", "interaction"]`——服务端的
  臂账本、空间与上下文信号全部收窄到该子集；**不传就是全量 15 臂**（实测教训：
  用户指明 4 方向但没传 arms，方向选择仍可能落到子集外）。「每轮从 N 个方向里
  选 K 个」→ `"experience": {"topk_arms": K}`（agent 每轮从 `experience.arm_ledger` 自选
  K 个方向，服务端只发账本）。
- `strategy` 三选一（三路共用同一引擎、同一台账，差别只在选臂、出提案、起点）：
  - `dual_channel`（默认）：服务端给臂账本（`experience.arm_ledger` 的 α/β 后验、
    校准与冷却），agent 按账本自选方向（连续无提升的臂冷却降权），每轮从
    **当前最优**出发（warm start）。
  - `random`：均匀选臂 + 空间内随机取值，同预算下的随机检索对照。
  - `llm_free`：**对照路**，服务端不提供台账与当前最优，每轮从基座方案冷启动（不做 warm start）；
    提案必须由你显式给出——这是「无记忆、只会给教科书方案」的对照组。
- **`experience` 模块开关**（仅 `dual_channel` 有效，默认 `true`）：建会话时传
  `"experience": {"enabled": true}` 开启经验图谱（E-Graph）图搜索，`enabled=false` 关闭后退化为
  「臂账本 + 空间内取值」的 P0 行为（不建图、不反传、不回填）。对照演示或
  只想跑预算对照、不要图开销时显式关掉。`random` / `llm_free` 本就不走 E-Graph，不用传。
- `baseline_value` 是探索基线 `goal.baseline_value`，对应已有基线成绩，写进报告便于对比；不知道就不填。
  **带基线继续（如从上一场冠军成绩接着探索）要向用户讲清预期**：每个 trial 都必须超过
  `baseline + min_delta` 才采纳（平手不采纳）——从冠军继续时参数空间往往已到顶，默认
  `min_delta=0.0005` 下大概率全程零采纳。应对：建会话时把 `min_delta` 调小（0.0001~0.0002）
  或改 `compare_mode: "ancestor"`，并明确告诉用户该场景的采纳预期。
- `metrics` 可选：按优先级排列的指标清单（第一项必须与 `primary_metric` 一致）。服务端按字典序裁决：
  高优先级指标的差距在提升阈值内视为平手，再比下一项；全部平手不采纳。单指标场景不填即可。
- 记下返回的 `study_id`，后续每轮都用它。
- **会话以 `draft` 态创建**（草稿预填，design 07 §2）：确认前 `explore-step` 直接 409。
  回显草稿给用户（目标 / 预算 / 策略 / 基座方案 / 选父下降模式 broad 或 q_first），用户确认后激活：

```bash
dwcli ml explore-confirm --id <study_id>     # draft → running，激活后才允许推进
```

  未确认前不进循环；用户改主意就重建会话（`explore-create`）再确认。
- **调度模式（design 07 §3）**：默认 `oneshot`（点一次「推进到收敛」= Agent 跑到 convergence() 非空才停）。
  要周期推进（如每小时跑一次完整探索）设 cron——复用编排引擎 cron（`dw_tasks.schedule_type=cron`
  + `status=published`，调度器每 10 秒轮询 fire 一次 `ml_explore_step` executor 驱动 Agent 跑
  一次完整探索到收敛），不另建调度器：

  ```bash
  dwcli ml explore-schedule --id <study_id> --json-file sched.json   # {"schedule_mode":"cron","cron_expr":"0 * * * *"}
  dwcli ml explore-schedule --id <study_id> --json-file sched.json   # {"schedule_mode":"oneshot"} 切回一次性
  ```

  cron 须会话已确认（running）；上一轮未收敛就到下个 tick 时 executor 跳过本次（`_explore_round_inflight`
  去重）；会话停止 / 收敛后应切回 oneshot 取消周期。

## 第 2 步：推进（读 → 想 → 写 → 收敛判定）

**平台 / 外部驱动守卫（硬规则）**：先看 `explore-context` 的 `surface` 与
`execution_mode`。若 `surface=external` 或 `execution_mode=client_driven`，
**不要调用 `explore-step`**——本会话由平台 skill 通过 `advance-gate` +
`trials/{id}/events` 驱动，服务端不执行本地训练。核心技能只负责出提案 / 报告，
或直接告知用户「本会话由平台驱动，请按平台流程推进」。误调 `explore-step` 只会白烧轮次。

**推进模式路由（opt-in，design 11 附录 C）**：推进前先确认模式——读上下文
`study.advance_mode`（或 `explore-get` 的 `experience_config.advance_mode`）：

- `committee`（前端选择「委员会」模式），或用户本轮**明确要求**"用 ds-explore-round /
  用委员会推进" → **每一轮委托 `ds-explore-round` 执行**（该轮跑完拿回 converged，
  再由本技能决定是否继续下一轮）；
- 其余情况（缺省 / `classic`）→ 按本文原有流程推进，**不加载**委员会技能。

「推进」= 跑到收敛。oneshot 点一次推进、cron 每 tick 都意味着 Agent 持续读 context → 写
proposals → 调 explore-step → round-wait 拿终态 → 看 converged，**未收敛就继续下一轮**，
直到 `convergence()` 返回非空（patience 耗尽 / 预算用尽 / 图停滞）才停。**每轮写 2~4 条提案**
（对齐单轮容量 round_size=4），尽量覆盖不同 lever——实测单提案轮探索广度不足，是「新版本
效果变差」体感的来源之一。**父节点纪律**：提案的 `parent_trial_id` =
`experience.round_plan.parent_trial_id`（服务端 UCT 采样、一轮一父，同轮所有方向共享同一父）
——方向可以裁量换（须在 `experience.arm_ledger[].arm` 集合内），**父节点不可自行换**（实测教训：
服务端采到 exp2、agent 以「layer1 分数最高」为由把提案改挂 exp1，破坏 E-Graph 路径信用
记账；跨臂组合改进由 agent 选定的 arm + `round_plan` 父节点配对表达，不需要换父）。**不要**在
rounds_without_accept < patience 时自主停下判断「轻臂到天花板、重臂代价大需人工决策」——
要么继续跑轻臂直到 patience 耗尽自然收敛，要么自主提重臂提案（带 `confirm_upstream: true`）
继续。中途停问用户 = 未完成推进任务，会话会卡在 running 靠 reset_stale 兜底。

```bash
dwcli ml explore-context --id <study_id>     # 读：当前最优 / 臂统计 / 近期台账 / experience.round_plan + arm_ledger / directives
```

- **方向自选（design 13 §6.1，classic 与委员会同一规矩）**：`experience.arm_ledger` 是
  各臂成功率纯账本，**服务端不再发方向菜单**——你按三项输入（账本成功率与冷却、
  `experience.round_plan.parent_trial_id` 父节点信息、知识库/经验）从
  `experience.arm_ledger[].arm` 集合内选本轮方向（委员会轮选 topk_arms 个），tie-break：untouched 优先 →
  posterior_mean 高 → cooled 降权 → 覆盖不同 lever。**父节点纪律**：提案
  `parent_trial_id` = `experience.round_plan.parent_trial_id`（服务端 UCT 采样、一轮
  一父），方向可裁量、**父节点不可换**（实测教训：服务端采到 exp2、agent 以
  「layer1 分数最高」为由改挂 exp1，破坏路径信用记账）。

- **用户指令（directives，design 07 §4）**：上下文包里的 `directives` 是外部注入的方向提示，
  `scope=round` 仅本轮 / `scope=persistent` 持续到撤销。读到后作为高参考优先级写进
  hypothesis 依据——它是文本通道（复用 borrowed_from 纪律），不覆盖台账与标量裁决。
  其中 `injected_by: "auto_stall"` 的是**服务端自动注入的平台期反平庸指令**（图停滞时
  现算、不落库），不是用户手动注入的——执行规则见守则「平台期三级改动纪律」。
  注入 / 撤销：

  ```bash
  dwcli ml explore-directive-add --id <study_id> --json-file dir.json   # {"scope":"persistent","directive_text":"优先试 DCN-V2 交叉项"}
  dwcli ml explore-directive-list --id <study_id>                      # 列出该会话指令（含已撤销）
  dwcli ml explore-directive-revoke --id <study_id> --did <directive_id>
  ```

- **经验记忆（Journal，设计 05 §4.10）**：上下文包里的 `hot_cache` 是固定 token 预算的热缓存
  （当前最优 / 最近成功方向 / avoid 指令 / 验证趋势 + EXPERIENCE.md 头段），`memory.stage`
  给当前阶段（cold_start / debug / stall / explore）与建议检索词 `memory.recall_queries`。
  纪律：热缓存与检索命中只影响 hypothesis 措辞，不更新后验、不搬数值进裁决。
  阶段用法：debug（近两轮全败）→ 上下文已默认带 `memory.error_hits`（引擎以
  最近失败 verdict_reason 为 query 代跑的错误相似先例，≤2 条）与
  `memory.fault_library`（同画像高频故障 + 自救先例）——修复方案生成**前**先
  过这两样（将 `explore-recall` 错误特征检索作为 Debug 第一跳），
  仍要更深命中再按 `recall_queries` 主动调 `explore-recall`；cold_start → 用
  goal / 数据集关键词检索旧会话基线经验（或读 `coldstart` 知识库，见推进段）；
  explore / stall → 上下文已自动带 `memory.plan_hits`（以上一轮 hypothesis 为
  查询、经证据强度精排 + token 预算截断的跨会话同类经验 slate，默认 ≤3 条；
  `memory.slate_reason` 说明入选与裁剪），写下一轮 hypothesis 前先读；要更深
  命中用 `recall_queries[0]` 调 `explore-recall`。
  **借鉴留痕（borrowed_from 回填纪律）**：上述任一通道（plan_hits / error_hits /
  fault_library / 主动 explore-recall）的命中被你实际采纳进方案（思路、结构、
  修复手法任一层面），对应提案**必带** `borrowed_from: {"source_study_id": "...",
  "trial_id": "...", "query": "..."}`（trial_id 填命中条目里的来源 trial；多条
  采纳就记主要一条）。没采纳任何命中就不填——留痕是「真的借了」的记录，不是
  检索发生的记录。
  经验文档（EXPERIENCE.md，全局跨会话共享，人工可编辑）读 / 写：

  ```bash
  dwcli ml explore-memory --id <study_id>          # 阶段 + 热缓存预览 + 经验文档全文 + 质量门/审计
  dwcli ml explore-memory-update --id <study_id> --json-file exp.json   # {"experience_text":"...","reason":"..."} 整体写回（reason 可选，Agent 编辑带原因）
  dwcli ml explore-memory-stats --id <study_id>    # 检索质量观测（命中率/采纳转化/token 用量/经验四因子）
  dwcli ml explore-candidate-list --id <study_id> [--status queued]  # 候选队列（快环 promoted 入队，慢环 validated/rejected 回写）
  dwcli ml explore-memory-feedback --id <study_id> --json-file fb.json   # {"trial_id":"...","effective":true,"note":"..."} 经验反馈（stale 恢复通道）
  dwcli ml explore-memory-audit --id <study_id> [--limit 20]       # 审计链（写回/规则刷新/反馈留痕）
  dwcli ml explore-memory-rules-dryrun --id <study_id>   # 规则段 dry-run（新段 vs 现段 + 台账回放 lift）
  ```

  Journal 治理（P1.2/P2.1）：经验条目三档状态（verified 加权 / candidate 基准 /
  stale 降权，只降权不删除）；检索命中的经验若与实际效果不符，用
  `explore-memory-feedback` 反馈（有效反馈即时拉回 stale），命中行反馈是质量门的
  人工恢复通道。EXPERIENCE.md 中「可执行规则」标记段由结算钩子自动重写，
  人工编辑只动标记段外的段落。
思考三件事，然后提交本轮提案：

1. **哪条臂最值得再压**？——看 `experience.arm_ledger`：`posterior_mean` 高 = 历史成功多，
   `cooled` = 长时间无提升，`last_tried_round` 提示覆盖信号；方向由你自选（服务端只给账本）。
2. **基于哪条父方案改、改什么**？——`experience.round_plan` 给本轮父节点与算子：
   `parent_trial_id` / `parent_summary`（父方案指标 / 假设 / delta 摘要）/ `experience_operator`；
   `arm_ledger[].hints` 给该方向优化点清单。据此写 `delta`：相对**父方案 spec**
   的增量合并补丁（见下）。
3. **为什么**？——写 `hypothesis`，一句话说清语义假设。改动复杂时先在推理过程里把
   「问题在哪、几条可行路线、各自代价」自由过一遍，再精炼成 hypothesis（一句话文本或
   结构化计划 JSON）——先急着填 what 字段会过早锚定思路。

```bash
dwcli ml explore-step --id <study_id> --json-file step_r<round_no>.json
```

- **提案文件每轮独立命名**（`step_r1.json` / `step_r2.json`…，round_no 取 context 的
  `counters.round_no` 加一）：不要每轮覆盖同一个 `step.json`——覆盖已存在文件会触发
  write_file 的先读后写保护（先拦一次、再读一次，白耗两步），新会话里必触发；独立
  文件名顺带留每轮提案的审计痕迹。临时 JSON 一律写在当前 work 目录下。

```json
{
  "proposals": [
    {"arm": "train", "parent_trial_id": "trial_0003", "experience_operator": "improve",
     "hypothesis": "父方案 lr 偏大收敛震荡，降到 0.001 换更稳的收敛",
     "delta": {"optimizer": {"params": {"lr": 0.001}}}, "cost": "light",
     "proposal_delta": {"模型": {"训练与优化": {"学习率": 0.001}}}},
    {"arm": "feature", "parent_trial_id": "trial_0005", "experience_operator": "improve",
     "hypothesis": "在结构路线的最好方案上补 C1 精确映射，消除哈希冲突",
     "delta": {"feature_set_patch": {"features": [{"name": "C1", "transform": {"method": "feature_map"}}]}},
     "cost": "heavy", "confirm_upstream": true}
  ]
}
```

- `proposals` **必填**（§4.3 两段式）：服务端不代劳生成提案，由你（Planner）按
  `experience.arm_ledger` 选方向、按 `experience.round_plan` 取父，结合臂后验写假设与增量。`llm_free` 同样必填——那一路上服务端不提供台账与当前最优，
  提案就是你的活。一轮只调一次 `explore-step`（拆成多次单候选提交会让台账碎掉、路由失效）。
- **`proposal_delta`（方案语义层差异，可选）**：域语义模板中文键路径的嵌套子树，
  只写与父方案不同的部分，服务端机械合并出子节点 proposal.yaml（不重写全量；含代码
  改动连带影响的语义层键）。删段用 `{"__remove__": true}`；顶层段落限**当前域模板**
  顶层段名（模板按 `task_definition.domain` 路由，缺省 recsys；
  `_` 前缀协议键不入白名单）。不写该键 = 父方案语义层原样继承。
  draft 冷启动轮改写全量（package / opencode 两面通用）：`proposal_delta: "BASELINE"` +
  `proposal_yaml`（模板填充；必填段以模板内 `_模板声明.必填段` 为准——四段公约数：
  数据 / 模型 / 损失函数与目标 / 训练与优化，均为顶层段，服务端校验缺段拒收）。
  两个约束别混：必填段是 BASELINE 全量的检查路径；顶层段名白名单是增量 delta 的键域。
- **域问询（`domain_pending`）**：`explore-context` 返回 `domain_pending` 块时（任务域
  无法唯一判定——如表格分类与推荐/CTR 双域兼容），draft 轮 `round_plan` 不带 `template_path`、
  冷启动 KB 不注入。先按块内 `question` 问用户（候选域见 `candidates`）；拿到答案后
  从块内 `template_paths` 取对应模板照常填空，且**本轮提交体顶层加 `domain` 字段**
  写回（合法值见 `available_domains`）；用户不清楚 → 默认按表格任务（output 已知
  regression 选 `tabular_regression`，否则 `tabular_classification`）。不要臆测
  跳过——不写回则后续轮次仍无模板与冷启动经验。
- **恒异步返回（202 + round_id）**：`explore-step` 恒返回 **202 + `round_id`**——整轮在
  服务端后台跑（同轮试验并行、数据集只上传一次、写 `dw_ml_explore_rounds` 记录），HTTP 不
  阻塞，消除 `bash` 工具 5 分钟超时杀进程风险。接一条命令等终态：

  ```bash
  dwcli ml round-wait --id <study_id> --round-id <round_id> --timeout 1800   # 阻塞到 finished/failed
  ```

  终态后 `results` 字段即本轮完整载荷；`failed` 时 `error` 有原因，重新 `explore-step`
  即可重提。`round-wait` 是服务端阻塞等待（不消耗上下文），`--timeout` 上限 1800s=30 分钟。
  若 `round-wait` 被 `bash` 工具 5 分钟超时杀掉（单轮训练超过 5 分钟），轮次记录仍在服务端——
  直接再调一次 `round-wait` 或 `round-status` 查状态即可，不会丢。判断单轮时长与预算：
  读 `explore-context` 的 `budget_constraints`（`remaining_minutes` / `max_minutes` /
  `max_rounds` / `max_trials`）与 `budget_summary`（`remaining_minutes` / `round_no` /
  `trial_count` / `converged`）；剩余墙钟开不起一轮时不要启轮，改提装得下的降级步
  （`fallback_step`）。**`budget_constraints` 缺省时停止并回报，不用 `dataset.size`
  估算回退**。平台 / external 模式下 `dataset` 是逻辑引用，不代表本地可读目录。
  **不要**自己 sleep 轮询任务状态、**绝对不要**用
  `nohup` / 后台 `&` / 起子进程等 bash 旁路跑训练——那绕过了轮次收口，台账与图状态会错乱。
- **经验图谱（E-Graph）主链路（`dual_channel` 且 `experience.enabled=true` 才走，§4.3 全局图）**：
  `explore-context` 的 `experience` 段只含 `enabled` / `round_plan` / `arm_ledger` /
  `parent_plan`（委员会另带 `committee`）。**服务端不发方向菜单**——`round_plan`
  只给本轮算子与父节点：`parent_trial_id` / `parent_summary`（父方案精简摘要：指标 /
  假设 / delta）/ `experience_operator`；draft 冷启动轮另带 `template_path`——域语义模板绝对
  路径（按 `task_definition.domain` 判定域路由；必填段见模板 `_模板声明`），填空缺出
  proposal_yaml 全量。`arm_ledger` 是各臂纯账本（`arm` / `alpha` / `beta` /
  `posterior_mean` / `calibration` / `cooled` / `gated` / `last_tried_round` /
  `last_improve_round` / `hints`），你按账本成功率、冷却与覆盖信号，结合
  `round_plan.parent_trial_id` 与知识库自选本轮方向（tie-break 见 ds-explore-round）。
  **提案必须基于父节点**（硬约束，服务端校验）：非冷启动轮每条 proposal 必须带
  `parent_trial_id`（取 `round_plan.parent_trial_id`，缺失或不在图上直接 400）——你是
  在「某条已有方案 + 某个优化方向」上出改进，不是凭空发挥。`arm_ledger[].hints`
  告诉你这个方向能改哪几类东西，`round_plan.parent_summary` 告诉你父方案改了什么、
  成绩如何；`experience.parent_plan`（若渲染）是各父节点的**全量方案**（`proposal_yaml` 全文 +
  `resolved_config` 全量执行配置）——写 `proposal_delta` 的基底，不下发 delta（delta 只是
  节点上与父的 diff 记录），父未登记方案层时该段缺省、delta 落在空基底上。父节点与 arm
  独立配对、跨臂合法（如「在结构路线上补特征」= feature 臂 + structure 父）。回填字段：
  `parent_trial_id` / `experience_operator`（`draft` 冷启动 / `improve` 常态改进 /
  `debug` 修训练崩溃 / `review` 复核异常高指标 / `constraint` 修 E8 护栏违例 /
  `evolution` 停滞换向 / `fusion` 跨臂融合 / `aggregation` 跨分支聚合）/
  `edge_type`（默认 `primary`）。
  冷启动轮（台账为空）parent 可空，自由发挥；每条 draft 提案各带一份独立的
  `proposal_delta: "BASELINE"` + `proposal_yaml` 全量（各 trial 独立落 proposal.yaml）。
- **fusion 轮把多个源组合成一条提案**：`experience_operator` 为 `fusion` 时，`round_plan`
  额外带 `source_ids`（各互补臂 best 节点）与 `source_summaries`（每个源改了什么、
  成绩如何）。你要把多个源的**关键改动合并进同一条 delta**（例如结构源的 `graph` 改动 +
  特征源的 `features` 增列），并在 proposal 里原样回填 `source_ids` 与
  `edge_type: "fusion"`（服务端校验每个 source 必须在图上，融合结果会把信用反传给全部
  来源分支）。融合不是逐条试——单轮把组合方案一次给出，父锚点 `parent_trial_id` 照抄
  `round_plan.parent_trial_id`。
- **aggregation 轮把各分支路线精华合成一条新根提案**：`experience_operator` 为 `aggregation`
  （全局连续多试验无提升才触发，比 fusion 更晚更重）时，`round_plan` 带 `source_ids`
  （各分支 top 路线的最优代表——每臂 best 节点及其链上已验证的改进祖先）与
  `source_summaries`。消费方式与 fusion 同：把多个源的**已验证改动组合成一条新方案**，
  proposal 原样回填 `source_ids` 与 `edge_type: "aggregation"`（同样校验 source 在
  图上、信用多源反传），父锚点 `parent_trial_id` 照抄
  `round_plan.parent_trial_id`。与 fusion 的区别只在来源形态——fusion 合并互补臂单点、
  aggregation 合并整条路线的精华。
- **停滞分支的参考候选（reference_ids）**：本分支连续多个试验无方向性提升时，
  `round_plan` 会带 `reference_ids` 与 `reference_summaries`——引擎推给你看的参考节点
  （本分支祖先 + 全局其他分支的已验证最优）。**只借鉴方法**（思路 / 组件选择 /
  修复手法），**不复制**其数据口径、代码路径或超参数；proposal 原样回填
  `reference_ids`（留痕供前端画参考虚线）；若其中某条经验真的被你采纳进了假设，
  按借鉴纪律另记 `borrowed_from`——「被推过」和「真采纳」是两回事。
- **plan→code 双产物契约（所有模式统一）**：每条提案两半缺一不可——**plan 产物**
  （方案文档，随提案落 proposal.yaml 留档，不进训练）：冷启动轮带 `proposal_yaml`
  全量（按域模板填空）+ `proposal_delta: "BASELINE"`，改进轮带 `proposal_delta`
  （相对父方案的语义差异）；**code 产物**（进训练的执行产物，三选一）：纯配置写
  `config`（**全量执行配置文档**，服务端展开为 config.yaml 并机械反推血缘 delta，
  不要手写 delta），存量兼容写 `delta`（增量合并补丁，无改动写 `"delta": {}`），
  改码写 `code_patch`。缺 code 产物或缺 plan 产物都会在建 trial 前 400——
  `proposal_yaml` / `proposal_delta` 不能替代执行产物，反之亦然。
- `config` / `delta` 的落点以 `explore-context` 的 `package.config_reader` 为准（服务端
  按落点对账，不可达即拒收）：绑定算法包一律改 `{"<config_reader>": {...}}`（缺省
  `params`）；未绑定时 tabular 改 `candidates[].params`、torch 改 `model` / `loss` /
  `optimizer`，顶层 `params` 内置训练器不读。`config` 其余字段从底本（当前 spec /
  父节点 `resolved_config`）原样照抄，数据集口径由服务端对齐会话，`framework` 须与
  会话基底一致（不一致 400）。`delta` 合并语义：dict 逐层合并；元素为 dict 的列表按
  `name` 合并（torch 的 `model.graph`、特征集的 `features`），没有 `name` 时按下标
  合并（tabular 的 `candidates`）——所以 `{"candidates":[{"params":{"num_leaves":63}}]}`
  只改叶数、不动 `algorithm`。返回体里能看到展开后的完整 spec。
- `arm` 十五条语义臂（每条在 context 的 `experience.arm_ledger[]` 里带 `hints` 优化点清单）：
  `feature`（特征工程，重）/ `embedding`（嵌入表示）/ `interaction`（特征交叉）/
  `architecture`（网络结构）/ `train`（训练调度）/ `optimizer`（优化器）/
  `objective`（目标与损失）/ `data`（数据口径，重）/ `recall`（召回与匹配，重）/
  `scaling`（容量扩展，中）/ `inference`（推理与部署效率，中）/
  `assessment`（评估与迭代闭环，中）/ `strategy`（系统与策略层，中）/
  `jump`（范式跳变，重，停滞才放开）/ `evaluation`（评估口径，特殊臂）。
  常规候选方向为除 `jump`/`evaluation` 外的 13 条。
- `evaluation` 是评估口径臂：提案不参与训练，服务端自动开一个**口径分支会话**
  （继承台账与空间、换评估口径重新跑），本试验登记为 `branched`。口径变更只能由你
  手写提案触发（服务端自动采样不出 `evaluation` 提案——换指标 = 换问题，是语义决策）；
  分支结论回主会话前先人工确认口径是否合理；一次只开一个分支，不要并行开多个。
- **结构大改（jump）有保护窗口**：`jump` 臂（换骨干 / 换范式）与带 `"jump": true` 的
  取值项（如 `dcn_v2.cross=2`）首试不达标不立即判负，登记 `protected`，服务端自动补
  2 轮 lr 减半微调后统一裁决。看到 `protected` 不要立即换方向重提，等窗口结束的翻案结果。
  `jump` 臂常规轮 `gated=true`（账本可见但不可选），全局停滞（连续多轮无采纳）后解除
  `gated`，才可由 agent 选入本轮方向。
- **只有改动特征集 / 切分才重建上游**（新特征集版本 → 装配 → 变换 → 新数据集版本），
  比一次训练贵得多：必须显式给 `confirm_upstream: true` 才执行，且要先向用户说明代价。
  上游指纹命中已有版本时会直接复用，不重建。
- `data` 臂整体是重臂（时间窗 / 切分 / 新鲜度 / 增强都触上游），例外：`negative_ratio`
  （负样本降采样）只作用于训练集、不重建上游，写它时**不需要** `confirm_upstream`；
  `valid/test` 永远原样评估。
- `hypothesis` 支持两种形态（服务端 `normalize_plan` 同一入口接收）：
  - **v1 / classic 计划**：一句话文本；或六要素
    `{what, why, how, interface, modules, plan, coding_mode}`（`what` 必填，其余可选）。
    改动复杂时优先写计划，Coder 只能改 `interface` 之外的增量。
  - **v2 / committee 计划**：四要素 `{lever, mechanism, predicted_delta, novelty}`
    （`lever` / `mechanism` 必填；`predicted_delta` 缺省不参与合规判定）——委员会
    模式下由 planner 产出、critic 定稿后由编排器原样注入 `hypothesis`，你不手写。
  `normalize_plan` 对 v2 会从 `mechanism` / `lever` 派生 `what`，两种形态都不再以
  「`what` 是唯一必填」为前提。`modules` 声明改哪些模块
  （白名单：`data_feature` 数据与特征 / `model_design` 模型结构 / `training_evaluation`
  训练与评估，服务端校验、写错 400）；声明 `modules` 必须同时写 `plan`（逐模块计划，
  key 集合与 modules 完全一致，服务端校验、写错 400）：
  `{"模块名": {"what": "必填一句话", "why": "...", "how": "...", "files": ["该模块产出/触及的文件"]}}`；
  `coding_mode` 声明代码候选的编码模式（白名单
  `base` / `stepwise` / `diff`，见 opencode 段）。计划示例：
  `{"what": "稀疏侧换 DCN-V2 塔", "why": "显式交叉项对 CTR 类特征更有效", "how": "graph 主塔 id 换 tower.dcn_v2，cross=2", "interface": "label 字段与评估口径不可动", "modules": ["model_design"], "plan": {"model_design": {"what": "主塔 id 侧换 tower.dcn_v2", "files": ["tower.py"]}}, "coding_mode": "diff"}`
- **策略谱系 `strategy_level`（推荐声明）**：计划里标本轮方案在方法族阶梯上的档位——
  `L0` 保底（传统模型 / 浅网络 / 官方基线）/ `L1` 探针（单特征 / 单预训练头 / 小分辨率）/
  `L2` 强化（微调 / 更骨干 / 多分辨率）/ `L3` 精英（集成 / TTA / pseudo-label / 长训练）。
  服务端**保底优先硬闸**：会话尚无 accepted 基线（champion）时提 L2/L3 直接 400——
  先拿到可提交的备份，再爬梯。每轮自问「是否已有可提交的 baseline」，没有时 L0/L1 优先；
  冷启动 KB 配方按同档位排序（priority L0/L1/L2…），选型时对齐。
- **E8 前置校验是自动的**：每次训练前查标签泄漏 / 切分来源 / 变换口径，不通过直接
  `rejected`。你要保证：特征清单里**绝不出现标签列**；`feature_set_patch` 的新列必须
  在 patch 里显式声明（重建数据集多出的未知列会被拦截）。
- **跨会话借鉴**：对同类数据集先 `explore-recall --id <study_id> --q <关键字>` 检索
  其他会话的假设与结论（只返回文本，数值不外借——不同数据集不可比）。采纳某条经验时，
  提案里带 `borrowed_from: {"source_study_id": "...", "trial_id": "...", "query": "..."}`
  登记来源，台账可追溯。
- **debug 轮先检索再提案**：`experience_operator` 为 `debug` 时（只有训练 / 代码崩溃才会路由到
  debug——指标没提升不算），第一步固定为读上下文里引擎**默认已带**的 `memory.error_hits`
  （以最近失败的 verdict_reason 为 query 代跑的错误相似先例）与 `memory.fault_library`
  （同画像高频故障 + 自救先例）——命中就优先复用已验证的修复思路（采纳即记
  `borrowed_from`），要更深再用**错误特征**（异常类型 / 报错关键字，如
  `CUDA out of memory`、`NaN loss`）主动调 `explore-recall`。同一类报错往往早有
  人踩过坑，别每次都从零猜。
- **debug 有界重试**：每次 debug 提案带 `debug: {"diagnosis": "错误根因一句话",
  "fix": "最小修复说明", "fallback": "若仍失败的回退目标"}`——每次只做最小修复，
  不重写无关模块。同一条失败链引擎最多派 2 次 debug：第一次按 trace 修，第二次换
  修复策略；上下文出现 `debug_exhausted` 即重试用尽——不再提 debug 提案，回退最近
  成功版本或 base 重提，`fallback_reason` 写明回退事由。
- **review / constraint 轮对症下药**：`review`（某试验指标异常高、疑似泄漏）→ 复核口径：
  检查特征清单是否混入标签 / 切分是否泄露 / 评估集是否被污染，给出修正方案而不是接着刷分；
  `constraint`（E8 / 护栏 / 旁指标违例）→ 修正违例本身：按 `verdict_reason` 里的具体违例
  （泄漏列 / 越界切分 / stats 口径 / 旁指标回撤超限）改数据口径或方案内容，而不是当普通
  improve 重试。
- 成本分三档，`space` 里每条臂带 `cost` 标记：`embedding` / `interaction` /
  `architecture` / `train` / `optimizer` / `objective` 是 `light`（改训练侧数值）；
  `scaling` / `evaluation` 是 `mid`（改结构 / 口径，需完整训练）；重建上游的
  `feature` / `data` 与范式大改的 `jump` 是 `heavy`。账本只给统计信号（后验均值 ×
  校准 / 冷却 / last_tried_round 覆盖），**不排座次**——方向由 agent 从
  `experience.arm_ledger[].arm` 自选（design 13 §6.1）；`jump` 常规轮 gated、全局停滞后放开。重臂 cost 用于预算
  单独计费，不影响方向可选性。

出参含本轮 `results`（每条试验的 `verdict` / `verdict_reason` / `primary_value` /
`promoted`）、最新 `incumbent`、`counters`、`converged` 与 `wall_clock`
（`remaining_minutes` = 剩余墙钟分钟，会话创建起算）。跳出循环只认三种情况：
`converged: true`、剩余墙钟开不起新一轮、或确认当前提交已是预算内最优。引擎否决
单个提案 / 单轮负结果（含一次 NaN、超时、Gate 拦截）是正常搜索信号——换臂或改
小步长再试，不是收工理由；想做的
下一步太大装不进剩余预算时，先做装得下的小步（更高分辨率特征、更多折、轻集成），
把预算用满再收。

**收敛收工不是终点（先问用户）**：`converged: true` 且 `stop_reason` ∈ {`no_improve`、
`stalled`、`budget`} 属**可复活收敛**——不要直接宣告结束，更不要 `explore-create`
建新会话续跑（新台账、E-Graph 血缘从零，等于丢掉本轮全部臂后验）。先向用户确认是否
继续探索（报当前最优 `incumbent` 成绩与已用轮数，例如：已跑 3 轮、最优 AUC 0.83，
连续 N 轮无提升触顶，是否调大耐心继续）；用户要继续就 `explore-settings` 调大对应
阈值（`no_improve`→`patience`、`stalled`→`tau_global`、`budget`→`max_rounds`/
`max_trials`/`max_minutes`），会话自动复活 running，台账/E-Graph 图/臂后验全保留，
再继续推进；用户确认停止才收工（进第 4 步出报告）。

## 第 3 步：收敛前后的三个动作

**慢环复评（换冠军前的最后关卡）**：会话接近收敛、想确认「当前最优真的比 challengers
好吗」时，跑一次离线慢环——incumbent 与各臂最优在 test 上复评、挑战者重训、分桶对比、
统计显著性判定、判负回收产物：

```bash
dwcli ml explore-slowloop --id <study_id> --json-file slow.json   # {"buckets": 10}
```

只支持本地评估路径（remote 会话先转本地）；无合格挑战者时只完成校准回写（各臂
on_tests 复评成绩进台账）。判胜保留产物**待人工晋升**，判负自动回收训练产物。

**快照继承（换方向不丢历史）**：想在当前会话基础上另起一路（换起点 spec、换预算），
先打快照建继承会话——台账、口径、上游引用全继承，原会话不动：

```bash
dwcli ml explore-snapshot --id <study_id> --json-file snap.json
```

**跨会话经验检索**：见上文「跨会话借鉴」。

## 第 4 步：出报告（经 `ds-report` 技能）

探索收敛或主动停止后，按 `ds-report` 技能三步生成**自包含 HTML 可视化报告**与**规范版 6 章 Markdown 实验报告**：

1. **拉取事实包**：`python "$SKILLS/ds-report/scripts/ds_report.py" prepare --study-id <study_id> --out <facts.json> --brief-out <brief.json>`（内部调用 `dwcli ml explore-report-data --id <study_id>`）。
2. **撰写 5 维深度归因**：对照 `ds-report/references/attribution-guide.md` 与 `schemas/attribution.schema.json`，基于 `<brief.json>` 写出 `<attribution.json>`（核心结论、主链贡献拆解、有效机制与甜蜜点、失效模式与避坑边界、分方向复盘、P0/P1/P2 下一步假设）。
3. **校验并渲染落盘**：`python "$SKILLS/ds-report/scripts/ds_report.py" render --facts <facts.json> --attribution <attribution.json> --save-attribution "${JIUWENSWARM_DATA_DIR:-$HOME/.dataswarm}/ml/explore/<study_id>.attribution.json"`（默认同步写出 `<study_id>.html` 与 `<study_id>.md`）。

若仅需快速生成确定性规则归因报告（无定制归因），可直接调用兜底命令：

```bash
dwcli ml explore-report --id <study_id>      # 薄适配调用 ds-report（复用已有归因缓存或走规则归因）
```

> 不要传 `--format`：CLI 契约未登记该参数（传了会 exit 2），md 与 html 两个产物路径都在返回体里。

HTML 报告包含 KPI 摘要、与经验图谱（E-Graph）主链 1:1 严格对齐的**指标迭代曲线**、主链增益瀑布、臂证据、交互式经验图谱及 5 维归因视图（零外链、可离线打开）；管理面「探索会话 → 查看报告」会直接复用最新归因缓存展示。

**粒度与口径**：一次完整探索会话一份报告，不按 round 出；核心统计、臂效能、归因与建议恒按**全会话累计口径**呈现，并在概览与逐轮明细中标明本次增量范围。报告「执行时长」= 会话活跃执行时长（含 Agent 规划与子代理、训练，并行不重复计，run 之间空闲不计），「其中训练执行」是训练分项；`max_minutes` 预算同口径。

**回复纪律**：不要把 markdown 长文整段贴回聊天。
优先用 send_file_to_user 交付 HTML 与 Markdown 报告文件；聊天里只给 3-5 行核心结论
（最优分、净提升、主要突破机制、主要失效边界、下一步 P0/P1）。

做对照演示时，同数据集、同预算、同评估口径各起一个会话（`dual_channel` / `random` / `llm_free`），
最后比 trials-to-target 与同预算最优分——这是能证明方法优势、又不依赖绝对分数的口径。

把「成功模式 / 规避规则」写进经验记忆（哪类改动在这份数据上有效、哪些没收益），
下次同类数据集可以直接跳过无效方向。

## opencode 代码探索模式（候选面之二）

适用场景：任务没有现成算法包（回归 / 多分类 / 文本等 package 面不覆盖的形态），
或用户直接给了「任务根目录」（train/test/sample_submission + starter 代码）。
候选不是配置 delta 而是代码补丁，沙箱里跑、宿主机上评分。

### 建会话（先确认沙箱可用）

```bash
dwcli ml env-check     # 本地辅助：opencode_sandbox 报 local_docker（本机 Docker）或
                       # remote_configured（远程沙箱已配 host/user/认证）
```

- **能力以服务端为准**：新服务端优先读 `explore-context` 的 `execution_capabilities`
  （能力名列表：含 `execution.sandbox` / `execution.local` / `execution.remote`
  才说明对应沙箱可用）；`env-check` 只作本地辅助，两者冲突时以
  `execution_capabilities` 为准。

两种入口二选一（互斥，混填 400）：

**入口 A：任务根目录**（外部任务，用户给了现成任务根）：

```bash
dwcli ml explore-create --json-file opencode-study.json
```

```json
{
  "name": "demo-task 代码探索",
  "surface": "opencode",
  "base_code_ref": "<task_dir>",
  "task_definition": {
    "task_id": "demo-task",
    "description": "任务一句话描述",
    "data": {"sample_submission": "sample_submission.csv"},
    "output": {"artifact": "submission.csv"},
    "runtime": {"image": "dataswarm-sandbox-base:latest", "entrypoint": "solution.py",
                 "timeout_s": 3600, "sandbox": "local"},
    "evaluation": {"primary_metric": "auc", "direction": "max",
                    "answer": "answer.csv"}
  }
}
```

- `base_code_ref` = 任务根目录（数据 + 样例提交 + starter 代码），建会话时固化；
  **平台 / external 模式下由平台任务根替代**，不要把本地路径写死。
- `evaluation.primary_metric`：在 metric 库里（`rmse` / `mae` / `log_loss`（min），
  `auc` / `accuracy` / `macro_f1`（max））时 `direction` 缺省取该指标方向；
  **配了 `evaluation.scorer`（官方 grader 脚本通道）时 metric 名可自由命名**，
  但 `direction` 必须显式给 `max`/`min`，且 `answer` 可省（答案由 scorer 脚本自取）。
  scorer 形如 `{"command": ["python", "grade.py"], "timeout_s": 600}`——命令存在
  任务定义里，不出现在任何 Agent 上下文（同 answer 的泄漏红线）。
- `evaluation.answer` = 标准答案文件相对路径（未配 scorer 时必填）。**answer 只在
  服务端评分段使用，不会出现在任何上下文里，也不进 trial 代码快照**（泄漏红线）；
  code_patch 里引用 answer 路径会被直接拒绝，快照文件清单里也永远不会看到它。
- `runtime.sandbox`：`local`（本机 Docker）/ `remote`（SSH 远端 Docker，同一套
  资源硬限与禁网）/ `remote-mock`（远程形态契约回归）。remote 需在
  `~/.dataswarm/config/opencode_sandbox.yaml` 的 `remote:` 段配
  `host` / `user` / `auth_ref`（私钥路径引用；或 `DS_SANDBOX_PASSWORD` 环境变量），
  远端机器需预构建同名镜像（`docker/Dockerfile.sandbox-base`）。
- opencode 全局默认参数（`timeout_s` / `image` / `cpus` / `memory_gb` / `budget`
  等）在 `~/.dataswarm/config/opencode_explore.yaml` 配置；环境变量 `DS_OPENCODE_*`
  可临时覆盖。不同开源数据集建议按任务维度差异化配置，避免默认 `timeout_s=3600`
  或 `max_minutes=120` 太小导致 trial/轮次被强杀。

**入口 B：注册数据集**（用户说「用 `criteo_x1_ctr@v1` 跑代码探索 / 让 Agent 自己写
代码探索」——不走固定算法包，Agent 冷启动自己写初版代码）：

```json
{
  "name": "criteo_x1_ctr 代码探索",
  "surface": "opencode",
  "dataset": {"name": "criteo_x1_ctr", "version": "v1"},
  "primary_metric": "auc",
  "budget": {"max_rounds": 8, "max_trials": 32, "max_minutes": 120, "patience": 3}
}
```

- 服务端从注册数据集自动派生任务根（`~/.dataswarm/ml/explore/dataset-tasks/
  <name>/<version>/`）：train/valid 原样复制（带 label），test 复制时**丢弃 label 列**
  （闭卷口径——沙箱内拿不到真值），`answer.csv` / `sample_submission.csv` 由服务端
  从 test 真值生成，starter 是占位注释模板。派生幂等（按数据集指纹），删会话不删
  派生根。
- `primary_metric` 可省：缺省按 label 类型选——binary → `auc`，regression → `rmse`，
  multi_class → `macro_f1`；显式传时须在对应白名单内（binary 还可 `accuracy` /
  `log_loss`，regression 还可 `mae`，multi_class 还可 `accuracy`）。
- 派生后 Agent 拿到的上下文与入口 A 完全同构（task 段 / code_baseline / coding_modes），
  首轮图空 `code_baseline` 为 null——**初版代码由你全量 create 生成**（draft 模式；提案带
  `proposal_delta: "BASELINE"` + `proposal_yaml` 全量，模板取 `round_plan.template_path`），
  这正是本入口的意义：不预置任何算法方案，从零探索。
- 与入口 A 互斥：`dataset` 与 `task_definition`/`base_code_ref` 混填 400。

### 推进（与 package 面同一循环，提案形态不同）

`explore-context` 在 package 面字段之外追加三段：`task`（任务描述 / 数据布局 /
入口 / 提交路径 / 评估口径）、`code_baseline`（E-Graph 父节点的代码基线：trial_id /
指标 / 文件清单 / entrypoint 头 80 行）、`coding_modes`（**三种编码模式与路由**：
`modes` 三条说明 + `recommended_mode` 服务端默认路由 + `plan_modules` 模块白名单）。
`task.profile`（模态 / 规模 / 方法族谱系 / 官方榜参考线）与 `task.environment`
（沙箱真身实测：可导入包与版本 / 算力 / `pretrained_weights` 权重命中清单）由建
会话方探好后注入；未显式给 profile 时服务端会从 task_definition 做保守推断，
未显式给 environment 时 `explore-context` 会按需实探后注入本读副本。拿到就
**规划建立在这份实测上**——environment 里没有的能力当不可用、权重清单里有哪
几个骨干方案里就只能用哪几个；仍缺省时自己探环境再规划，不要凭假设写依赖。
首轮（图空）`code_baseline` 为 null——全量生成。

首轮另注入 `coldstart`（冷启动知识库，仅 trials 为空的一轮且域已判定；llm_free 对照路
例外每轮都带——「教科书方案」是对照组的定义面）：`entries` 是该任务域
（按 domain 路由，与语义模板同键）的方法族配方，按 priority 升序（L0 合法分母保底 →
L1 主力 → L2 进阶）；`checklist` 是同目录检查单（策略 / 坑位 token 的展开
说明）。Planner 生成计划前先过一遍：按 `applies_when`（行数量级 / 预训练
权重可用性——对照 `task.profile.scale` 与 `task.environment` 的
`pretrained_weights` 命中清单）挑适用条目，选中条目的 `strategy` 作计划
方法骨架、`pitfalls` 作自检清单。它是先验不是命令——与画像 / 环境实测冲突
时以实测为准，一轮只挑最匹配的 1~2 条深挖，不要把 L0~L2 全家塞进一个计划
（后续轮此键不再注入：运行期记忆 `memory.fault_library` / `plan_hits` 接管）。

**编码模式路由（按搜索状态与计划模块数选）**：

| 模式 | 何时用 | 怎么写 code_patch |
| --- | --- | --- |
| `base` | 图空 / 无 code_baseline（`recommended_mode=base`） | 全部 `create`，全量生成 |
| `stepwise` | 计划 `modules` ≥ 2（跨模块复杂改动） | 按 `data_feature → model_design → training_evaluation` 顺序逐模块生成（每模块先想清接口再写该模块补丁），合并成一个 code_patch 提交；`files[]` 每条带 `module` 注记（值 ∈ 计划 `modules`，声明模块全覆盖；跨模块共享文件如 config.py 归入主要拥有它的声明模块，不写 shared），同一路径不得重复 `create`（后续模块对同一文件改用 `modify` 衔接）；计划 `coding_mode` 填 `stepwise` |
| `diff` | 有 code_baseline、单模块局部改（`recommended_mode=diff`） | `search/replace` 定点修改，search 须唯一命中 |

计划跨 ≥2 模块时即便 `recommended_mode=diff` 也应切 `stepwise`（模块顺序生成比
一把长 diff 稳）；`coding_mode` 写进 hypothesis 计划 JSON（服务端白名单校验）。

opencode 面（以及已绑定算法包的 package 改码提案）用 `code_patch` 替代 `config`/`delta`；`code_patch` 与 `config` / `delta` 互斥（一条提案只选一种执行产物），纯配置提案写 `config` 全量（存量可写 `delta` 增量）。改码提案同样必须带 plan 产物（冷启动 `proposal_yaml` + `"BASELINE"`，改进轮 `proposal_delta` 语义差异），缺了 400：

```json
{
  "proposals": [
    {"arm": "feature", "parent_trial_id": "trial_0003", "experience_operator": "improve",
     "hypothesis": "加 C1 的均值编码替代 label 编码",
     "proposal_delta": {"数据": {"特征": {"C1 编码": "均值编码替代 label 编码"}}},
     "code_patch": {"files": [
       {"path": "solution.py", "action": "modify",
        "search": "LabelEncoder()", "replace": "mean_encode(df, 'C1')"},
       {"path": "encoders.py", "action": "create", "content": "def mean_encode(...):\n    ..."}
     ]}, "cost": "light"}
  ]
}
```

- `code_patch.files` 每项：`create`（带全文 `content`）/ `modify`（带 `search`+`replace`，
  search 必须在目标文件里**唯一命中**，0 次或多次都会拒）/ `delete`；`stepwise` 模式下每条
  必须带 `module` 注记（该条属于哪个计划模块）。上限 20 个文件。
- 提案可选三字段（warning 记录，随 trial 落证据、不参与裁决）：`review`（语义自审结论，
  格式见「提交前语义自审」）；`debug`（debug 提案的当轮诊断
  `{"diagnosis", "fix", "fallback"}`，见「debug 有界重试」）；`fallback_reason`（降级 /
  回退事由一句话——diff 降级 create、stepwise 降级 base、debug 用尽回退时**必写**，
  如 `"stepwise 补丁无法满足模块分解，降级 base 重提"`）。
- **提交前先自检补丁**（省一整轮交互）：`explore-step` 前用 patch-check 在内存里虚拟
  应用补丁，不落盘不占额度；返回逐条精确报错（文件 / search 命中 / 语法）——报错当场
  改，`ok: true` 再提交。跳过自检也能跑（step 内部同一套预检），但格式错误整条丢弃、
  只剩报错回传，等于多烧一轮 token：

  ```bash
  dwcli ml patch-check --id <study_id> --json-file proposal.json   # 单条 proposal（同 step 的 proposals[0] 形态）
  ```

  预检同款错误在 `explore-step` 的返回里叫 `invalid_proposals`（arm + verdict_reason
  + error_code + fallback 列表）：这类提案**不建台账、不进图、不占试验额度**（格式错≠实验失败，
  不污染统计），按报错修正补丁后重新提交本轮即可。**diff 失败降级纪律（fallback
  指引的服务端出口）**：同一文件的 `modify` 连续 2 次预检失败（search 未命中 /
  多次命中 / 语法过不了），不要再修 search 块——直接放弃定点修改，改 `create`
  全量重写该文件（先 `explore-trial-code` 读父快照全文再重写，接口与产出路径不动）。
  patch-check 会替你数次数：返回里的 `fail_count` 到 2、`error_code=search_miss`
  时 fallback 直接是强制 create 指令——照做即可，不用自己记第几次失败。
  这是 diff → base 的降级路径，比反复烧轮次修 search 快得多。
- **提交前语义自审**（机械预检查格式与 search 命中，语义层面它管不了）：`patch-check`
  通过后、
  `explore-step` 前过一遍——① 接口签名未变（entrypoint 的入参 / 产出路径没被改坏，
  沙箱按固定入口调用）；② 只动了 hypothesis 计划内的文件，没有顺手改别处；③ 每个
  `search` 块确实是父快照文件里**当前真实存在**的内容（不是记忆里的旧版本）；④ 删掉
  / 重命名的函数、列、文件没有别处引用（先用 `explore-trial-code` 看父快照全文再删）；
  ⑤ metric 口径一致（CV 用的指标与最终 submission 的产出/评估口径相同，CV 算
  log_loss 就别用 accuracy 收尾）；⑥ 方向与阈值没写反（`goal.direction`、早停
  监控的 minimize/maximize）；⑦ 没有训练 / 验证混用与泄漏（分层切分、测试集只做推理）。
  自审结论写进提案 `review` 字段：`{"verdict": "approve" 或 "request_changes",
  "issues": [{"file": "...", "severity": "high|medium|low", "category": "...",
  "reason": "...", "suggested_fix": "..."}]}`——issues 每条 `reason` 必填，至多 20 条。
  `request_changes` 的问题**改完补丁再提交**（review 是自审记录，服务端不据此拦截，
  但带病训练烧的是一整轮额度）；连续 2 次 `request_changes` 说明方案在原地打转——
  转 debug 或回退 base，别再小修小补（上下文 `review.consecutive_request_changes`
  会计数并给出提示）。
- **计划降级契约（P2）**：hypothesis 计划可带 `fallback_step`（剩余预算装不下
  主步时改提的兜底步）/ `max_duration_estimate`（主步估时分钟）/ `rollback_commit`
  （失败回退到哪个已验证版本）。自估时长超过 `wall_clock.remaining_minutes` 的
  提案会被 400 退回（不建轮次、不占额度）——被退回就按 fallback_step 重提，
  剩余预算用来换有效改进，不要「装不下就整段弃置」。
- `path` 必须是快照内相对路径——`..`、绝对路径、盘符全部拒绝（路径逃逸红线）。
- 血缘与 package 面同构：非冷启动轮必须带 `parent_trial_id`（基底 = 父 trial 的代码
  快照，改的是父代码而不是 starter）；冷启动轮 parent 可空，从任务根 starter 出发。
- 沙箱安全约束（写代码时要知道）：容器**禁网**（`--network none`）、4 CPU / 8GB 内存、
  单次超时 `timeout_s`（默认 3600s，超时强杀判 failed）。代码里不要做网络请求、下载
  依赖、开多进程满载——都会失败。
- 大特征/图像任务防内存墙：特征提取与小批预测**流式分批**（算一段落盘一段），不要
  在内存里囤整批高维特征；训练用小 batch、分辨率从低起步按剩余预算加；DataLoader
  多进程在受限沙箱可能起不来（报 shm/permission 时降 `num_workers=0` 或改线程池）。
- **方案谱系与保底优先**（提案的档位纪律）：没有可提交的 baseline 时先做 L0/L1
  （浅模型、预训练特征+头、低分辨率小步），拿到**可运行的备份提交**后才升 L2/L3
  （微调 / 更强骨干 / 集成 / TTA）——高档步失败时不丢保底分；域差大的图像任务
  （医疗/遥感）到目标线通常要走 L2 微调，别死守冻结特征+线性探针；想要的步子装不进
  剩余预算时，先做装得下的降级小步（更低分辨率、更少折、单模型先跑通）。
- 失败三档与 package 面对齐：沙箱 error / timeout → `failed`（不降臂权重）；
  没产出 submission / 列名不对齐 / 评分失败 → `rejected`（β+1 降权）。
- 写 diff 前想看父快照全量代码（上下文只带 entrypoint 头 80 行）——**非 `base`
  提案前必须先 `explore-tree` 看父快照布局，再读目标文件全文**（`search` 块写的是
  记忆里的旧版本是 diff 被拒的头号原因）：

```bash
dwcli ml explore-tree --id <study_id> --trial-id <trial_id>      # 目录树 + 文件大小 + entrypoint 标记
dwcli ml explore-trial-code --id <study_id> --trial-id <trial_id>                # 文件清单
dwcli ml explore-trial-code --id <study_id> --trial-id <trial_id> --path solution.py   # 单文件全文
```

- **产物契约与本地验证（提交前的两道便宜闸，都不占额度）**：任务声明了
  `task.output.contract` 时，正式 explore-step 前先跑本地冒烟——把候选代码落进
  任务根（或指定 `trial_id` 验某个已有快照）：

  ```bash
  dwcli ml local-valid --id <study_id> --json-file lv.json   # body 可带 {"trial_id": "...", "subset": 1000}
  dwcli ml artifact-check --id <study_id>                    # 只验产物契约（不跑代码）
  ```

  local-valid 在短超时沙箱跑 entrypoint（共享数据只读挂载、答案隔离同正式 trial），
  返回 `status / local_metric / contract_ok / contract_issues`。**降采样契约**：
  沙箱会注入 `DS_LOCAL_VALID=1` 与 `DS_SUBSET_N`——代码检测到后**自行**降采样 /
  减 epoch / 缩轮数（引擎不替你切数据子集），正常跑完打印
  `CV_<指标名>=<数值>` 或 `LOCAL_METRIC=<数值>` 一行，产出 submission 后自动过
  契约检查。冒烟超时/报错/契约不过就当场改代码，别把整轮正式额度烧在必死的提案上。
  artifact-check 只读验当前工作副本的产物（列名逐字节 / 列序 / id 集 / 行数 /
  无缺格 / 数值列类型，参考 sample_submission），修格式问题不用重跑训练。
- **环境降级表**：`task.environment.tiers` 给每个包/设备标三层
  （available / fallback / missing），`task.environment.fallbacks` 是已知坑 →
  替代实现对照（如 `mps_nan → device='cpu' 重跑`、`shm_small → num_workers=0`、
  `librosa_missing → numpy 手写 MFCC`）。方案直接按这份边界写：fallback/missing
  的能力按替代路径实现，运行时命中对应症状（NaN / shm 报错）先套表自救，
  不要逐个 import 试错烧预算。
- **上下文纪元**：`explore-context` 返回 `context_epoch`，每轮台账落定后递增。
  每条 proposal 带 `"context_epoch": <读到的值>`；落后于服务端当前值会被 409
  退回（图已推进）——被退就重读 `explore-context` 再提，不要凭旧图改提案。
- **收卷三条件**：声明任务完成（TASK_COMPLETE）前用 close-check 自查——
  `can_close` = 至少完成一轮 explore-step **且**（预算耗尽 / 会话收敛 / 已验证
  产物）三者其一；未满足时返回 `unmet` 原因，继续推进而不是提前收工：

  ```bash
  dwcli ml close-check --id <study_id>
  ```

  `budget_summary`（remaining_minutes / round_no / trial_count / converged /
  active_arms）随每轮 context 注入——主步 / fallback_step / 收卷的取舍以它为准。

## 命令清单

```bash
dwcli ml explore-create --json-file study.json   # 建会话（目标 + 空间 + 预算 + 策略，draft 态）
dwcli ml explore-confirm --id <study_id>          # 确认激活（draft → running，才允许 step）
dwcli ml explore-list [--q <关键字>] [--status running|finished]  # 会话列表
dwcli ml explore-get --id <study_id>             # 会话详情（含全部台账）
dwcli ml explore-context --id <study_id>         # 上下文包（Agent 的唯一输入）
dwcli ml explore-directive-add --id <study_id> --json-file dir.json   # 注入用户指令（scope=round|persistent）
dwcli ml explore-directive-list --id <study_id>  # 列出会话用户指令（含已撤销）
dwcli ml explore-directive-revoke --id <study_id> --did <directive_id>  # 撤销指令
dwcli ml explore-step --id <study_id> [--json-file step.json]     # 推进一轮（恒异步 202+round_id，接 round-wait 拿终态）
dwcli ml round-wait --id <study_id> --round-id <round_id> [--timeout 1800]  # 等异步轮次终态（拿完整结果）
dwcli ml round-status --id <study_id> --round-id <round_id>      # 查单轮状态（不等待）
dwcli ml round-list --id <study_id>               # 会话的轮次执行记录
dwcli ml explore-snapshot --id <study_id> --json-file snap.json   # 快照建继承会话
dwcli ml explore-slowloop --id <study_id> [--json-file slow.json] # 慢环离线复评（收敛前）
dwcli ml explore-recall --id <study_id> --q <关键字>              # 跨会话经验检索
dwcli ml explore-memory --id <study_id>          # 经验记忆（阶段/热缓存/EXPERIENCE.md/质量门/审计）
dwcli ml explore-memory-update --id <study_id> --json-file exp.json  # 经验文档整体写回（reason 可选）
dwcli ml explore-memory-stats --id <study_id>    # 记忆质量观测（命中率/采纳转化/token 用量/经验四因子）
dwcli ml explore-candidate-list --id <study_id> [--status queued]  # 候选队列（Journal P1.0）
dwcli ml explore-memory-feedback --id <study_id> --json-file fb.json   # 经验反馈（stale 恢复通道）
dwcli ml explore-memory-audit --id <study_id> [--limit 20]       # 审计链（Journal P1.2）
dwcli ml explore-memory-rules-dryrun --id <study_id>   # 规则段 dry-run（Journal P2.2）
dwcli ml explore-trial-code --id <study_id> --trial-id <trial_id> [--path <file>]  # opencode 面：读 trial 代码快照
dwcli ml explore-tree --id <study_id> --trial-id <trial_id>       # opencode 面：快照目录树 + entrypoint 标记
dwcli ml patch-check --id <study_id> --json-file proposal.json    # opencode 面：提交前补丁自检（不落盘不占额度）
dwcli ml local-valid --id <study_id> [--json-file lv.json]        # opencode 面：本地验证冒烟（短超时沙箱 + 契约，不占额度）
dwcli ml artifact-check --id <study_id> [--artifact <file>]      # opencode 面：产物契约校验（只读，缺省验 output.artifact）
dwcli ml close-check --id <study_id>                              # 收卷判定（can_close + 未满足原因）
dwcli ml advance-prompt --id <study_id>          # 推进指令权威文本（前端按钮 / cron 触发同源）
dwcli ml explore-report-data --id <study_id>     # 导出标准化报告事实包（供 ds-report 技能消费）
dwcli ml explore-report --id <study_id>          # 兜底生成探索报告（复用已有归因缓存或走规则归因）
dwcli ml explore-schedule --id <study_id> --json-file sched.json  # 调度模式（oneshot 跑完即停 / cron 周期）
dwcli ml explore-delete --id <study_id>          # 删除会话（级联清理其训练任务/模型/产物）
```

## 守则

- **能力边界以 `explore-context` 的 `execution_capabilities` + `dataset-plan` + 报错为准**；`env-check` 只作本地辅助，不读实现代码猜接口。
- **探索、利用、创新三者平衡**：每轮至少留一条语义级改动（换目标口径、换结构形态、
  换特征表示），不要清一色 `lr 0.1 → 0.11` 这种数值微调——大模型会天然坍缩成安全微调，
  收益很小。
- **平台期三级改动纪律（反平庸硬约束）**：上下文 `directives` 里出现
  `injected_by: "auto_stall"` 的指令（服务端在图停滞时自动注入，含连续无提升节点数）
  时，本轮提案**必须**按其中分级规则执行：Tier 1 数值微调（lr / epoch ±）——禁止；
  Tier 2 换组件（换骨干 / 特征集 / 损失 / 优化器家族）——本轮必须至少一条；指令标注
  「Tier 3 本轮必须」时（深度 ≥ 2×τ_branch）必须提换范式提案（换建模思路 / 目标口径
  重构 / 特征体系重建）。没读到 auto_stall 指令的常规轮仍按三元平衡出提案，不受此约束。
- **优先语义级改动**：成熟系统里杠杆最大的是结构级与语义级变更。
- **一轮一次 `explore-step`**：不要拆成多次单候选提交。
- **推进 = 跑到收敛**：oneshot 点一次推进 / cron 每 tick 都意味着持续读 context → 写
  proposals → explore-step → round-wait → 看 converged，未收敛就继续下一轮，直到
  convergence() 非空才停。不要在 patience 未耗尽时自主停下问用户「重臂代价大要不要继续」——
  要么继续跑轻臂到 patience 自然收敛，要么自主提重臂提案（带 `confirm_upstream: true`）继续。
- **工具报错是自愈信号，不是停点**：write_file 被拦（先读后写保护）→ read 同文件后
  立即重写；bash 超时杀掉 round-wait → 直接重调。推进循环中任何单个工具报错都就地
  自愈继续，**禁止**停下来输出「卡点分析 / 下一步该做什么」式总结等用户确认——你停，
  推进就断，会话静默卡死。只有同一报错连续 3 次自愈失败才停轮汇报（此时收敛判定
  `close-check` 的 `unmet` 会说明状态）。
- **推进中断的自恢复**：推进 run 可能被基础设施截断（LLM 流式超时等，日志表现为
  run 异常终止、前端无提示）。被截断不丢进度——台账在服务端，重新发起对话（用户
  发任意一条消息）即触发恢复：第一动作调 `explore-context` 对齐当前轮次与台账状态，
  从断点轮继续提交提案（已完成轮不重跑、不重提）。
- **提交即归还控制权**：`explore-step` 恒返回 202 + `round_id`（整轮在服务端后台跑，HTTP
  不阻塞）。接 `round-wait --timeout 1800` 等终态（服务端阻塞等待，不消耗上下文），终态即
  完整结果；不要起 sleep 轮询循环。若 `round-wait` 被 bash 超时杀掉，再调一次或查
  `round-status` 即可。需要诊断失败时才调一次 `job-log`。
- **失败先读本轮日志**：`dwcli ml job-log --id <job_id> --iid <instance_id>`；
  用户没要求时不做历史失败考古、不翻 `%TEMP%`。
- **上游能复用就复用**：只有确实要改特征 / 变换 / 切分时才重建，重建前先说清代价，
  并在提案里显式 `confirm_upstream: true`。
- **缺依赖先补，不要改判框架**：按 `env-check` 给的命令补装，补完重跑 `env-check` 复核。
- **当前最优只升不降是服务端的裁决**，Agent 不要自己改 `incumbent`；
  指标异常高（如 auc>0.99）会被判 `suspect` 转人工复核，这是护栏不是 bug。
- **提交卷 champion 化（P2）**：最终导出以 `incumbent`（引擎裁决的当前最优
  已验证 trial）为准，取其 `artifact_refs.submission`；提交文件只被「本地
  验证更优」的版本覆盖——最后一轮跑完 ≠ 最优，失败 / 未验证产物不盖已验证
  最优。
- **会话只产出候选**：采纳的候选注册为**非冠军**模型版本，是否发布由人在管理面裁决。
- **写 `delta` 前先查 `param_contract`**：`explore-context` 返回的 `param_contract.components`
  列出组件真实 `params` 字段，`param_contract.task_fields` 列出任务级字段。不要凭报错猜别名。
- **embedding 容量用任务级 `embedding_dim`**：`embedding` 臂可选 `embedding_dim=8/16/32`，
  delta 直接写 `{"embedding_dim": 8}`；`input.feature_encoder` 节点不得写 `dim`/`embedding_dim` 等别名。
- **E-Graph 血缘硬约束（§4.5）**：`dual_channel` 且 `experience.enabled=true` 时，非冷启动轮每条
  proposal **必须**带 `parent_trial_id`（取 `experience.round_plan.parent_trial_id`；服务端校验，
  缺失或不在图上直接 400）——提案 =「父方案 + 优化方向」的组合改进，跨臂 parent 合法。
  同时回填 `experience_operator` / `edge_type`（默认 `primary`）；fusion 轮回填 `round_plan`
  给的 `source_ids` 与 `edge_type: "fusion"`（每个 source 也须在图上，否则 400）。冷启动轮
  （台账为空）parent 可空、自由发挥。`experience.enabled=false` 或对照路（`random`/`llm_free`）
  时不回填、也收不到 `round_plan` / `arm_ledger`。
