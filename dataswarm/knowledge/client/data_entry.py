# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Data entry guidance visible before the main agent loads any skill."""

from openjiuwen.harness.prompts import PromptSection

from jiuwenswarm.agents.harness.common.prompt.prompt_builder import LocalSectionName, PromptPriority

DATA_SKILLS = frozenset(
    {
        "dw-analysis",
        "dw-metrics",
        "nl2sql",
        "data-insight",
        "dw-report",
        "dw-db-connector",
    }
)

_PATHS = {
    "dw-metrics": (
        "指标定义/清单与有效发布指标的纯查询",
        "metric definitions/catalog and published-metric lookups",
    ),
    "dw-db-connector": ("表目录/表结构的只读查询", "read-only table/schema discovery"),
    "nl2sql": (
        "纯取数、排名、趋势数据、已采集字段画像的召回与消费，或只生成 SQL",
        "data retrieval, ranking, trend data, collected field-profile recall and use, or SQL generation only",
    ),
    "data-insight": (
        "已有足够数据的明确计算",
        "explicit computations on sufficient existing data",
    ),
    "dw-report": (
        "已有必要数据和结论的图表/排版",
        "charts/formatting with the necessary data and conclusions already available",
    ),
    "dw-analysis": (
        "新的表现解释、原因诊断、综合评估或开放业务探索",
        "new interpretation, diagnosis, comprehensive assessment, or business exploration",
    ),
}


def data_entry_section(visible_skills: set[str]) -> PromptSection | None:
    """Describe only available capabilities; semantic routing remains the agent's job."""
    available = DATA_SKILLS & visible_skills
    if not available:
        return None
    cn = "## 数据请求入口选择\n\n当前可用专业入口：\n" + "\n".join(
        f"- `{name}`：{labels[0]}。"
        for name, labels in _PATHS.items()
        if name in available
    )
    en = (
        "## Data request entry selection\n\nAvailable specialist capabilities:\n"
        + "\n".join(
            f"- `{name}`: {labels[1]}."
            for name, labels in _PATHS.items()
            if name in available
        )
    )
    cn += (
        "\n\n根据用户整句目标、相关上下文、已有输入和交付要求选择入口，按要完成的业务工作判断，不按单个词分类。\n"
        "需要形成新的解释、诊断、评估或开放探索时使用 dw-analysis 统筹；纯查询、明确计算和已有内容排版可组合专业能力完成，不按计算步数或报告形式升级。\n"
        "纯指标查询先核对发布定义与覆盖；无覆盖可用nl2sql并保留强制口径与过滤。缺输入或工具报错不自动升级分析。\n"
        "字段画像通过nl2sql召回的field_context获取；完整分析使用analysis_task返回的画像材料，保留采样范围与版本。\n"
        "只用当前可用能力，缺能力明确说明；权限、撤销和强制规则失败不能换工具绕过，写操作沿用已有授权。"
    )
    en += (
        "\n\nChoose the entry from the whole request, relevant context, existing inputs and requested deliverables; decide by the business work to be done, not isolated words.\n"
        "Use dw-analysis to coordinate new interpretation, diagnosis, assessment or exploration. Compose specialists for retrieval, explicit computation or existing-content formatting; calculation steps and report format do not determine routing.\n"
        "For metric lookups, check published definitions and coverage first; use nl2sql for uncovered requests while preserving mandatory definitions and filters. Missing inputs or tool errors do not automatically promote a request to analysis.\n"
        "Retrieve collected profiles through nl2sql field_context, or analysis_task materials within an analysis, preserving sample scope and version.\n"
        "Use only available capabilities and state missing ones. Do not bypass permission, revocation or mandatory-rule failures through other tools; existing authorization governs writes."
    )
    if "dw-analysis" in available:
        cn += (
            "确定需要新分析后，先成功加载 dw-analysis，再用原有 analysis_task start 登记 question_raw 并召回公共语义；"
            "首次 submit-plan 一并提交 intent 和计划，意图保存后不可修改；entry_decision 可选记录入口理由，分类标签不作为执行门禁。读取技能不等于启动分析。已有运行中分析继续原身份，不重建预算。"
            "用户明确要求诊断原因或综合解释时，不得用 dw-metrics/nl2sql 连续取数后直接写报告替代分析会话；"
            "这些取数应在 analysis_task 的任务流程内完成。"
        )
        en += (
            " Once new analysis is needed, load dw-analysis successfully and register question_raw through analysis_task start to retrieve public semantics; "
            "submit intent with the first plan, then keep the saved intent unchanged; entry_decision is optional routing context. Reading a skill does not start analysis. Continue an active "
            "analysis under its existing identity without resetting budgets."
            " For an explicit diagnosis or new business interpretation, do not replace the analysis session with "
            "a sequence of specialist queries and a report: perform those fetches inside analysis_task. "
        )
    return PromptSection(
        name=LocalSectionName.DATA_ENTRY,
        content={"cn": cn, "en": en},
        priority=PromptPriority.DATA_ENTRY,
    )
