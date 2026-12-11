# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Strict contracts for analysis planning and bounded fetch execution."""
from __future__ import annotations

import hashlib
import json
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Mention(Contract):
    text: str = Field(min_length=1)
    role: Literal["measure", "dimension", "filter", "time", "subject"]


class AnalysisRequest(Contract):
    question_raw: str = Field(min_length=1, description="用户原问题，保留原话，不先改写或拆解目标")


class GoalBasis(Contract):
    origin: Literal["user", "necessary", "exploration"]
    reason: str = Field(min_length=1, description="用户原话依据，或为何是回答原问题不可缺少的支撑；自行扩展填exploration")


class IntentSpec(Contract):
    question_raw: str = Field(min_length=1)
    question_std: str = Field(min_length=1)
    intent: Literal["lookup", "report_only", "computation", "exploration", "analysis", "diagnosis"]
    goals: list[str] = Field(min_length=1, description="仅写用户需回答的业务问题；报告格式/发送文件等交付动作由报告契约管理，不另列为无证据业务目标")
    optional_goal_ids: list[str] = Field(default_factory=list, description="可选补充目标的g序号；用户明确要求不能放这里")
    goal_basis: dict[str, GoalBasis] = Field(default_factory=dict, description="按g1/g2记录目标来源；扩展方向不作为用户必答要求")
    mentions: list[Mention] = Field(default_factory=list)
    conditions: dict[str, Any] = Field(default_factory=dict)
    defaults: list[dict[str, str]] = Field(default_factory=list)
    unknowns: list[str] = Field(default_factory=list)
    analysis_scope: Literal["focused", "overview"] = Field(default="focused", description="用户限定问题选focused，综合评估选overview；分析方向按目标和材料选择，不设视角数量门槛")

    @model_validator(mode="after")
    def valid_optional_goals(self):
        if not set(self.optional_goal_ids) <= {f"g{i+1}" for i in range(len(self.goals))}:
            raise ValueError("optional_goal_ids must reference existing goals")
        if not set(self.goal_basis) <= {f"g{i+1}" for i in range(len(self.goals))}:
            raise ValueError("goal_basis must reference existing goals")
        self.optional_goal_ids = list(dict.fromkeys(self.optional_goal_ids + [
            key for key, basis in self.goal_basis.items() if basis.origin == "exploration"]))
        return self


class AnalysisPerspective(Contract):
    perspective_id: str = Field(pattern=r"^[A-Za-z0-9_-]+$")
    question: str = Field(min_length=1, description="这个视角要回答的具体业务问题，不是章节标题")
    goal_ids: list[str] = Field(min_length=1)
    required: bool = True
    scope: Literal["core", "exploration"] = "core"
    rationale: str = Field(min_length=1, description="为何相关、计划使用哪些召回材料；不能为增加广度擅改用户范围")


class AssumptionDecision(Contract):
    decision_id: str = Field(pattern=r"^[A-Za-z0-9_-]+$", description="决策一经记录不可修改；改变选择或任务范围时使用新ID")
    issue: str = Field(min_length=1)
    candidates: list[str] = Field(min_length=1)
    selected: str = Field(min_length=1, description="必须逐字等于candidates中的一项，不可缩写、去掉括号或自行改写")
    basis_refs: list[str] = Field(default_factory=list)
    reason: str = Field(min_length=1)
    affected_tasks: list[str] = Field(min_length=1, description="submit-plan可列本次任务；fetch-step中只能包含当前task_id")
    impact: str = Field(min_length=1)
    unverified: Literal[True] = Field(default=True, description="假设尚未验证，只能true；已验证事实直接引用证据，不声明为假设")

    @model_validator(mode="after")
    def selected_candidate(self) -> AssumptionDecision:
        if self.selected not in self.candidates:
            raise ValueError("selected must exactly equal one of candidates: " + " | ".join(self.candidates))
        return self


class ProductInput(Contract):
    product_id: str = Field(pattern=r"^[A-Za-z0-9_-]+$")
    version: int = Field(default=1, ge=1)


class DataProduct(Contract):
    product_id: str = Field(pattern=r"^[A-Za-z0-9_-]+$")
    version: int = Field(default=1, ge=1)
    producer_task_id: str = Field(pattern=r"^[A-Za-z0-9_-]+$")
    source_id: str = Field(default="", description="（多源开放探索下可选）产物归属源；留空时由完成绑定的"
        "证据 source_bindings 实测决定")
    requirements: str = Field(min_length=1, description="公共数据的业务范围、粒度、口径与完成标准；不要求预写SQL")
    required_columns: list[str] = Field(default_factory=list)
    require_complete: bool = True


