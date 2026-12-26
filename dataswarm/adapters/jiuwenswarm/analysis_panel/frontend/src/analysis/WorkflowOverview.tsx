// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
import { useMemo, useState, useLayoutEffect, useRef, useId, type CSSProperties } from 'react';
import { LoaderCircle, CheckCircle2, CircleAlert, ChevronDown, ChevronUp } from 'lucide-react';
import type { TaskTrace } from './taskTraceModel';
import { reportIsDelivered, taskDisplayStatus } from './taskTraceModel';
import type { DirectDataWork } from './workbenchModel';
import { buildWorkflowOverview, workflowLevels, type WorkflowNode } from './workflowOverviewModel';
import './workflowOverview.css';
import { AnimatedDisclosure, useNodeLayoutMotion } from './motion';
import { ProgressiveText } from './ProgressiveText';

const statuses: Record<WorkflowNode['status'], string> = {
  recorded: '已完成',
  running: '执行中',
  completed: '已完成',
  partial: '已完成',
  failed: '未完成',
  waiting: '等待执行',
  interrupted: '已中断',
};
interface Connector {
  id: string;
  path: string;
  running: boolean;
}

export function WorkflowProgress({ trace, direct }: { trace?: TaskTrace; direct?: DirectDataWork | null }) {
  const identity = trace?.analysis_id || direct?.id || '';
  const terminal = trace ? trace.status !== 'running' : direct ? direct.status !== 'running' : false;
  const [expanded, setExpanded] = useState<{ id: string; terminal: boolean; open: boolean } | null>(null);
  const open = expanded?.id === identity && expanded.terminal === terminal && expanded.open;
  const regionId = useId();
  if (!identity) return null;
  const tasks = Object.values(trace?.tasks || {});
  const activeTasks = tasks.filter((task) => !task.completion && ['running', 'repairing'].includes(task.status));
  const completed = tasks.filter((task) => taskDisplayStatus(task, trace) === 'completed').length;
  const label = trace
    ? reportIsDelivered(trace.report)
      ? '已交付'
      : trace.status === 'completed' || trace.status === 'partial'
        ? '分析已完成'
        : trace.status === 'failed'
          ? '分析未完成'
          : activeTasks.length
            ? activeTasks
                .slice(0, 2)
                .map((task) => task.spec.purpose)
                .join('、') + (activeTasks.length > 2 ? `等 ${activeTasks.length} 项任务` : '')
            : trace.current_stage || '分析进行中'
    : direct?.status === 'failed'
      ? '查询未成功'
      : direct?.status === 'completed'
        ? '查询记录已返回'
        : direct?.phase === 'knowledge'
          ? '正在核对业务知识'
          : '正在查询数据';
  return (
    <section className="wo-progress" aria-label="执行过程">
      <button
        className="wo-progress-bar"
        type="button"
        aria-expanded={Boolean(open)}
        aria-controls={regionId}
        onClick={() => setExpanded({ id: identity, terminal, open: !open })}
      >
        <strong>执行过程</strong>
        <span className="wo-progress-preview" role="status" aria-live="polite">
          {!terminal ? (
            <LoaderCircle size={15} className="wo-progress-spinner" aria-label="执行中" />
          ) : (trace?.status === 'failed' && !reportIsDelivered(trace.report)) || direct?.status === 'failed' ? (
            <CircleAlert size={15} />
          ) : (
            <CheckCircle2 size={15} />
          )}
          <span>{label}</span>
        </span>
        {tasks.length > 0 && (
          <small>
            {completed}/{tasks.length} 已完成
          </small>
        )}
        {open ? <ChevronUp size={15} /> : <ChevronDown size={15} />}
      </button>
      <AnimatedDisclosure open={Boolean(open)} id={regionId}>
        <WorkflowOverview trace={trace} direct={direct} />
      </AnimatedDisclosure>
    </section>
  );
}

