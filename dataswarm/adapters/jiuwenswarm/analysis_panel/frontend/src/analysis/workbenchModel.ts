// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
import type { Message, ToolExecution } from './types';
import type { TaskTrace } from './taskTraceModel';

export type WorkbenchTab = 'intent' | 'knowledge' | 'tasks' | 'sql';

/** Match the entry card. Keep expired registrations selectable without hiding a saved result. */
export function registrationExpired(trace: TaskTrace, now = Date.now()) {
  const budget = trace.limits?.wall_seconds;
  return trace.status === 'running' && trace.revision === 0 && !trace.intent && !trace.context
    && !Object.keys(trace.tasks ?? {}).length && !trace.report && budget > 0
    && Date.parse(trace.created_at) + budget * 1000 < now;
}

export function preferredTrace(traces: TaskTrace[]) {
  return traces.find((trace) => !registrationExpired(trace)) ?? traces[0];
}

export function sqlCount(trace: TaskTrace) {
  return Object.values(trace.tasks ?? {}).reduce(
    (count, task) => count + taskResults(task).filter((result) => result.sql?.trim()).length, 0,
  );
}
export function reconcileTraces(previous: TaskTrace[], incoming: TaskTrace[]): TaskTrace[] {
  const existing = new Map(previous.map((trace) => [trace.analysis_id, trace]));
  const merged = incoming.map((trace) => {
    const old = existing.get(trace.analysis_id);
    return old && JSON.stringify(old) === JSON.stringify(trace) ? old : trace;
  });
  return merged.length === previous.length && merged.every((trace, index) => trace === previous[index])
    ? previous
    : merged;
}
export function analysesForMessage(trace: TaskTrace, messages: Message[]): string | null {
  const created = Date.parse(trace.created_at);
  const users = messages.filter((message) => message.role === 'user');
  return [...users].reverse().find((message) => Date.parse(message.timestamp) <= created)?.id ?? null;
}
export function workflowTab(trace: TaskTrace): WorkbenchTab {
  const events = trace.events ?? [];
  const event = [...events].reverse().find((item) => !['model_usage', 'model_request_usage'].includes(item.kind));
  const stage = event?.stage ?? '';
  if (trace.status !== 'running') return 'tasks';
  if (event?.kind === 'completed' && record(event.facts).completion) return 'tasks';
  if (['delivery', 'interpretation', 'quality'].includes(stage)) return 'tasks';
  if (['fetch', 'recovery'].includes(stage)) return 'tasks';
  if (stage === 'planning' || Object.keys(trace.tasks ?? {}).length > 0) return 'tasks';
  if (stage === 'retrieval' || trace.context) return 'knowledge';
  return 'intent';
}
export function taskResults(task: NonNullable<TaskTrace['tasks']>[string]) {
  return task.results?.length ? task.results : task.result && Object.keys(task.result).length ? [task.result] : [];
}
export function latestQueryFeedback(
  messages: Message[],
  executions: ToolExecution[] = [],
): { id: string; sql: string; success: boolean; label: string } | null {
  const latestUser = [...messages].reverse().find((message) => message.role === 'user');
  const since = latestUser ? Date.parse(latestUser.timestamp) : 0;
  const feedback = [
    ...messages,
    ...executions
      .filter((execution) => execution.result)
      .map((execution) => ({
        id: execution.toolCallId,
        toolResult: execution.result,
        timestamp: execution.updatedAt ?? execution.startedAt,
      })),
  ].sort((a, b) => Date.parse(a.timestamp) - Date.parse(b.timestamp));
  for (const message of feedback.reverse()) {
    if (since && Date.parse(message.timestamp) < since) continue;
    if (!message.toolResult) continue;
    let parsed: unknown;
    try {
      parsed = JSON.parse(message.toolResult.result);
    } catch {
      continue;
    }
    let object = record(parsed);
    const output = object.stdout ?? object.output;
    if (typeof output === 'string') {
      try {
        object = record(JSON.parse(output));
      } catch {
        /* Unstructured output has no query contract. */
      }
    }
    const data = record(object.data);
    const result = record(object.result);
    const sql = object.sql ?? data.sql ?? result.sql;
    if (typeof sql === 'string' && sql.trim())
      return {
        id: message.id,
        sql,
        success: message.toolResult.success && object.ok !== false,
        label: message.toolResult.summary || '数据查询',
      };
  }
  return null;
}