class ProductOutput(Contract):
    product_id: str = Field(pattern=r"^[A-Za-z0-9_-]+$")
    product_version: int = Field(default=1, ge=1)
    evidence_id: str = Field(min_length=1)


class OutputCheck(Contract):
    kind: Literal["nonempty", "coverage", "unique", "ordered", "sum_equals"]
    field: str = Field(default="", description="逻辑结果角色，不是物理表列；由子任务绑定实际结果列")
    fields: list[str] = Field(default_factory=list, description="unique的复合逻辑键，各角色分别绑定；不拼接成列名")
    values: list[str] = Field(default_factory=list, description="coverage需包含的明确对象或期间")
    descending: bool = True
    target_output: str = ""
    target_field: str = ""
    tolerance: float = Field(default=0.01, ge=0)

    @model_validator(mode="after")
    def check_fields(self):
        if self.kind != "nonempty" and not self.field and not (self.kind == "unique" and self.fields):
            raise ValueError("output check requires a logical field")
        if self.kind == "coverage" and not self.values:
            raise ValueError("coverage requires expected values")
        if self.kind == "sum_equals" and not (self.target_output and self.target_field):
            raise ValueError("sum_equals requires target_output and target_field；"
                             "例如{kind:'sum_equals',field:'amount',target_output:'total',target_field:'amount'}；"
                             "target_output引用本任务required_outputs.output_id，target_field为目标逻辑角色，不是列名")
        return self


class RequiredOutput(Contract):
    output_id: str = Field(pattern=r"^[A-Za-z0-9_-]+$")
    description: str = Field(min_length=1, description="父Agent要求的业务产物，不指定SQL、物理列或探索步骤")
    checks: list[OutputCheck] = Field(default_factory=list)


class OutputBinding(Contract):
    output_id: str
    evidence_id: str
    fields: dict[str, str] = Field(default_factory=dict, description="逻辑角色到本证据实际结果列的映射")


class TaskBrief(Contract):
    """Business handoff exposed to the coordinating agent."""
    task_id: str = Field(pattern=r"^[A-Za-z0-9_-]+$")
    query_text: str = Field(min_length=1, description="要回答的业务子问题；只交代目标与必要条件，表列、算法、关联与执行步骤由子Agent选择")
    purpose: str = Field(min_length=1)
    goal_ids: list[str] = Field(min_length=1, description="start.goals按顺序编号g1,g2,g3，小写；不是目标文字")
    perspective_ids: list[str] = Field(default_factory=list)
    source_id: str = Field(default="", description="（已废弃，读入忽略）任务不再声明数据源；"
        "探索范围=当前工作空间全部已注册源，业务 SQL 逐条经动作 source_id 声明目标源")
    constraints: list[str] = Field(default_factory=list, description="用户明确条件、已确认口径与禁止事项")
    material_refs: list[str] = Field(default_factory=list)
    assumption_ids: list[str] = Field(default_factory=list)
    depends_on: list[str] = Field(default_factory=list)
    required_inputs: list[ProductInput] = Field(default_factory=list,
        description="必需的公共产物；服务生成生产任务依赖，生产任务完成后自动注入结果")
    required: bool = True
    scope: Literal["core", "exploration"] = Field(default="core", description="core为原问题必要工作；exploration为额外洞察，不阻塞核心交付")
    requirement_basis: str = Field(default="", description="为何原问题需要此任务；探索任务说明待验证疑点及其对结论的影响，不指定表列或算法")
    supersedes: str | None = Field(default=None, description="替代同一业务要求的失败任务，保留历史与预算")
    expected_output: str = Field(min_length=1, description="充分回答当前业务子问题的事实与解释；core不包含全维诊断清单，额外方向用exploration后续规划；不指定物理列或算法")
    acceptance: list[str] = Field(default_factory=list, description="业务完成条件：必要事实、比较与解释达到何种程度即结束；不写查询步骤、表列或可选诊断")
    fills_gap: str = Field(default="", description="首轮综合后新增core任务，逐字引用综合回执中的必要remaining_questions；不是扩展方向")
    required_outputs: list[RequiredOutput] = Field(default_factory=list, description="可脚本验收的必要业务产物；仅按实际要求添加检查，不创建全量核验清单")

    @model_validator(mode="after")
    def output_contract(self):
        ids = [item.output_id for item in self.required_outputs]
        if len(set(ids)) != len(ids):
            raise ValueError("required output identifiers must be unique")
        if any(check.target_output not in ids for item in self.required_outputs for check in item.checks
               if check.kind == "sum_equals"):
            raise ValueError(f"sum_equals.target_output references an unknown required output；available={ids}；"
                             "仅修对账目标标识，不删除业务要求或重建任务")
        return self


