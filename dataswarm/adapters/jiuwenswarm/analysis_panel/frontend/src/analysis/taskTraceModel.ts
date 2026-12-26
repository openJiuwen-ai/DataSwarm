// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
import { traceText } from './traceText';
export interface TaskRecord {
  spec: {
    task_id: string;
    purpose: string;
    query_text: string;
    required: boolean;
    depends_on: string[];
    selected_metrics?: string[];
    execution_hint?: string;
  };
  status: string;
  repairs: number;
  rounds: number;
  explorations: number;
  context: Record<string, unknown> | null;
  result: {
    preview_rows?: Record<string, unknown>[];
    columns?: string[];
    evidence_id?: string;
    artifact?: string;
    row_count?: number;
    quality?: string;
    authoritative?: boolean;
    sql?: string;
    limitations?: string[];
    checks?: unknown[];
    kind?: 'query' | 'computation' | 'reuse';
    input_evidence_refs?: string[];
    computation?: Record<string, unknown>;
  };
  results?: TaskRecord['result'][];
  completion?: { status: string; summary: string; evidence_refs: string[]; remaining_questions: string[] };
  evidence_requests?: unknown[];
  last_error?: { reason: string; detail: unknown };
  progress?: { execution: string; completion: string; valid_results: number; qualified_results: number };
}

export interface TaskTrace {
  session_id?: string;
  workspace_id?: string;
  analysis_effort?: 'quick' | 'standard' | 'deep';
  policy_version?: string;
  behavior_policy_version?: string;
  current_answer?: { summary: string; evidence_refs: string[]; remaining_questions: string[] } | null;
  analysis_id: string;
  question: string;
  created_at: string;
  status: string;
  revision: number;
  current_stage: string;
  task_count: number;
  completed_tasks: number;
  increment_batches: number;
  usage: Record<string, number>;
  limits: Record<string, number>;
  intent?: Record<string, unknown> | null;
  request?: { question_raw: string } | null;
  context?: Record<string, unknown> | null;
  tasks?: Record<string, TaskRecord>;
  perspectives?: Record<string, { question: string; required: boolean; rationale: string; goal_ids: string[] }>;
  assumptions?: Record<
    string,
    { issue: string; selected: string; candidates: string[]; reason: string; impact: string }
  >;
  events?: Array<{
    stage?: string;
    sequence: number;
    at: string;
    stage_label: string;
    kind: string;
    task_id: string;
    facts: Record<string, unknown>;
  }>;
  report?: {
    title?: string;
    answer_summary?: string;
    status: string;
    summary: string;
    missing_goals: string[];
    unfinished_tasks: string[];
    delivery_status: string;
  } | null;
}

const labels: Record<string, string> = {
  running: '执行中',
  planned: '等待调度',
  repairing: '局部修复中',
  interrupted: '已中断，可续跑',
  succeeded: '已完成',
  qualified: '已完成',
  completed: '已完成',
  partial: '已完成',
  failed: '未完成',
  cancelled: '已取消',
};

export function taskStatusLabel(status: string): string {
  return traceText(labels[status] ?? '状态未识别');
}

/** Show execution completion separately from the scope of the business answer. */
export function taskDisplayStatus(task: TaskRecord, trace?: TaskTrace): string {
  const used = task.results?.length ? task.results : task.result ? [task.result] : [];
  const cited = new Set(trace?.current_answer?.evidence_refs || []);
  if (['failed', 'cancelled', 'interrupted'].includes(task.status)) {
    return used.some((result) => result.evidence_id && cited.has(result.evidence_id)) ? 'completed' : task.status;
  }
  if (['succeeded', 'qualified', 'completed'].includes(task.status) || task.completion) return 'completed';
  return task.status;
}

export function reportIsDelivered(report: TaskTrace['report']): boolean {
  return Boolean(report && ['rendered', 'sent'].includes(report.delivery_status));
}

export function analysisStatusLabel(trace: TaskTrace): string {
  return reportIsDelivered(trace.report) ? traceText('已交付') : taskStatusLabel(trace.status);
}

export function reportStatusLabel(report: NonNullable<TaskTrace['report']>): string {
  if (reportIsDelivered(report)) return traceText('已交付');
  return traceText(report.status === 'failed' ? '未完成' : '报告进度');
}

export function eventDescription(kind: string, facts: Record<string, unknown>): string {
  if (kind === 'model_usage')
    return traceText('模型调用记账：{{calls}} 次 · {{tokens}} tokens', {
      calls: facts.model_calls ?? traceText('未记录'),
      tokens: facts.model_tokens ?? traceText('未记录'),
    });
  if (kind === 'registered') return traceText('原问题已登记，准备核对业务知识');
  if (kind === 'completed' && facts.intent) return traceText('意图与业务目标已登记，可展开查看完整意图');
  if (kind === 'started') return typeof facts.purpose === 'string' ? facts.purpose : traceText('任务已开始执行');
  if (kind === 'query_succeeded') return traceText('查询证据已保存，取数任务继续执行');
  if (kind === 'computation_succeeded') return traceText('计算证据已保存，任务继续执行');
  if (kind === 'result_reused') return traceText('已复用已有证据，任务继续执行');
  if (kind === 'resume_task') return traceText('模型调用中断，可续跑当前任务');
  if (kind === 'completed' && facts.completion) return traceText('取数 Agent 已提交任务完成说明');
  if (kind === 'evidence_received')
    return traceText('已补充当前查询所需资料：{{missing}}', { missing: facts.missing ?? traceText('具体缺项未记录') });
  if (kind === 'revise_query')
    return traceText('当前查询需要修正（任务轮次 {{used}}/{{limit}}）：{{reason}}', {
      used: facts.rounds_used ?? traceText('未记录'),
      limit: facts.rounds_limit ?? traceText('未记录'),
      reason: facts.reason ?? traceText('原因未记录'),
    });
  if (kind === 'failed')
    return traceText('任务已停止：{{reason}}', { reason: facts.reason ?? traceText('原因未记录') });
  if (kind === 'evidence_invalidated') return traceText('证据版本已失效，已从覆盖度与交付结果中排除');
  if (kind === 'needs_diagnosis') return traceText('查询返回空结果，需核对原条件后确认，未将其当作数值0');
  if (kind === 'report_checked') return traceText('已汇总证据与口径选择；交付状态以实际回执为准');
  if (kind === 'artifact_verified') return traceText('报告已生成，证据绑定与 HTML 校验通过');
  if (typeof facts.question === 'string') return traceText('检索语句：{{question}}', { question: facts.question });
  if (Array.isArray(facts.tasks)) return traceText('已提交 {{count}} 项取数任务', { count: facts.tasks.length });
  return traceText('本节点产出已记录，可展开查看实际上下文');
}