export interface DirectDataWork {
  id: string;
  phase: 'knowledge' | 'sql';
  status: 'running' | 'completed' | 'failed';
  question: string;
  sql: string;
  context: Record<string, unknown> | null;
  rowCount?: number;
  limitations: string[];
}

/** Project recorded specialist tools; do not infer a workflow from free-form chat. */
export function directDataWork(messages: Message[], executions: ToolExecution[]): DirectDataWork | null {
  const user = [...messages].reverse().find((message) => message.role === 'user');
  const since = user ? Date.parse(user.timestamp) : 0;
  let context: Record<string, unknown> | null = null;
  let work: DirectDataWork | null = null;
  for (const execution of [...executions].sort((a, b) => Date.parse(a.startedAt) - Date.parse(b.startedAt))) {
    if (Number.isFinite(since) && Date.parse(execution.startedAt) < since) continue;
    const result = decodeToolOutput(execution.result?.result);
    const command = execution.toolCall?.arguments?.command ?? execution.toolCall?.arguments?.cmd;
    const isRecall =
      Array.isArray(result.items) &&
      ('glossary_terms' in result || 'field_context' in result || 'metric_discovery' in result);
    const pendingRecall = typeof command === 'string' && /(?:^|[\\/\s])recall_tables\.py(?:\s|$)/.test(command);
    const sql = typeof result.sql === 'string' ? result.sql : '';
    const isSQLTool = typeof command === 'string' && /(?:^|[\\/\s])execute_sql\.py(?:\s|$)/.test(command);
    if (isRecall) {
      const fieldContext = record(result.field_context);
      context = {
        packs: {
          ...record(fieldContext.packs),
          glossary: result.glossary_terms,
          metrics_candidates: record(result.metric_discovery).candidates,
        },
        value_matches: result.value_matches,
      };
    }
    if (!isRecall && !pendingRecall && !sql && !isSQLTool) continue;
    work = {
      id: user?.id || execution.toolCallId,
      phase: isRecall || pendingRecall ? 'knowledge' : 'sql',
      status:
        execution.status === 'pending'
          ? 'running'
          : execution.status === 'error' || execution.status === 'timeout' || result.ok === false
            ? 'failed'
            : 'completed',
      question: user?.content || '',
      sql,
      context,
      rowCount: typeof result.row_count === 'number' ? result.row_count : undefined,
      limitations: [
        ...(result.truncated === true ? ['结果达到行数上限，不能当作完整数据。'] : []),
        ...(result.error ? [readable(record(result.error).why || result.error)] : []),
      ],
    };
  }
  return work;
}

export function decodeToolOutput(text: string | undefined): Record<string, unknown> {
  if (!text) return {};
  let value: unknown;
  try {
    value = JSON.parse(text);
  } catch {
    return {};
  }
  for (let depth = 0; depth < 4; depth++) {
    const object = record(value);
    if ('sql' in object || 'glossary_terms' in object || 'metric_discovery' in object || 'field_context' in object)
      return object;
    const next =
      object.stdout ??
      object.output ??
      object.data ??
      object.result ??
      records(object.content)
        .filter((item) => item.type === 'text')
        .map((item) => item.text)
        .join('');
    if (!next) return object;
    if (typeof next === 'string') {
      try {
        value = JSON.parse(next);
      } catch {
        return object;
      }
    } else value = next;
  }
  return record(value);
}
export function record(value: unknown): Record<string, unknown> {
  return value !== null && typeof value === 'object' && !Array.isArray(value) ? (value as Record<string, unknown>) : {};
}
export function records(value: unknown): Record<string, unknown>[] {
  return Array.isArray(value) ? value.map(record) : [];
}
export function readable(value: unknown): string {
  if (value == null || value === '') return '未记录';
  if (Array.isArray(value)) return value.map(readable).join('、');
  if (typeof value === 'object')
    return Object.entries(record(value))
      .map(
        ([key, item]) =>
          `${({ period: '期间', time: '时间', date_range: '日期范围', start: '开始', end: '结束', start_date: '开始日期', end_date: '结束日期', metric: '指标', metrics: '指标', dimension: '维度', dimensions: '维度', filters: '筛选条件', field: '字段', operator: '条件', value: '取值', currency: '币种', grain: '时间粒度', timezone: '时区' } as Record<string, string>)[key] || key}：${readable(item)}`,
      )
      .join('；');
  return String(value);
}