class MetricQuery(Contract):
    """Compiler parameters chosen by the fetch agent for one query."""
    selected_metrics: list[str] = Field(min_length=1)
    dimensions: list[str] = Field(default_factory=list)
    time: dict[str, Any] | None = None
    filters: list[dict[str, Any]] = Field(default_factory=list)
    order_by: list[dict[str, str]] = Field(default_factory=list)
    top_n: int | None = Field(default=None, ge=1, le=5000)
    row_limit: int = Field(default=500, ge=1, le=5000)


class TaskSpec(TaskBrief):
    """Execution specification; technical parameters stay inside the fetch boundary."""
    selected_metrics: list[str] = Field(default_factory=list, description="只能逐字选公共召回中的metric_key，表列名/中文标签不是指标key；无发布候选填[]。仅当指标及dimensions/time/filters完整表达需求时选用，服务不从query_text推断额外分组、分位数或明细；额外探索用selected_metrics=[]及reference_metrics")
    reference_metrics: list[str] = Field(default_factory=list, description="仅填写已召回的发布metric_key；没有候选填[]，不把物理列名当指标key")
    query_structure: dict[str, Any] | None = None
    dimensions: list[str] = Field(default_factory=list)
    time: dict[str, Any] | None = Field(default=None, description="{dimension:指标time_dimension,start:YYYY-MM-DD,end_exclusive:YYYY-MM-DD,grain:day|week|month}，无时间条件省略")
    filters: list[dict[str, Any]] = Field(default_factory=list)
    order_by: list[dict[str, str]] = Field(default_factory=list, description="发布指标排序：[{field:已选metric_key或分组维度,direction:asc|desc}]")
    top_n: int | None = Field(default=None, ge=1, le=5000, description="显式TopN，必须同时指定order_by；不是截断后取前N")
    row_limit: int = Field(default=500, ge=1, le=5000, description="取数安全行数上限；结果截断需明确提升，不能当作业务TopN")
    execution_hint: Literal["direct", "delegate"] = "direct"

    @model_validator(mode="after")
    def execution_contract(self):
        if self.top_n is not None and not self.order_by:
            raise ValueError("top_n requires explicit order_by")
        if self.top_n is not None and not self.selected_metrics:
            raise ValueError("task top_n 仅用于已选发布指标的编译排序；无指标的排名写进取数 SQL 的 ORDER BY … LIMIT，不要填 top_n")
        return self

    def component(self) -> dict[str, Any]:
        """Translate only published-metric requests to the compiler contract."""
        result: dict[str, Any] = {
            "component_id": self.task_id, "text": self.query_text,
            "selected_metrics": self.selected_metrics, "dimensions": self.dimensions,
            "filters": self.filters, "output": self.expected_output,
        }
        if self.time is not None:
            result["time"] = self.time
        result.update(order_by=self.order_by, top_n=self.top_n, limit=self.row_limit)
        return result

    def digest(self, versions: dict[str, Any], assumptions: list[dict[str, Any]]) -> str:
        """Fingerprint explicit data requirements, never task names or SQL text."""
        excluded = {"task_id", "purpose", "goal_ids", "depends_on", "required", "execution_hint",
                    "material_refs", "assumption_ids", "query_structure", "perspective_ids", "supersedes",
                    "scope", "requirement_basis"}
        spec = self.model_dump(exclude=excluded)
        for key in ("selected_metrics", "reference_metrics", "dimensions"):
            spec[key] = sorted(spec[key])
        spec["versions"] = versions
        spec["assumptions"] = sorted(({"issue": a["issue"], "selected": a["selected"]} for a in assumptions),
                                     key=lambda a: (a["issue"], a["selected"]))
        return hashlib.sha256(json.dumps(spec, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()


class Finding(Contract):
    text: str = Field(min_length=1, description="已经由证据支持的发现或解释；未经验证的原因标为hypothesis")
    evidence_refs: list[str] = Field(min_length=1)
    kind: Literal["fact", "interpretation", "hypothesis"] = "fact"


class ResultRead(Contract):
    """A page from an existing evidence file, without executing SQL."""
    evidence_id: str = Field(min_length=1)
    columns: list[str] = Field(default_factory=list, description="空列表读取全部列；指定列可减少回包")
    offset: int = Field(default=0, ge=0, description="零起始数据行位置；续读使用返回的next_offset")
    limit: int = Field(default=20, ge=1, le=5000, description="每份默认读取20行，可按需指定")


class ResultReadBatch(Contract):
    read_requests: list[ResultRead] = Field(min_length=1, max_length=16)


class FetchAction(Contract):
    action: Literal["propose_query", "compile_metric", "request_evidence", "inspect_result", "reuse_result", "compute",
                    "cannot_execute", "confirm_empty", "complete_task", "describe_compute"]
    code: str | None = Field(default=None, description="compute自定义Python扩展，现有算法/操作不适配时使用。"
        "inputs始终为{evidence_id:完整CSV行字典列表}，单元格为字符串；用inputs[实际证据ID]读取，不复制预览数字为常量。"
        "设置output={columns:[...],rows:[...]}或返回多表")
    params: dict[str, Any] = Field(default_factory=dict, description="algorithm=table_ops时传steps组合cast/aggregate/derive/"
        "sort/limit/cumulative/join/melt/pivot/shift等；多输入用input_evidence_ref选起始表，join.input指定其他证据ID；"
        "列名和输出as自行指定，emit保存中间表。详细契约用describe_compute按名称获取")
    algorithm: str | None = Field(default=None, description="compute的现成算法名，与code二选一；describe_compute时为要读取的算法/helper名。可在取数前读取契约")
    findings: list[Finding] = Field(default_factory=list, description="可随任务内任意动作保存已取得的业务发现，避免等全部取数结束才解释")
    metric_query: MetricQuery | None = None
    row_limit: int | None = Field(default=None, ge=1, le=5000)
    completion_status: Literal["completed", "partial"] = "completed"
    remaining_questions: list[str] = Field(default_factory=list)
    followup_questions: list[str] = Field(default_factory=list, description="任务外可选探索建议，不进入未完成条件，不自行继续查询")
    sql: str | None = None
    source_id: str | None = Field(default=None, description="本动作目标数据源（可用源=当前工作空间全部已注册源，"
        "见材料 source_catalog）。propose_query / request_evidence / compile_metric / confirm_empty 必填，不填会被退回并列出可用源；"
        "compute / reuse_result 不填时取输入证据所属的数据源；其余动作不需要")
    tool: Literal["describe", "probe", "join", "list_tables"] | None = None
    arguments: dict[str, Any] = Field(default_factory=dict)
    missing: str | None = Field(default=None, description="request_evidence必填：缺少的具体信息。与tool/arguments同属proposal，不放payload顶层")
    reason: str | None = Field(default=None, description="动作理由；complete_task时直接给出业务答案、关键数值及意义，不写已完成步骤或验收通过声明")
    evidence_refs: list[str] = Field(default_factory=list)
    read_requests: list[ResultRead] = Field(default_factory=list, max_length=16,
        description="inspect_result批量读取完整证据文件，支持选列、offset/limit；按next_offset续读，不重复查询")
    output_bindings: list[ProductOutput] = Field(default_factory=list,
        description="complete_task完成公共取数任务时，将计划产物绑定到本任务实际证据")
    deliverable_bindings: list[OutputBinding] = Field(default_factory=list,
        description="complete_task将父Agent required_outputs绑定到实际证据与结果列，供脚本验收")
    assumptions: list[AssumptionDecision] = Field(default_factory=list)

    @model_validator(mode="after")
    def action_fields(self) -> FetchAction:
        if self.read_requests:
            if self.action != "inspect_result":
                raise ValueError("read_requests are only accepted by inspect_result")
            refs = list(dict.fromkeys(item.evidence_id for item in self.read_requests))
            if self.evidence_refs and set(self.evidence_refs) != set(refs):
                raise ValueError("read_requests must match evidence_refs")
            self.evidence_refs = refs
        if self.action == "describe_compute":
            if not (self.algorithm and self.algorithm.strip()):
                raise ValueError("algorithm: describe_compute requires a computation topic name")
            supplied = self.model_fields_set - {"action", "algorithm"}
            if any(getattr(self, key) for key in supplied if key != "completion_status"):
                raise ValueError("describe_compute only reads documentation; do not attach execution fields")
        if self.action == "propose_query" and not (self.sql and self.sql.strip()):
            raise ValueError("sql: propose_query requires nonempty read-only SQL text, not QuerySpec")
        if self.action == "request_evidence" and not (self.tool and self.missing and self.missing.strip()):
            raise ValueError("tool/missing: request_evidence requires tool and concrete missing information")
        if self.action == "compile_metric" and self.metric_query is None:
            raise ValueError("metric_query: compile_metric requires metric_query with selected_metrics")
        if self.action in {"inspect_result", "reuse_result", "compute"} and not self.evidence_refs:
            raise ValueError("evidence_refs: result actions require actual input evidence references from result_catalog")
        if self.action == "compute":
            if bool(self.algorithm) == bool(self.code and self.code.strip()):
                raise ValueError("algorithm/code: compute requires algorithm or Python code, choose exactly one")
            if not (self.reason and self.reason.strip()):
                raise ValueError("reason: compute requires an explanation of the calculation")
        if self.action in {"cannot_execute", "confirm_empty", "complete_task"} and not (self.reason and self.reason.strip()):
            raise ValueError("reason: action requires an explanation; complete_task应直接回答业务问题")
        if self.action == "complete_task":
            if not self.evidence_refs:
                raise ValueError("evidence_refs: complete_task requires actual query evidence references from query_results")
            if self.remaining_questions:
                self.completion_status = "partial"
        elif self.output_bindings:
            raise ValueError("output_bindings are only accepted by complete_task")
        if self.deliverable_bindings and self.action != "complete_task":
            raise ValueError("deliverable_bindings are only accepted by complete_task")
        return self

    @classmethod
    def __get_pydantic_json_schema__(cls, core_schema, handler):
        schema = handler(core_schema)
        schema["allOf"] = [{"if": {"properties": {"action": {"const": "describe_compute"}}},
                            "then": {"required": ["algorithm"],
                                     "properties": {"algorithm": {"type": "string", "minLength": 1}}}},
                           {"if": {"properties": {"action": {"const": "request_evidence"}}},
                            "then": {"required": ["tool", "missing"],
                                     "properties": {"missing": {"type": "string", "minLength": 1}}}},
                           {"if": {"properties": {"action": {"const": "propose_query"}}},
                            "then": {"required": ["sql"], "properties": {"sql": {"type": "string", "minLength": 1}}}},
                           {"if": {"properties": {"action": {"const": "compile_metric"}}},
                            "then": {"required": ["metric_query"]}},
                           {"if": {"properties": {"action": {"const": "inspect_result"}}},
                            "then": {"anyOf": [{"required": ["evidence_refs"], "properties": {
                                "evidence_refs": {"type": "array", "minItems": 1}}},
                                               {"required": ["read_requests"], "properties": {
                                "read_requests": {"type": "array", "minItems": 1}}}]}},
                           {"if": {"properties": {"action": {"enum": ["reuse_result", "compute"]}}},
                            "then": {"required": ["evidence_refs"],
                                     "properties": {"evidence_refs": {"type": "array", "minItems": 1}}}},
                           {"if": {"properties": {"action": {"const": "compute"}}},
                            "then": {"required": ["reason"],
                                     "oneOf": [{"required": ["code"], "properties": {"code": {"type": "string", "minLength": 1}, "algorithm": {"type": "null"}}},
                                               {"required": ["algorithm"], "properties": {"algorithm": {"type": "string", "minLength": 1}, "code": {"type": "null"}}}],
                                     "properties": {"code": {"type": ["string", "null"]},
                                                    "reason": {"type": "string", "minLength": 1}}}},
                           {"if": {"properties": {"action": {"const": "complete_task"}}},
                            "then": {"required": ["reason", "evidence_refs"],
                                     "properties": {"reason": {"type": "string", "minLength": 1},
                                                    "evidence_refs": {"type": "array", "minItems": 1}}}}]
        return schema


class BudgetLimits(Contract):
    max_tasks: int = Field(default=3, ge=1, le=64)
    max_query_attempts: int | None = Field(default=None, ge=1, le=100,
        description="可选运维查询提案总上限；默认仅按子任务限制实际SQL执行次数")
    max_sql: int = Field(default=20, ge=1, le=100, description="每个子任务的业务SQL实际执行上限")
    max_model_calls: int = Field(default=64, ge=1, le=100)
    max_model_tokens: int = Field(default=3000000, ge=1, le=12000000)
    max_concurrent: int = Field(default=3, ge=1, le=8)
    wall_seconds: int = Field(default=1200, ge=1, le=1800)
    max_task_rounds: int = Field(default=32, ge=1, le=100)


class CurrentAnswer(Contract):
    summary: str = Field(min_length=1, description="根据已有证据直接回答用户问题，并解释意义与局限；不是取数进度")
    evidence_refs: list[str] = Field(min_length=1)
    remaining_questions: list[str] = Field(default_factory=list, description="仍会影响核心答案的缺口；额外探索不列入")


class CoreReview(Contract):
    task_ids: list[str] = Field(min_length=1, description="本次综合已返回的必要core任务ID，必须包含所有必要core任务")
    answer: CurrentAnswer


class MaterialPack(Contract):
    """Native retrieval envelope shared by all three retrieval strategies.

    Asset bodies retain their owning subsystem's schema; this contract fixes
    the orchestration boundary without copying metric/knowledge definitions.
    """
    mode: str = "initial"
    question: str = ""
    route: Literal["term_shortcut", "full_recall", "full_context"]
    route_tier: str = ""
    route_reasons: list[str] = Field(default_factory=list)
    scale_gate: dict[str, Any] = Field(default_factory=dict)
    recall: dict[str, Any] = Field(default_factory=dict)
    expansion: dict[str, Any] = Field(default_factory=dict)
    packs: dict[str, Any] = Field(default_factory=dict)
    materials: list[dict[str, Any]] = Field(default_factory=list)
    knowledge_retrieval: dict[str, Any] = Field(default_factory=dict)
    scope: dict[str, Any] = Field(default_factory=dict)
    ambiguities: list[dict[str, Any]] = Field(default_factory=list)
    gap_terms: list[dict[str, Any]] = Field(default_factory=list)
    semantic_versions: dict[str, Any] = Field(default_factory=dict)
    warnings: list[str] = Field(default_factory=list)
    shortcut: dict[str, Any] | None = None


class TaskResult(Contract):
    quality: Literal["usable", "qualified", "valid_empty", "unusable", "stale"]
    artifact: str
    artifact_hash: str
    row_count: int = Field(ge=0)
    columns: list[str]
    checks: list[dict[str, Any]]
    note: str = ""
    authoritative: bool
    sql: str
    evidence_id: str = Field(min_length=1)
    data_scope: dict[str, Any] = Field(default_factory=dict)
    limitations: list[str] = Field(default_factory=list)
    semantic_versions: dict[str, Any] = Field(default_factory=dict)
    metric_versions: dict[str, str] = Field(default_factory=dict)
    selected_metrics: list[str] = Field(default_factory=list)
    preview_rows: list[dict[str, Any]] = Field(default_factory=list)
    invalidation_reasons: list[str] = Field(default_factory=list)
    kind: Literal["query", "computation", "reuse"] = "query"
    input_evidence_refs: list[str] = Field(default_factory=list)
    input_sources: list[dict[str, str]] = Field(default_factory=list)
    source_bindings: list[dict[str, Any]] = Field(default_factory=list)
    computation: dict[str, Any] = Field(default_factory=dict)
    shared_query_id: str = ""
    query_reused: bool = False


class TraceSummary(Contract):
    analysis_id: str
    question: str
    created_at: str
    status: Literal["running", "completed", "partial", "failed"]
    revision: int
    task_count: int = Field(ge=0)
    completed_tasks: int = Field(ge=0)
    increment_batches: int = Field(ge=0)
    usage: dict[str, int]
    limits: BudgetLimits
    current_stage: str
    analysis_effort: Literal["quick", "standard", "deep"] = "standard"
    policy_version: str = ""
    sql_budget_scope: Literal["analysis", "task"] = "analysis"
    behavior_policy_version: str = ""
    phase: Literal["exploring", "closing", "delivered"] = "exploring"
    closing_reason: str = ""
    planning_stage: Literal["core", "supplementary"] = "core"


class TraceView(TraceSummary):
    protocol_version: Literal[1]
    session_id: str = ""
    workspace_id: str = ""
    intent: IntentSpec | None
    request: AnalysisRequest | None = None
    context: dict[str, Any] | None
    tasks: dict[str, dict[str, Any]]
    computations: dict[str, dict[str, Any]] = Field(default_factory=dict)
    assumptions: dict[str, dict[str, Any]]
    perspectives: dict[str, dict[str, Any]]
    data_products: dict[str, dict[str, Any]] = Field(default_factory=dict)
    events: list[dict[str, Any]]
    report: dict[str, Any] | None
    deadline: float
    current_answer: CurrentAnswer | None = None
    core_review: CoreReview | None = None
