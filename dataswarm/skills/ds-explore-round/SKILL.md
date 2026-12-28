---
name: ds-explore-round
description: 探索会话单轮推进编排（Planner / Critic / Coder 三角色委员会）。opt-in：
  仅当会话 `advance_mode="committee"`（前端选择「委员会」模式）、推进提示明确点名本技能，
  或用户明确要求"用 ds-explore-round/委员会推进"时启用；默认探索推进走 ds-auto-explore。
  由 ds-auto-explore 委托时执行单轮并返回 converged；作为独立推进入口（按钮/cron 直调）
  时按 converged 继续下一轮。
version: 0.4.0
tags: [data-science, ml, explore, orchestrator]
allowed_tools: [bash, read_file]
---

# ds-explore-round · 单轮编排（薄编排者）

你只做五件事：**预选方向、传文件、派角色、调预检、按 error_code 分发**。
你不是方案作者，也不是裁判——方案由 ds-planner 出（每方向 n 个候选、不筛选），
打分与方向内定稿由 ds-critic 做，终裁是训练。

## 调用约定

```bash
SKILLS="${JIUWENSWARM_DATA_DIR:-$HOME/.dataswarm}/agent/workspace/skills"
PY="$(python "$SKILLS/_ds_common/scripts/resolve_python.py")"
"$PY" -m jiuwenswarm.cli.dwcli ml <subcommand>
```

## 一、开局与 ledger

```bash
ROUND_DIR="$HOME/.dataswarm/ml/explore/rounds/<study_id>/<round_no>"
mkdir -p "$ROUND_DIR"/{proposals,reviews,deltas}

# 编排器自己的视图（context_epoch / experience.committee / surface / execution_mode）
"$PY" -m jiuwenswarm.cli.dwcli ml explore-context --id <study_id> > "$ROUND_DIR/context.json"
# 三个角色视图由服务端投影，技能不再用 jq 拼投影
"$PY" -m jiuwenswarm.cli.dwcli ml explore-context --id <study_id> --view planner > "$ROUND_DIR/context.planner.json"
"$PY" -m jiuwenswarm.cli.dwcli ml explore-context --id <study_id> --view critic  > "$ROUND_DIR/context.critic.json"
"$PY" -m jiuwenswarm.cli.dwcli ml explore-context --id <study_id> --view coder   > "$ROUND_DIR/context.coder.json"
```

- 若 CLI 不识别 `--view`，或任一角色视图缺 `trial_summaries`：**停止并回报**
  （说明 Phase 7 / 7.5 前置未完成），**不回退**旧全量 + jq 投影。
- **写 coder 底本（优先轮父，回退 incumbent）**：

  ```bash
  jq -e '.baseline_config' "$ROUND_DIR/context.coder.json" > /dev/null \
    || { echo "baseline_config 缺失：Phase 7 前置未完成"; exit 1; }
  # 改进轮：底本 = 轮父的全量 resolved_config（与 round_plan.parent_trial_id 同源）；
  # 无父（draft / 冷启动）或父未登记方案层 → 回退 incumbent 的 baseline_config。
  jq '([.parent_plan[]?.plan[]?.resolved_config] | first) // .baseline_config // {}' \
    "$ROUND_DIR/context.coder.json" > "$ROUND_DIR/baseline.config.json"
  ```

  `baseline_config` 键缺失 → 停止并回报（Phase 7 前置未完成）。改进轮
  `baseline.config.json` 为空对象 `{}` → 停止并回报（没有父 / incumbent 配置可写
  `config_delta`）；draft 冷启动轮允许空对象（coder 以空基底写全量 delta）。
  **不再以 incumbent 作为改进轮唯一底本**——否则父 ≠ incumbent 时会丢失父分支改动，
  与服务端「以父为基底反推血缘 delta」冲突。
- **advance-gate 前置**（派发子代理前）：

  ```bash
  "$PY" -m jiuwenswarm.cli.dwcli ml advance-gate --id <study_id>
  ```

  `can_advance=false` → 不派子代理，返回原因（`recovery.via_cron` 提示 cron 可复活）；
  CLI 无该命令 → 停止并回报（前置未完成），不跳过。