/** Responsive HTML nodes with decorative dependency lines; no graph canvas controls. */
export function WorkflowOverview({ trace, direct }: { trace?: TaskTrace; direct?: DirectDataWork | null }) {
  const model = useMemo(() => buildWorkflowOverview(trace, direct), [trace, direct]);
  const levels = useMemo(() => workflowLevels(model), [model]);
  const [selection, setSelection] = useState('');
  const [connectors, setConnectors] = useState<Connector[]>([]);
  const root = useRef<HTMLDivElement>(null);
  const nodeRefs = useRef(new Map<string, HTMLButtonElement>());
  const arrowId = useId().replace(/:/g, '');
  const identity = trace?.analysis_id || direct?.id || '';
  useLayoutEffect(() => {
    const element = root.current;
    if (!element) return;
    const measure = () => {
      const bounds = element.getBoundingClientRect();
      const paths = model.edges.flatMap((edge) => {
        const from = nodeRefs.current.get(edge.source)?.getBoundingClientRect();
        const to = nodeRefs.current.get(edge.target)?.getBoundingClientRect();
        if (!from || !to) return [];
        const x1 = from.right - bounds.left,
          y1 = from.top + from.height / 2 - bounds.top;
        const x2 = to.left - bounds.left - 3,
          y2 = to.top + to.height / 2 - bounds.top;
        const mid = x1 + (x2 - x1) / 2;
        return [
          {
            id: edge.id,
            path: `M ${x1} ${y1} C ${mid} ${y1}, ${mid} ${y2}, ${x2} ${y2}`,
            running: model.nodes.find((node) => node.id === edge.target)?.status === 'running',
          },
        ];
      });
      setConnectors((previous) =>
        previous.length === paths.length &&
        previous.every(
          (item, index) =>
            item.id === paths[index].id && item.path === paths[index].path && item.running === paths[index].running,
        )
          ? previous
          : paths,
      );
    };
    measure();
    if (typeof ResizeObserver === 'undefined') return;
    const observer = new ResizeObserver(measure);
    observer.observe(element);
    nodeRefs.current.forEach((node) => observer.observe(node));
    return () => observer.disconnect();
  }, [model, levels]);
  const layoutRevision = levels.map((level) => level.map((node) => `${node.id}:${node.label}`).join(',')).join('|');
  useNodeLayoutMotion(root, layoutRevision, identity);
  if (!identity || !model.nodes.length) return null;
  const openNode = (node: WorkflowNode) => {
    setSelection(node.id);
    window.dispatchEvent(
      new CustomEvent('dataswarm:analysis-workbench', { detail: { id: identity, tab: node.tab, taskId: node.taskId } }),
    );
  };
  return (
    <section className="wo-overview" aria-label="分析流程总览" data-testid="analysis-workflow-overview">
      <div className="wo-diagram" ref={root} style={{ '--wo-levels': levels.length } as CSSProperties}>
        <svg className="wo-connectors" aria-hidden="true">
          <defs>
            <marker id={arrowId} markerWidth="5" markerHeight="5" refX="4" refY="2.5" orient="auto">
              <path d="M0 0 L5 2.5 L0 5" fill="currentColor" />
            </marker>
          </defs>
          {connectors.map((edge) => (
            <path
              key={edge.id}
              d={edge.path}
              markerEnd={`url(#${arrowId})`}
              className={edge.running ? 'wo-edge-running' : ''}
            />
          ))}
        </svg>
        {levels.flatMap((level, index) =>
          level.map((node, row) => (
            <button
              type="button"
              key={node.id}
              data-motion-id={node.id}
              style={{
                gridColumn: index + 1,
                gridRow: level.length === 1 ? `1 / span ${Math.max(...levels.map((items) => items.length))}` : row + 1,
                alignSelf: 'center',
              }}
              ref={(element) => {
                if (element) nodeRefs.current.set(node.id, element);
                else nodeRefs.current.delete(node.id);
              }}
              className={`wo-node wo-node--${node.status}${selection === node.id ? ' selected' : ''}`}
              aria-label={`${node.label}，${node.id === 'delivery' && node.status === 'completed' ? '已交付' : statuses[node.status]}，查看详情`}
              onClick={() => openNode(node)}
            >
              <span className="wo-node-status">
                <i />
                {node.id === 'delivery' && node.status === 'completed' ? '已交付' : statuses[node.status]}
              </span>
              <strong>
                <ProgressiveText text={node.label} />
              </strong>
            </button>
          )),
        )}
      </div>
      <footer>分支表示并行任务 · 点击节点，在右侧查看详情</footer>
      {model.warnings.map((warning) => (
        <p className="wo-warning" key={warning}>
          {warning}
        </p>
      ))}
    </section>
  );
}
