// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
import type { TaskTrace } from './taskTraceModel';
import { reportIsDelivered, taskDisplayStatus } from './taskTraceModel';
import { record, taskResults, type DirectDataWork, type WorkbenchTab } from './workbenchModel';

export interface WorkflowNode {
  id: string;
  label: string;
  status: 'recorded' | 'running' | 'completed' | 'partial' | 'failed' | 'waiting' | 'interrupted';
  detail: string;
  tab: WorkbenchTab;
  taskId?: string;
}
export interface WorkflowEdge {
  id: string;
  source: string;
  target: string;
  label?: string;
}
export interface WorkflowOverviewModel {
  nodes: WorkflowNode[];
  edges: WorkflowEdge[];
  warnings: string[];
}

export function workflowLevels(model: WorkflowOverviewModel): WorkflowNode[][] {
  const remaining = new Set(model.nodes.map((node) => node.id));
  const levels: WorkflowNode[][] = [];
  while (remaining.size) {
    const level = model.nodes.filter(
      (node) =>
        remaining.has(node.id) && !model.edges.some((edge) => edge.target === node.id && remaining.has(edge.source)),
    );
    if (!level.length) {
      levels.push(model.nodes.filter((node) => remaining.has(node.id)));
      break;
    }
    levels.push(level);
    level.forEach((node) => remaining.delete(node.id));
  }
  return levels;
}

/** Read recorded tasks/dependencies; never infer task completion from SQL success. */
export function buildWorkflowOverview(trace?: TaskTrace, direct?: DirectDataWork | null): WorkflowOverviewModel {
  const nodes: WorkflowNode[] = [];
  const edges: WorkflowEdge[] = [];
  const warnings: string[] = [];
  const connect = (source: string, target: string, label?: string) => {
    edges.push({ id: `${source}->${target}`, source, target, label });
  };
  if (!trace && !direct) return { nodes, edges, warnings };
  const semanticsFirst = Boolean(trace?.request);
  const first = semanticsFirst ? 'request' : 'intent';
  nodes.push({
    id: first,
    label: semanticsFirst ? '登记问题' : '理解问题',
    status: 'recorded',
    detail: '查看问题与范围',
    tab: 'intent',
  });
  let start = first;
  if (semanticsFirst || trace?.context || direct?.context || direct?.phase === 'knowledge') {
    nodes.push({
      id: 'knowledge',
      label: '核对业务知识',
      status:
        semanticsFirst && !trace?.context
          ? trace?.status === 'running'
            ? 'running'
            : 'failed'
          : !trace && direct?.phase === 'knowledge' && direct.status === 'running'
            ? 'running'
            : 'recorded',
      detail: '口径、取值与画像',
      tab: 'knowledge',
    });
    connect(first, 'knowledge');
    start = 'knowledge';
  }
  if (!trace && direct) {
    if (direct.phase === 'sql') {
      nodes.push({
        id: 'query',
        label: '查询数据',
        status: direct.status,
        detail: direct.rowCount == null ? '查看实际查询' : `${direct.rowCount} 行结果`,
        tab: 'sql',
      });
      connect(start, 'query');
    }
    return { nodes, edges, warnings };
  }
  if (!trace) return { nodes, edges, warnings };
  if (semanticsFirst) {
    nodes.push({
      id: 'intent',
      label: '理解问题',
      status: trace.intent ? 'recorded' : 'waiting',
      detail: trace.intent ? '查看问题与范围' : '核对业务知识后明确目标',
      tab: 'intent',
    });
    connect(start, 'intent');
    start = 'intent';
  }
  const tasks = trace.tasks ?? {};
  for (const [id, task] of Object.entries(tasks)) {
    const completion = task.completion?.status;
    const displayStatus = taskDisplayStatus(task, trace);
    const status: WorkflowNode['status'] =
      displayStatus === 'completed'
        ? 'completed'
        : task.status === 'failed' || task.status === 'cancelled'
          ? 'failed'
          : task.status === 'interrupted'
            ? 'interrupted'
            : task.status === 'running' || task.status === 'repairing'
              ? 'running'
              : 'waiting';
    nodes.push({
      id: `task:${id}`,
      label: task.spec.purpose,
      status,
      detail: `${taskResults(task).length} 份结果${completion ? ' · 已提交说明' : status === 'completed' ? ' · 执行完成' : ' · 尚未完成'}`,
      tab: 'tasks',
      taskId: id,
    });
  }
  const linked = new Set<string>();
  for (const [id, task] of Object.entries(tasks)) {
    const dependencies = task.spec.depends_on ?? [];
    if (!dependencies.length) connect(start, `task:${id}`);
    for (const parent of dependencies) {
      if (!tasks[parent]) {
        warnings.push('有前置任务未出现在当前记录中。');
        continue;
      }
      // Guard old or damaged records: a cycle must not masquerade as an executable DAG.
      const reaches = (from: string, target: string, seen = new Set<string>()): boolean => {
        if (from === target) return true;
        if (seen.has(from)) return false;
        seen.add(from);
        return edges.some((edge) => edge.source === from && reaches(edge.target, target, seen));
      };
      if (reaches(`task:${id}`, `task:${parent}`)) {
        warnings.push('任务依赖记录存在循环，已省略冲突连线。');
        continue;
      }
      connect(`task:${parent}`, `task:${id}`, '依赖交付');
      linked.add(id);
    }
    if (dependencies.length && !linked.has(id)) connect(start, `task:${id}`, '依赖待核对');
  }
  if (trace.current_answer) {
    nodes.push({ id: 'synthesis', label: '阶段综合', status: 'recorded', detail: '查看已保存的判断', tab: 'tasks' });
    const refs = new Set(trace.current_answer.evidence_refs ?? []);
    const inputs = Object.entries(tasks).filter(([, task]) =>
      taskResults(task).some((result) => result.evidence_id && refs.has(result.evidence_id)),
    );
    if (inputs.length) inputs.forEach(([id]) => connect(`task:${id}`, 'synthesis', '引用结果'));
    else connect(start, 'synthesis', '综合记录');
  }
  if (trace.report) {
    const report = trace.report;
    const sent = report.delivery_status === 'sent';
    nodes.push({
      id: 'delivery',
      label: '报告交付',
      status: reportIsDelivered(report) ? 'completed' : report.status === 'failed' ? 'failed' : 'recorded',
      detail: sent ? '已发送 · 查看交付' : report.delivery_status === 'rendered' ? '已生成 · 待发送' : '查看交付记录',
      tab: 'tasks',
    });
    const refs = new Set<string>();
    const raw = record(report);
    if (Array.isArray(raw.evidence_refs)) raw.evidence_refs.forEach((ref) => refs.add(String(ref)));
    const inputs = Object.entries(tasks).filter(([, task]) =>
      taskResults(task).some((result) => result.evidence_id && refs.has(result.evidence_id)),
    );
    if (trace.current_answer) connect('synthesis', 'delivery', '交付记录');
    else if (inputs.length) inputs.forEach(([id]) => connect(`task:${id}`, 'delivery', '引用结果'));
    else connect(start, 'delivery', '交付记录');
  }
  return { nodes, edges, warnings: [...new Set(warnings)] };
}