- 先读 `$ROUND_DIR/progress.md`（若存在）：**中断重进按 ledger 续，不重派已完成的槽**。
- `context.json` 已存在且本轮尚未产生新 trial 时**直接复用**，不重拉 explore-context
  （同一轮内重复拉取是实测的效率浪费点；本轮推进完成、下轮再进时才重拉）。
- **旋钮**：`context.json` 的 `experience.committee` 段给出 `topk_arms`（预选方向数，缺省 2）、
  `n_proposal`（方向内候选数，缺省 3）、`critic_threshold`（采纳阈值，**以服务端下发
  值为准**——服务端缺省 7.0）；committee 段缺失（classic）时用 2 / 3 / 7.0 兜底并记入决策记录。
- **方向预选（主 agent 全权，design 13 §6.1）**：服务端已不发方向菜单——
  `experience.round_plan` 只给本轮算子与父节点（一轮一父），`experience.arm_ledger` 是各臂
  成功率纯账本（α/β → posterior_mean、calibration 校准、cooled 冷却、
  last_tried_round 覆盖信号、hints 方向语义）。你从账本选出 `topk_arms` 个方向，
  三项输入：①账本成功率与冷却；②当前父节点信息（round_plan.parent_trial_id +
  parent_plan 父方案语义层）；③知识库/经验（hot_cache / memory.plan_hits /
  coldstart）。tie-break 启发式：① 用户显式点名的方向最高优先；② untouched
  （last_tried_round 无记录）优先；③ posterior_mean 高者次之；④ cooled 臂降权；
  ⑤ 跨方向覆盖不同 lever；⑥ gated 臂仅停滞轮可选。选择理由记入决策记录。
- **方向边界与父节点纪律（既定纪律，实测教训）**：
  - 方向只能在 `experience.arm_ledger[].arm` 集合内选（账本由 `space.arms` 按域裁剪而来，
    `evaluation` 特殊臂不入账本）；若账本为空 → 本轮没有可选方向，停止并回报。
    不要自创账本外的方向顶替。
  - **父节点 = `round_plan.parent_trial_id`（服务端 UCT 采样，一轮所有方向共享
    同一父）**，proposal 必须基于它出改进方案；**不得以「layer1 分数最高」等
    理由自行换父**（实测：服务端采到 exp2、agent 把特征提案改挂 exp1，破坏
    E-Graph 路径信用记账）。仅 parent=null（draft 冷启动）时自由发挥。
- 输入补充：`diagnosis`（噪声底 / 饱和臂 / 未覆盖臂）与 `feedback`（预测校准 /
  reviewer 命中率 / 野心分布）随上下文下发——派发 planner 时把 `diagnosis` 路径一并
  给出，评审打分沿用 `feedback` 的噪声底口径。
- **算子分流**（`round_plan.experience_operator`，服务端已路由，不要自创判定）：
  - `improve / evolution / fusion / draft` → 委员会全流程（本节以下所有步骤）
  - `debug / review / constraint` → 主 agent 单干（沿用 ds-auto-explore 既有机制），
    不进委员会；修补目标 = `round_plan.debug_targets` 清单（逐叶修，父 = 该失败
    叶）；**算子判定单干时必须向用户明确回报「本轮单干执行（未派子代理）」**
    ——委员会空转不告知会被误认为 subagent 链路坏了
  - **draft（冷启动）轮的委员会适配**：
    - `round_plan` 带 `template_path` → 模板路径随 hints 传给 planner，由 planner 按该域
      语义模板填空出 **2 个全量候选**（draft 轮固定取 2——模板填空可发挥空间
      小于 improve 轮，取小值省 planner token；`n_proposal` 旋钮照常作用于
      improve/evolution/fusion 轮。每候选带
      `proposal_delta: "BASELINE"` + `proposal_yaml`，必填段以模板内
      `_模板声明.必填段` 为准——四段公约数：数据 / 模型 / 损失函数与目标 /
      训练与优化，均为顶层段，服务端校验），critic 照常打分定稿；
    - `round_plan` 不带 `template_path` 且 `context.json` 有 `domain_pending` 块 →
      任务域无法唯一判定（`question` 已给出问法）：**派发前先问用户**，答案域从
      `template_paths` 取模板路径照常填空，且**本轮提交体顶层加 `domain` 字段**
      写回（合法值见 `available_domains`）；用户不清楚 → output 为回归选
      `tabular_regression`，否则 `tabular_classification`。不要臆测跳过：
      不写回则后续轮次仍无模板与冷启动经验。
      **提问即结束本轮等用户回答**（把 `question` 原文抛给用户后正常收尾）——
      不要输出空内容结束（实测：domain 待定轮静默空回复，推进表面上看是
      「跑了但什么都没发生」）。
    - draft 轮图空、`round_plan` 仅一个方向入口 → 单方向流水线（3 角色）；coder 以空
      `baseline.config.json` 为底写全量 `config_delta`（或 `code_patch`），plan 产物
      `proposal_yaml` 由定稿 planner 文件原样取，不走增量 delta
  - 臂的轻/中/重 `cost` 分档当前数据未细化（`architecture` 等结构臂也标 `light`），
    **不参与派单判定**，仅作预算计费参考；预选方向含 `train` / `optimizer` 时照常
    走委员会全流程。

## 二、派发（子代理工具见 §七）

**派发前先查 progress.md**：三角色实例跨轮常驻（见下文「三角色常驻复用纪律」），
活实例一律 `subagent_send_input` 续聊，不重 spawn——省 spawn/wait 往返的正道是
复用实例，不是把多角色合并进一个子代理。

**每方向一条流水线**：planner（出 n 个候选）→ critic（方向内打分定稿）→ coder
（定稿落地）。方向之间互不可见、可并行；方向内三步串行。

**派发提示只含四件套**（角色技能路径 / 槽位一行 / 输入路径 / 输出路径），不贴会话历史：

```
subagent_spawn(
  subagent_type="plan_agent",
  display_name="planner-<lever>",
  role="planner",
  task_description="""你是方案规划角色。
第一步：read_file 读取 <SKILLS>/ds-planner/SKILL.md，它定义你的工作法与输出格式。
槽位 lever = <lever>（你预选的方向）；hints = <arm_ledger 该臂 hints 摘录>；候选数 n_proposal = <n>
模板：template_path = <round_plan.template_path>（仅 draft 轮给出；无则省略本行）
上下文：<ROUND_DIR>/context.planner.json（只读，已按 planner 精简）
输出：<ROUND_DIR>/proposals/slot_<lever>_<i>.json（i = 1..n，全部落盘不筛选）
完成后只回一行：OK <proposals 目录>（<实际文件数> 个）或 FAIL <原因>。不要把方案内容复述回来。"""
)
# 同一轮多方向 planner 可在同一次工具调用中并发派发，随后统一等待回收
subagent_wait(subagent_ids=[...])
```

- **派发自检（机械可数，spawn 前数一遍）**：一份派发提示里角色 SKILL.md 路径必须
  恰好 1 份（ds-planner / ds-critic / ds-coder 三选一）；≥2 份 = 多角色合并进单实例
  = 违规，拆开逐角色派发。单实例包揽流水线会在单次回复内"通盘想完再动笔"，
  纯思考零工具调用，生成一截断即零交付（实测），一角色一 spawn 一 wait 是
  安全网不是开销。
- **三角色常驻复用纪律（P1）**：每方向保留 `planner_id[lever]` / `critic_id[lever]` /
  `coder_id[lever]`，三者在**同一次「探索到收敛」会话内常驻**——跨轮也复用（下一轮
  同方向用 `subagent_send_input` 喂入本轮增量续聊，不重新 spawn）。中间 critic 定稿、
  coder 失败、质量打回都不 `subagent_close`。**重新 spawn 子代理的唯一时机**：编排者
  开始一次新的「探索到收敛」，或用户在对话中明确新起一次探索；中断重进（同一会话
  resume）按 ledger 续，不重 spawn。
- **跨轮只喂增量，不重读全量**：第二轮起 `subagent_send_input` 的内容 = **本轮变化**
  （新父节点 `trial_id` + `experience.parent_plan` + 新 `arm_ledger` + 新 `diagnosis` + 新
  `incumbent` / `trial_summaries` / `failures` + 新 `plan_hits` 摘录），不是重新贴一份
  context.planner.json；子代理上一轮已读的上下文还在，不用再 read 全量。
- critic：**每方向一个**，读 `ds-critic/SKILL.md`，输入 = 该方向的候选文件路径列表 +
  study_id + `context.critic.json`（服务端投影：`critic_threshold` / `arm_hints`
  （该方向 hints，仅参考）/ `parent_plan`（父方案 `proposal_yaml` 全文 +
  `resolved_config` 全量执行配置，用于判断改动落点与兼容性）/ `plan_hits` /
  `execution_capabilities` / `trial_summaries`），输出 `reviews/slot_<lever>.json`；
  质量打回时（§三）用 `subagent_send_input` 复用该方向原有 planner 实例，附上一轮
  review 的 `send_back` 短板；planner 修订后由**同一 critic 实例**重评（复用，不重 spawn）；
- coder：读 `ds-coder/SKILL.md`，输入 = 该方向 **critic 定稿方案文件**（review.json 的
  `final.file`）+ `$ROUND_DIR/baseline.config.json`（从 `context.coder.json` 的
  `baseline_config` 落盘）+ `context.coder.json`（`execution_capabilities` / `surface` /
  `parent_plan` / `param_contract` / `package`）。coder 只写 `execution.config_delta`
  （相对 baseline 的 JSON Merge Patch）或 `execution.code_patch`，同时写 plan 产物
  `proposal_delta`（相对父的语义差异）；血缘 delta 由服务端机械反推，coder 不手写。
  fusion 轮 `parent_plan` 是数组——锚点父 + 各 source，config_delta 相对锚点父底本改、
  各源改动合并进同一份。输出 `deltas/<lever>.json`；预检 `search_miss` 修正与修订后
  新候选的落地都复用**同一 coder 实例**（§六），不重 spawn；
- **并行规则**：planner 各写各的方向文件 → 可并行；critic 各写各的 review 文件 →
  可并行；coder 各写各的 delta 文件 → 可并行；`step.json` 组装由你串行完成；
- `subagent_type` 以工具说明里列出的 `available_agents` 为准（planner 默认 `plan_agent`）。

## 三、校验（你的全部"裁判"逻辑）

打回分两类、**分开计数**：

- **机械重派**（格式 / 契约 / 预检失败，对象是"这次交付"）：重派同一角色原任务；
- **质量打回**（critic 无过线候选 send_back、coder `FAIL infeasible`，对象是"方案
  本身"）：`subagent_send_input` 复用该 slot 的 `planner_id[lever]`，附打回原因
  （send_back 短板 / infeasible 证据），由**同一 critic 实例**重评、定稿后由**同一
  coder 实例**落地——是修订，不是推倒重来换方向。

1. **机械完备性 + handoff schema**（不读方案全文）：每个角色产物落盘后先跑 schema
   校验（`validate_json.py` 的参数顺序是 `<schema> <data>`）：

   ```bash
   python "$SKILLS/_ds_common/scripts/validate_json.py" \
     "$SKILLS/_ds_common/schemas/planner.schema.json" \
     "$ROUND_DIR/proposals/slot_<lever>_<i>.json"
   python "$SKILLS/_ds_common/scripts/validate_json.py" \
     "$SKILLS/_ds_common/schemas/critic.schema.json" \
     "$ROUND_DIR/reviews/slot_<lever>.json"
   python "$SKILLS/_ds_common/scripts/validate_json.py" \
     "$SKILLS/_ds_common/schemas/coder.schema.json" \
     "$ROUND_DIR/deltas/<lever>.json"
   ```

   校验失败 = 机械重派同槽（附报错原文），不进入服务端预检。schema 或
   `validate_json.py` 不存在 → 停止并回报（Phase 7 前置未完成），**不自造校验器**。
2. **服务端预检**：`proposal-preflight` / `patch-check`，按 error_code 分发：

| error_code | 动作 |
|---|---|
| 缺字段 / `plan_invalid` | 机械重派同槽（附报错原文），≤2 次 |
| novelty 重复 | 机械重派，附最相近 `trial_id` |
| `upstream_unconfirmed` | 问 critic 是否值得；值得则补 `confirm_upstream: true` |
| `framework_invalid` / `candidates_invalid` | 派 coder 修 |
| `search_miss`（fail_count<2） | coder 重对 search 块 |
| `search_miss`（fail_count=2） | coder 照服务端 fallback 全量 create 重写 |
| 泄漏类（`answer_reference` / `random_split` / `label_leak`） | 弃槽 + 台账留痕，不重试 |
| 409 轮次锁 | `round-wait` 后重查 |
| 同槽机械重派耗尽（2 次） | 弃槽，原因并入下一轮 planner 输入 |

3. **质量打回**（critic `final: null` 或 coder 回 `FAIL infeasible`）：`subagent_send_input`
   复用该方向原 `planner_id[lever]`，分别附 critic 的 `send_back.shortfalls` 或 coder 的
   `FAIL infeasible` 证据——是修订不是重来，必须针对打回理由改，不得换方向蒙。修订后的
   新候选由**同一 critic 实例**重评、定稿后由**同一 coder 实例**落地（都复用，不重 spawn）。
   **两种打回合计 ≤2 次/方向**，耗尽弃方向、原因回灌下一轮该方向 planner 输入。

**规则解释权在服务端 gates**：你只按 error_code 分发，不解释规则、不放行例外。

## 四、组装与提交

**每条 proposal 的字段来源**（coder 只写 `execution` / `proposal_delta` /
`feasibility`；其余字段由你注入，不重写、不转述）：

| step.json 字段 | 来源 |
|---|---|
| `arm` | critic 定稿文件（`reviews/slot_<lever>.json` 的 `final.file`）的 `lever` |
| `parent_trial_id` | `context.json` 的 `experience.round_plan.parent_trial_id`（一轮一父，不可换；draft 冷启动可空） |
| `experience_operator` | `experience.round_plan.experience_operator` |
| `hypothesis` | 定稿 planner 文件原文（`jq -c . <final.file>`，不重写） |
| `proposal_delta` | coder 的 `proposal_delta` 原样 |
| `proposal_yaml` | draft 轮（`proposal_delta: "BASELINE"`）从定稿 planner 文件原样取；改进轮不填 |
| `config` | coder `execution.config_delta` 与 `baseline.config.json` 递归合并（JSON Merge Patch） |
| `code_patch` | coder `execution.code_patch` 原样（与 `config` 互斥） |
| `source_ids` | fusion / aggregation：`round_plan.source_ids`（服务端校验每个源在图上） |
| `reference_ids` | evolution：`round_plan.reference_ids`（只借鉴方法，真采纳另记 `borrowed_from`） |
| `edge_type` | fusion / aggregation 对应值，其余 `primary` |
| `review` | `{"rank": 1, "score": <final.total>}` |
| `context_epoch` | `context.json` 的 `context_epoch`（可选；带上可防图已推进的 409） |

```bash
LEVER=<lever>
FINAL_FILE="$(jq -r '.final.file' "$ROUND_DIR/reviews/slot_$LEVER.json")"
case "$FINAL_FILE" in
  /*|[A-Za-z]:*) ;;
  *) FINAL_FILE="$ROUND_DIR/$FINAL_FILE" ;;
esac
jq -c . "$FINAL_FILE" > "$ROUND_DIR/hypothesis.$LEVER.json"

if jq -e '.execution.config_delta' "$ROUND_DIR/deltas/$LEVER.json" > /dev/null; then
  # execution.config_delta -> config 全量（JSON Merge Patch：jq * 递归合并）
  jq '.execution.config_delta' "$ROUND_DIR/deltas/$LEVER.json" \
    > "$ROUND_DIR/config_delta.$LEVER.json"
  jq -s '.[0] * .[1]' "$ROUND_DIR/baseline.config.json" \
    "$ROUND_DIR/config_delta.$LEVER.json" > "$ROUND_DIR/config.$LEVER.json"
elif jq -e '.execution.code_patch' "$ROUND_DIR/deltas/$LEVER.json" > /dev/null; then
  jq '.execution.code_patch' "$ROUND_DIR/deltas/$LEVER.json" \
    > "$ROUND_DIR/code_patch.$LEVER.json"
fi
```

- **每方向 1 条 trial**：把每个方向的 `deltas/<lever>.json` 全部组装进 `step.json`
  （**方向间不终筛**——不跨方向比较、不淘汰低分方向，训练是唯一裁判；
  round 容量由服务端收口）；
- coder 的 `feasibility.ok=false` 按**质量打回**处理（同 `FAIL infeasible`：复用
  该方向 planner 实例修订，不把不可落地产物送训练）；`notes` 里的证据一并附上；
- 每条 proposal 回填 `review: {"rank": 1, "score": <该方向定稿总分>}`——rank 恒 1
  （方向内定稿即第一），服务端据此落 `review_rank` / `review_score`，回环统计的
  reviewer 命中率在此语义下 = 定稿采纳率；
- `explore-step --id <study_id> --json-file step.json`（恒 202 + round_id）；
- `round-wait --id <study_id> --round-id <round_id> --timeout 1800` 拿终态；
- **critic 定稿只是送审名单，训练是唯一裁判**；看 `converged`。
  **循环归属**：由 `ds-auto-explore` 委托时——只执行本轮，把 `converged` 与 counters
  返回给入口，由入口决定是否继续；被推进提示 / cron 直接调用（无外层入口）时——
  未收敛继续下一轮，收敛即停（**不要中途停问用户**）。

**终态报告交付（收敛 / 主动停止后）**：

按 `ds-report` 技能三步生成规范版 Markdown 与离线自包含 HTML（`prepare --study-id <study_id>` → 撰写 5 维 `attribution.json` → `render --save-attribution ...`）；若仅需快速兜底可直接调：

```bash
dwcli ml explore-report --id <study_id>      # 返回 report_path(md) + report_html_path(html)
```

> 不要传 `--format`：CLI 契约未登记该参数（传了会 exit 2），两种格式的路径都在返回体里。

`converged` 非空或用户主动停止后必须执行，并用 `send_file_to_user` 交付两份文件，
聊天只给 3–5 行核心结论。**谁拥有循环谁出报告**：被 `ds-auto-explore` 委托时只
返回 `converged`，由入口在收敛后统一出报告；无外层入口（推进提示 / cron 直调）
时自己出，不要等用户开口。**一次完整探索会话一份报告，不按 round 出**；核心统计、
归因与建议恒按全会话累计口径呈现，增量范围在概览与逐轮明细显式标注。命令失败不阻断收尾：
说明失败原因与 `study_id` 即可。

## 五、进度台账与决策记录

每步向 `$ROUND_DIR/progress.md` 追加一行（派发 / 回收 / 预检结果 / 落盘路径）。
每个关键决定记一行：

```
决策记录: <结论> | 依据: <理由> | 风险: <误判影响>
```

（弃槽、confirm_upstream、槽位增减、子代理类型选择均须记录决策。）
上下文压缩后**以 ledger 为准**，不凭记忆重派。

## 六、超时与重试（design 10 决策 25）

**三段超时**：planner 20 / critic 15 / coder 30 分钟——读 `context.json` 的
`experience.committee.subagent_timeout_minutes`（旧服务端无此段用左列缺省）。
派发提示里给子代理的完成时限按角色取对应值；超时到达即不再等回收。

**子代理超时口径（P1）**：planner 20 / critic 15 / coder 30 分钟均只计**本角色实例
自己的生成耗时**；等待其他角色、等待训练落地期间的墙钟不计入本人超时；每次
`subagent_send_input` 续聊（打回修订 / 跨轮下一轮）都**重新计一轮本角色超时**。

**产物校验**：subagent 回报结束（无论 OK / FAIL / 超时静默）后，校验该角色
产物文件**存在**且通过对应 handoff schema（§三的机械完备性口径）。文件不在 /
schema 不过 = 交付失败，不信子代理自述。

**两级重试**：

1. **单实例重试**：产物校验失败 → **同一实例 ID** 换新 prompt 重试 1 次
   （新 prompt 附上次失败的具体原因；不重新 spawn 新实例）；
2. **实例再失败 → 该方向失败**（ledger 留痕，原因回灌下一轮该方向输入）；
3. **所有方向都失败** → 回退 planner 环节：全部方向复用既有 planner 实例
   （`subagent_send_input`）整轮重生成一次（critic / coder 环节作废重来）；
4. **回退后仍失败 → 本轮空转**：不提交 step.json（没有可送审的 trial 就不
   烧训练额度），`progress.md` 留痕空转原因，把 converged / counters 返回
   委托方照常收尾。

每级重试都向 `progress.md` 追加一行（谁失败 / 为何重试 / 第几级）。

## 七、预算与降级

- 每轮子代理 ≤ `topk_arms × 3`（缺省 2×3=6）；同槽机械重派 ≤2；
  质量打回合计 ≤2/方向（§三）；critic 对已定稿方案不重跑，send_back 后重出的
  候选须重评；
- 运行时若支持 per-session 模型档位：planner/critic 用强档、coder 转录类用低档；
  不支持则统一档并记入决策记录；
- **子代理工具缺失时**（无 `subagent_spawn` / `task_tool`）→ 降级为"主 agent 依次扮演
  三角色"：仍按同一文件协议（context.json → proposals → reviews → deltas → step.json）
  与同一预检分发表执行，并在进度台账记入决策记录。**降级不等于放弃协议**。

## 常见误区与约束

| 常见误区 | 正确做法 |
|---|---|
| "把候选方案全文读出来再转给 critic" | 只向子代理传递文件路径，避免编排上下文膨胀并保持各角色隔离 |
| "critic 定稿错了，我直接换一个" | 定稿只是送审名单，训练终裁；你的改动要记入决策记录 |
| "方向不好选，让 critic 跨方向排个序" | 方向间不终筛；每方向独立评审，训练是裁判 |
| "分数没到阈值，全部打回更稳妥" | 阈值只是参考线；只有全部候选踩明确红线才 send_back，无明确反证时选最高者送审（训练是唯一裁判） |
| "这轮先跳过预检，训练会告诉我" | 预检拦格式错误，跳过 = 烧一整轮训练额度 |
| "子代理说 OK 就是 OK" | 交付物 = 文件 + 预检结果，不信自述 |
| "中断了，从头重新派发" | 先读 progress.md，已完成的不重派 |
| "多派几个方向以防失败" | topk_arms 是硬预算；超出即失控 |
| "串行 spawn/wait 太慢，一个子代理包揽 planner→critic→coder" | 单次回复生成预算有限；大任务诱发"通盘想完再动笔"，纯思考零工具调用，一次截断即全军覆没（实测：两个子代理只留「我将遵循三步」「③」，零文件落盘）。一角色一 spawn 一 wait 是安全网，不是开销 |
| "下一轮了，重新 spawn 三个角色" | 三角色实例跨轮常驻（§二复用纪律）；活实例 `subagent_send_input` 续聊才对，重 spawn 才是真浪费 |
| "子代理产物是空的，我亲自扮演三角色" | 降级仅限 subagent_spawn 工具本身缺失（§七）；产物空 = 同实例重试 1 次（§六），领班亲自下场烧的是训练额度 |
