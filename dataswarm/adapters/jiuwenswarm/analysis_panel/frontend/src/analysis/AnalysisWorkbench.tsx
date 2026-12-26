// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
import { useEffect, useState, useRef, type ReactNode } from 'react';
import {
  BookOpen,
  Code2,
  GitBranch,
  ListChecks,
  Maximize2,
  PanelRightOpen,
  X,
  ArrowUpRight,
  ArrowLeft,
  ArrowRight,
  Copy,
  FileCheck2,
} from 'lucide-react';
import type { TaskTrace, TaskRecord } from './taskTraceModel';
import {
  analysisStatusLabel,
  reportStatusLabel,
  taskDisplayStatus,
  taskStatusLabel,
} from './taskTraceModel';
import { semanticPath } from './links';
import {
  latestQueryFeedback,
  directDataWork,
  readable,
  record,
  records,
  taskResults,
  registrationExpired,
  preferredTrace,
  sqlCount,
  workflowTab,
  type WorkbenchTab,
} from './workbenchModel';
import type { Message, ToolExecution } from './types';
import './analysisWorkbench.css';
import { ContextTables } from './ContextTables';
import { WorkflowProgress } from './WorkflowOverview';
import {
  useContentMotion,
  useArrivalMotion,
  useWorkbenchBottomFollow,
  useAddedContentMotion,
  WorkbenchDetails,
} from './motion';
import { ProgressiveText, ProgressiveTextScope } from './ProgressiveText';
import { terminalTaskIssue, isInternalAnalysisFeedback, safeAnalysisText } from './presentation';
import { ResultPreview } from './ResultPreview';
import { KnowledgeArrival } from './KnowledgeArrival';
import { useFollowTab } from './useFollowTab';

const tabs: [WorkbenchTab, string][] = [
  ['intent', '理解'],
  ['knowledge', '知识'],
  ['tasks', '任务'],
  ['sql', 'SQL'],
];
export function AnalysisWorkbench({
  isActive,
  traces,
  error,
  messages,
  executions,
  placement = 'card',
  embedded = false,
  request,
  live: isLive = true,
  liveSince = 0,
}: {
  isActive: boolean;
  traces: TaskTrace[];
  error: string;
  messages: Message[];
  executions: ToolExecution[];
  placement?: 'card' | 'panel' | 'entry';
  embedded?: boolean;
  request?: { id: string; tab: WorkbenchTab; taskId?: string } | null;
  live?: boolean;
  liveSince?: number;
}) {
  const [chosen, setChosen] = useState<{ id: string; turn: string } | null>(null);
  const direct = directDataWork(messages, executions);
  const latestUser = [...messages].reverse().find((message) => message.role === 'user');
  const relevant = traces.filter(
    (item) =>
      item.status === 'running' ||
      !latestUser ||
      Date.parse(item.created_at) >= Date.parse(latestUser.timestamp) - 1000,
  );
  const trace =
    placement === 'card' || placement === 'entry'
      ? traces[0]
      : ((chosen?.turn === (latestUser?.id || '')
          ? traces.find((item) => item.analysis_id === chosen.id)
          : undefined) ??
        preferredTrace(relevant) ??
        (!latestUser && !direct ? traces[0] : undefined));
  const fallback = trace ? null : latestQueryFeedback(messages, executions);
  const query =
    !trace && direct
      ? {
          id: direct.id,
          sql: direct.sql,
          success: direct.status !== 'failed',
          label: direct.status === 'running' ? '正在查询' : '直接取数',
        }
      : fallback;
  const identity = trace?.analysis_id || query?.id || '';
  // The final response may end processing before the last polling result arrives.
  // Let first-arrival reveals finish in this visit; revisiting starts from a saved snapshot.
  const liveVisit = useRef<{ id: string; live: boolean }>({ id: '', live: false });
  const startedAt = trace?.created_at || latestUser?.timestamp;
  const newInVisit = liveSince > 0 && Boolean(startedAt && Date.parse(startedAt) > liveSince);
  const live = (isLive && (!trace || (trace.status === 'running' && !registrationExpired(trace)))) ||
    newInVisit || (liveVisit.current.id === identity && liveVisit.current.live);
  liveVisit.current = { id: identity, live };
  const initial = useRef<{ id: string; baseline: Set<string>; restored: boolean } | null>(null);
  if (initial.current?.id !== identity) {
    const restored = !live || (liveSince > 0 && (!startedAt || Date.parse(startedAt) <= liveSince));
    const baseline = new Set<string>(['未记录']);
    const collect = (value: unknown) => {
      if (typeof value === 'string') {
        baseline.add(value);
        if (value.length > 100) baseline.add(`${value.slice(0, 100)}…`);
      } else if (value && typeof value === 'object') {
        baseline.add(readable(value));
        baseline.add(JSON.stringify(value));
        Object.values(value).forEach(collect);
      }
    };
    if (restored) {
      collect(trace);
      collect(direct);
      collect(query);
      baseline.add(`范围与条件：${readable(trace?.intent?.conditions)}`);
    }
    initial.current = { id: identity, baseline, restored };
  }
  const baseline = initial.current.baseline;
  const restored = initial.current.restored;
  // The standalone panel has no chat message stream; delivered artifacts are previewed in-page.
  const deliveredFiles: { id: string }[] = [];
  const [closed, setClosed] = useState('');
  const [manual, setManual] = useState<{ id: string; tab: WorkbenchTab } | null>(null);
  const [taskId, setTaskId] = useState('');
  const automatic = trace ? workflowTab(trace) : direct?.phase === 'knowledge' ? 'knowledge' : 'tasks';
  const open = Boolean(identity && closed !== identity);
  const tab = useFollowTab(
    identity,
    automatic,
    manual?.id === identity ? manual.tab : undefined,
    placement === 'panel' && isActive && open && live && !restored,
    trace && newInVisit ? 'intent' : automatic,
  );
  const selectTab = (next: WorkbenchTab) => {
    if (next === 'sql' && taskId && trace?.tasks?.[taskId] && !taskResults(trace.tasks[taskId]).some((r) => r.sql)) {
      setTaskId('');
    }
    setManual({ id: identity, tab: next });
  };
  const bodyRef = useRef<HTMLDivElement>(null);
  const arrivalRef = useRef<HTMLElement>(null);
  useArrivalMotion(arrivalRef, Boolean(trace || query) && live && !restored);
  useContentMotion(bodyRef, `${identity}:${tab}:${tab === 'tasks' || tab === 'sql' ? taskId : ''}`, true);
  useWorkbenchBottomFollow(bodyRef, `${identity}:${tab}:${taskId}`, live);
  useAddedContentMotion(arrivalRef, live && restored, identity);
  useAddedContentMotion(bodyRef, live && restored, identity);
  useEffect(() => {
    if (!request) return;
    setChosen({ id: request.id, turn: latestUser?.id || '' });
    setManual({ id: request.id, tab: request.tab });
    setTaskId(request.taskId || '');
  }, [request, latestUser?.id]);
  const showPanel = (next: WorkbenchTab, selectedTask = '') => {
    setClosed('');
    setManual({ id: identity, tab: next });
    setTaskId(selectedTask);
  };
  if (!trace && !query) return null;
  if (placement === 'card')
    return (
      <section
        ref={arrivalRef}
        className="aw-card"
        aria-label="数据工作进度"
        data-aw-motion={live ? 'live' : 'static'}
        data-aw-initial={restored ? 'restored' : 'new'}
      >
        <ProgressiveTextScope identity={`turn:${latestUser?.id || identity}`} enabled={live} baseline={baseline}>
          <header>
            <span className="aw-running">
              <GitBranch size={15} />
              {trace?.status === 'running'
                ? trace.current_stage
                : trace
                  ? analysisStatusLabel(trace)
                  : direct?.status === 'running'
                    ? '正在处理取数请求'
                    : query?.success
                      ? '查询结果已记录'
                      : '查询未成功'}
            </span>
            <button onClick={() => showPanel(automatic)}>
              查看工作台 <ArrowUpRight size={13} />
            </button>
          </header>
          {trace ? (
            <>
              <div className="aw-understanding">
                <div className="aw-between">
                  <strong>问题理解</strong>
                  <button className="aw-text-button" onClick={() => showPanel('intent')}>
                    查看依据 <ArrowUpRight size={13} />
                  </button>
                </div>
                <p>
                  <ProgressiveText text={String(trace.intent?.question_std || trace.question)} />
                </p>
                <div className="aw-intent-tags">
                  <span className="aw-intent-tags-label">任务类型</span>
                  <span className="aw-intent-tag">{intentLabel(trace.intent?.intent)}</span>
                  {records(trace.intent?.mentions).length > 0 && <span className="aw-intent-tags-label">识别概念</span>}
                  {records(trace.intent?.mentions).map((mention, index) => (
                    <span className="aw-intent-tag" key={index}>
                      {String(mention.text || '')}
                    </span>
                  ))}
                </div>
                {Array.isArray(trace.intent?.goals) && trace.intent.goals.length > 0 && (
                  <div className="aw-intent-goals">
                    <span>要回答</span>
                    <ul>
                      {trace.intent.goals.map((goal, index) => (
                        <li key={index}>
                          <ProgressiveText text={readable(goal)} />
                        </li>
                      ))}
                    </ul>
                  </div>
                )}
                {Boolean(trace.intent?.conditions) && Object.keys(record(trace.intent?.conditions)).length > 0 && (
                  <p className="aw-intent-conditions">
                    <ProgressiveText text={`范围与条件：${readable(trace.intent?.conditions)}`} />
                  </p>
                )}
              </div>
              <div className="aw-chips">
                <button onClick={() => showPanel('intent')}>
                  <ListChecks size={12} />
                  问题与范围
                </button>
                <button onClick={() => showPanel('knowledge')}>
                  <BookOpen size={12} />
                  业务知识
                </button>
                <button onClick={() => showPanel('sql')}>
                  <Code2 size={12} />
                  SQL 与证据
                </button>
              </div>
              <WorkflowProgress trace={trace} />
              <div className="aw-task-list" aria-label="子任务与详情入口">
                {Object.entries(trace.tasks ?? {}).map(([id, task]) => (
                  <button
                    type="button"
                    key={id}
                    onClick={() => showPanel('tasks', id)}
                    aria-label={`${task.spec.purpose}，查看详情`}
                  >
                    <span>
                      <b>
                        <ProgressiveText text={task.spec.purpose} inline />
                      </b>
                    </span>
                    <em>{taskStatusLabel(taskDisplayStatus(task, trace))}</em>
                    <span className="aw-task-detail-link">
                      查看详情 <ArrowUpRight size={13} />
                    </span>
                  </button>
                ))}
              </div>
              {trace.status === 'running' && trace.current_answer?.summary && (
                <div className="aw-checkpoint">
                  <div className="aw-between">
                    <strong>阶段判断</strong>
                    <button className="aw-text-button" onClick={() => showPanel('tasks')}>
                      查看完整判断 <ArrowUpRight size={13} />
                    </button>
                  </div>
                  <p>
                    <ProgressiveText
                      text={safeAnalysisText(
                        trace.current_answer.summary.length > 100
                          ? `${trace.current_answer.summary.slice(0, 100)}…`
                          : trace.current_answer.summary,
                      )}
                    />
                  </p>
                  <small>分析进行中，后续结果可能修正。</small>
                </div>
              )}
              {trace.report && (
                <div className="aw-report-delivery">
                  <div className="aw-between">
                    <span className="aw-badge">{reportStatusLabel(trace.report)}</span>
                    <FileCheck2 size={20} />
                  </div>
                  <h3>分析交付</h3>
                  <p>
                    {deliveredFiles.length
                      ? `${deliveredFiles.length} 份产物可查看；结论见本轮正式回复。`
                      : '结论与建议见本轮正式回复。'}
                  </p>
                  <footer>
                    <span>
                      {trace.report.delivery_status === 'sent'
                        ? '报告已发送'
                        : trace.report.delivery_status === 'rendered'
                          ? '已生成，等待发送'
                          : '尚未确认发送'}
                    </span>
                    <button
                      onClick={() =>
                        deliveredFiles.length
                          ? window.dispatchEvent(
                              new CustomEvent('dataswarm:analysis-artifacts', {
                                detail: { artifactId: deliveredFiles[0].id },
                              }),
                            )
                          : showPanel('tasks')
                      }
                    >
                      {deliveredFiles.length ? '打开产物' : '查看交付与证据'} <ArrowUpRight size={13} />
                    </button>
                  </footer>
                </div>
              )}
            </>
          ) : (
            <>
              <div className="aw-understanding">
                <strong>问题理解</strong>
                <p>
                  <ProgressiveText text={direct?.question || query?.label || ''} />
                </p>
                <span className="aw-badge">直接取数</span>
                <p>根据当前问题核对业务资料，再查询所需数据。</p>
              </div>
              <div className="aw-chips">
                <button onClick={() => showPanel('knowledge')}>
                  <BookOpen size={12} />
                  取数使用的资料
                </button>
                <button onClick={() => showPanel('sql')}>
                  <Code2 size={12} />
                  SQL 与结果
                </button>
              </div>
              <WorkflowProgress direct={direct} />
            </>
          )}
          {error && <p className="aw-muted">进度更新暂时延迟，已保留最近一次记录。</p>}
        </ProgressiveTextScope>
      </section>
    );
  if (placement === 'entry') {
    const entries = Object.entries(trace?.tasks ?? {});
    const done = entries.filter(([, task]) => taskDisplayStatus(task, trace) === 'completed').length;
    const stage = trace
      ? trace.status === 'running'
        ? trace.current_stage || taskStatusLabel(trace.status)
        : analysisStatusLabel(trace)
      : direct?.status === 'running'
        ? '正在处理取数请求'
        : query?.success
          ? '查询结果已记录'
          : '查询未成功';
    return (
      <div
        className="aw-entry"
        data-testid="analysis-entry-card"
        data-aw-motion={live ? 'live' : 'static'}
        data-aw-initial={restored ? 'restored' : 'new'}
      >
        <div className="aw-entry-head">
          <BookOpen size={16} aria-hidden="true" />
          <strong>分析依据</strong>
          <button type="button" aria-label="展开分析依据" onClick={() => showPanel(automatic)}>
            <Maximize2 size={12} aria-hidden="true" />
          </button>
        </div>
        <button type="button" className="aw-entry-body" onClick={() => showPanel(automatic)}>
          <span className="aw-badge">{stage}</span>
          <span className="aw-entry-question">
            {String(trace?.intent?.question_std || trace?.question || direct?.question || query?.label || '')}
          </span>
          <span className="aw-entry-progress">
            <span className="aw-entry-progress-bar">
              <span style={{ width: entries.length ? `${Math.round((done / entries.length) * 100)}%` : '0%' }} />
            </span>
            <small>{entries.length ? `${done}/${entries.length} 个子任务已完成` : '当前暂无任务'}</small>
          </span>
          <span className="aw-entry-cta">查看问题、知识与 SQL →</span>
        </button>
      </div>
    );
  }
  if (!open && !embedded)
    return (
      <button className="aw-reopen" onClick={() => setClosed('')}>
        <PanelRightOpen size={15} />
        分析依据
      </button>
    );
  return (
    <aside
      className={`aw-panel${embedded ? ' aw-panel--embedded' : ''}`}
      aria-label="本次分析的依据"
      data-aw-motion={live ? 'live' : 'static'}
      data-aw-initial={restored ? 'restored' : 'new'}
    >
      <header>
        <strong>分析依据</strong>
        <button className={`aw-follow ${manual?.id !== identity ? 'active' : ''}`} onClick={() => setManual(null)}>
          跟随进度
        </button>
        {!embedded && (
          <button aria-label="收起工作台" onClick={() => setClosed(identity)}>
            <X size={16} />
          </button>
        )}
      </header>
      <div className="aw-stage">
        {trace && registrationExpired(trace) ? '仅登记问题' : trace?.current_stage || '数据查询'}
        <span>{trace ? `任务 ${trace.completed_tasks}/${trace.task_count} · SQL ${sqlCount(trace)} 条` : '直接取数'}</span>
      </div>
      {traces.length > 1 && (
        <select
          className="aw-history"
          aria-label="分析记录"
          value={trace?.analysis_id}
          onChange={(event) => {
            setChosen({ id: event.target.value, turn: latestUser?.id || '' });
            setManual(null);
            setTaskId('');
          }}
        >
          {traces.map((item) => (
            <option key={item.analysis_id} value={item.analysis_id}>
              {registrationExpired(item) ? '仅登记问题' : analysisStatusLabel(item)} · {item.question}
            </option>
          ))}
        </select>
      )}
      {trace && traces[0] && traces[0] !== trace && registrationExpired(traces[0]) && (
        <div className="aw-history-note">最新问题仅完成登记，当前显示所选历史分析。</div>
      )}
      <div className="aw-tabs" role="tablist">
        {tabs.map(([key, label]) => (
          <button
            role="tab"
            aria-selected={tab === key}
            className={tab === key ? 'active' : ''}
            key={key}
            onClick={() => selectTab(key)}
          >
            {label}
          </button>
        ))}
      </div>
      <div className="aw-body" ref={bodyRef}>
        <div className="aw-body-content" key={identity}>
          <ProgressiveTextScope identity={identity} enabled={live} baseline={baseline}>
            {error && <p className="aw-warning">{error}，下面为最近保存的内容。</p>}
            {trace && registrationExpired(trace) ? (
              <>
                <h3>{trace.question}</h3>
                <p>这条记录在分析时限内只登记了问题，未生成分析依据。{traces.length > 1 && '可在上方切换分析记录。'}</p>
              </>
            ) : trace ? (
              <>
                {tab === 'intent' && <Intent trace={trace} />}
                {tab === 'knowledge' && <Knowledge trace={trace} />}
                {(tab === 'tasks' || tab === 'sql') && (
                  <Tasks trace={trace} sql={tab === 'sql'} taskId={taskId} onSelect={setTaskId} />
                )}
              </>
            ) : tab === 'sql' || tab === 'tasks' ? (
              <>
                <h3>直接取数</h3>
                {tab === 'sql' && (
                  <>
                    <p>以下为本轮工具实际返回的查询。</p>
                    {query?.sql ? <SQL sql={query.sql} /> : <p className="aw-muted">尚未保存 SQL，不显示推测语句。</p>}
                  </>
                )}
                <p className="aw-warning">
                  {direct?.status === 'running'
                    ? '正在执行，尚未交付结果。'
                    : query?.success
                      ? '查询工具已返回，业务适用性仍以最终回答为准。'
                      : '本次工具返回失败，不当作空数据或零值。'}
                </p>
                {direct?.rowCount != null && <p>返回 {direct.rowCount} 行。</p>}
                {direct?.limitations
                  .filter((limitation) => !isInternalAnalysisFeedback(limitation))
                  .map((limitation, index) => (
                    <p className="aw-warning" key={index}>
                      {limitation}
                    </p>
                  ))}
              </>
            ) : tab === 'knowledge' && direct?.context ? (
              <Knowledge contextsOverride={[direct.context]} />
            ) : tab === 'intent' && direct ? (
              <>
                <h3>直接取数</h3>
                <p>
                  <ProgressiveText text={direct.question} />
                </p>
                <p>按本轮实际取数工具展示进度，不创建完整分析任务。</p>
              </>
            ) : (
              <p className="aw-muted">这次直接取数没有记录该部分资料。</p>
            )}
          </ProgressiveTextScope>
        </div>
      </div>
    </aside>
  );
}

function Intent({ trace }: { trace: TaskTrace }) {
  const intent = trace.intent ?? {};
  const labels: Record<string, string> = {
    lookup: '直接取数',
    analysis: '业务分析',
    diagnosis: '原因诊断',
    exploration: '探索分析',
    computation: '数据计算',
    report_only: '整理报告',
  };
  return (
    <>
      <span className="aw-eyebrow">问题与范围</span>
      <h3>{labels[String(intent.intent)] || '理解当前问题'}</h3>
      <p>
        <ProgressiveText text={String(intent.question_std || trace.question)} />
      </p>
      {!trace.intent && <p className="aw-muted">正在核对业务知识，随后明确分析目标与计划。</p>}
      <h4>要回答的问题</h4>
      {Array.isArray(intent.goals) &&
        intent.goals.map((goal, index) => (
          <div className="aw-item" key={index}>
            <ProgressiveText text={readable(goal)} />
          </div>
        ))}
      <h4>采用的条件</h4>
      <div className="aw-item">
        <ProgressiveText text={readable(intent.conditions)} />
      </div>
      <h4>假设与待核实内容</h4>
      <p>
        <ProgressiveText text={readable(intent.unknowns || intent.defaults)} />
      </p>
      {Object.entries(trace.assumptions ?? {}).map(([id, a]) => (
        <div className="aw-item" key={id}>
          <b>{a.issue}</b>
          <p>
            <ProgressiveText text={a.selected} />
          </p>
          <small>
            <ProgressiveText text={a.reason} />
          </small>
        </div>
      ))}
    </>
  );
}
function intentLabel(value: unknown): string {
  return (
    (
      {
        lookup: '直接取数',
        analysis: '业务分析',
        diagnosis: '原因诊断',
        exploration: '探索分析',
        computation: '数据计算',
        report_only: '整理报告',
      } as Record<string, string>
    )[String(value)] || '理解问题'
  );
}

/** Page long knowledge lists instead of stacking every item, sharing the table pager style. */
function PagedList<T>({
  items,
  pageSize,
  label,
  children,
}: {
  items: T[];
  pageSize: number;
  label: string;
  children: (item: T) => ReactNode;
}) {
  const [page, setPage] = useState(1);
  const pages = Math.max(1, Math.ceil(items.length / pageSize));
  const activePage = Math.min(page, pages);
  return (
    <>
      {items.slice((activePage - 1) * pageSize, activePage * pageSize).map((item) => children(item))}
      {pages > 1 && (
        <div className="aw-context-pager">
          <span>共 {items.length} 项</span>
          <div>
            <button aria-label={`${label}上一页`} disabled={activePage === 1} onClick={() => setPage(activePage - 1)}>
              <ArrowLeft size={13} />
            </button>
            <span>
              {activePage} / {pages}
            </span>
            <button
              aria-label={`${label}下一页`}
              disabled={activePage === pages}
              onClick={() => setPage(activePage + 1)}
            >
              <ArrowRight size={13} />
            </button>
          </div>
        </div>
      )}
    </>
  );
}
function Knowledge({ trace, contextsOverride }: { trace?: TaskTrace; contextsOverride?: Record<string, unknown>[] }) {
  const contexts =
    contextsOverride ??
    [trace?.context, ...Object.values(trace?.tasks ?? {}).map((task) => task.context)].filter(Boolean);
  const metrics = new Map<string, { item: Record<string, unknown>; adopted: boolean }>();
  const knowledge = new Map<string, Record<string, unknown>>();
  const fields = new Map<string, Record<string, unknown>>();
  const terms = new Map<string, Record<string, unknown>>();
  const selectedMetrics = new Set(
    Object.values(trace?.tasks || {}).flatMap((task) => task.spec.selected_metrics || []),
  );
  for (const context of contexts) {
    const packs = record(context?.packs);
    for (const item of records(packs.glossary)) terms.set(String(item.term_id), item);
    for (const key of ['metrics_candidates', 'metrics_selected'])
      for (const item of records(packs[key])) {
        const id = String(item.metric_key);
        metrics.set(id, {
          item,
          adopted: key === 'metrics_selected' || selectedMetrics.has(id) || metrics.get(id)?.adopted === true,
        });
      }
    for (const item of [...records(packs.knowledge_rules), ...records(packs.knowledge_assets)])
      knowledge.set(String(item.asset_id), item);
    for (const table of records(packs.schema_tables))
      for (const column of records(table.columns))
        if (column.field_context || column.value_candidates)
          fields.set(String(column.node_id || `${table.table_id}.${column.name}`), { ...column, table: table.table });
  }
  return (
    <>
      <span className="aw-eyebrow">知识、口径与资料</span>
      <h3>本次分析参考的资料</h3>
      <ContextTables contexts={contexts} workspaceId={trace?.workspace_id || ''} />
      {metrics.size > 0 && <h4>指标 · {metrics.size} 项</h4>}
      <PagedList items={[...metrics]} pageSize={5} label="指标">
        {([id, { item, adopted }]) => (
          <KnowledgeArrival className="aw-item" key={id} identity={`metric:${id}`} snapshot={item}>
            <div className="aw-between">
              <b>
                <ProgressiveText text={String(item.display_name || id)} itemKey={`metric:${id}:title`} />
              </b>
              <span className="aw-badge">{adopted ? '规划已采用' : '指标候选'}</span>
            </div>
            <p>
              <ProgressiveText text={String(item.description || item.formula_summary || '已发布指标定义')} />
            </p>
            <a href={semanticPath('graph', '', `metric:${id}`)} target="_blank" rel="noreferrer">
              查看当前定义 <ArrowUpRight size={11} />
            </a>
            <small>本次记录版本：{String(item.revision_id || '未记录')}</small>
          </KnowledgeArrival>
        )}
      </PagedList>
      {terms.size > 0 && <h4>术语 · {terms.size} 项</h4>}
      <PagedList items={[...terms]} pageSize={5} label="术语">
        {([id, item]) => (
          <KnowledgeArrival className="aw-item" key={id} identity={`term:${id}`} snapshot={item}>
            <b>
              <ProgressiveText text={String(item.name)} itemKey={`term:${id}:title`} />
            </b>
            <p>
              <ProgressiveText text={String(item.definition || '')} />
            </p>
            <small>术语参考</small>
          </KnowledgeArrival>
        )}
      </PagedList>
      {knowledge.size > 0 && <h4>知识材料 · {knowledge.size} 项</h4>}
      <PagedList items={[...knowledge]} pageSize={5} label="材料">
        {([id, item]) => (
          <KnowledgeArrival className="aw-item" key={id} identity={`asset:${id}`} snapshot={item}>
            <b>
              <ProgressiveText text={String(item.title || '业务知识')} itemKey={`asset:${id}:title`} />
            </b>
            <p>
              <ProgressiveText text={String(item.content || '')} />
            </p>
            <small>
              {item.asset_type === 'rule' ? '适用规则材料' : '参考材料'} · 版本 {String(item.revision || '未记录')}
            </small>
            <a href={semanticPath('documents')} target="_blank" rel="noreferrer">
              查看资料库 <ArrowUpRight size={11} />
            </a>
          </KnowledgeArrival>
        )}
      </PagedList>
      {!metrics.size && !knowledge.size && !fields.size && !terms.size &&
        !contexts.some((context) => records(record(context?.packs).schema_tables).length) && (
        <p className="aw-muted">尚未保存知识材料。</p>
      )}
    </>
  );
}
function Tasks({
  trace,
  sql,
  taskId,
  onSelect,
}: {
  trace: TaskTrace;
  sql: boolean;
  taskId: string;
  onSelect: (id: string) => void;
}) {
  const entries = Object.entries(trace.tasks ?? {});
  const selected =
    entries.find(([id]) => id === taskId) ??
    (sql ? entries.find(([, item]) => taskResults(item).some((r) => r.sql?.trim())) : undefined) ??
    entries.find(([, item]) => item.status === 'running') ?? entries[0];
  const task: TaskRecord | undefined = selected?.[1];
  return (
    <>
      <span className="aw-eyebrow">{sql ? '查询与计算依据' : '子任务交付'}</span>
      <h3>{sql ? `已记录 ${sqlCount(trace)} 条 SQL` : `已完成 ${trace.completed_tasks} / ${trace.task_count} 个子任务`}</h3>
      {!sql && trace.current_answer?.summary && (
        <WorkbenchDetails title="阶段判断 · 分析过程中的记录">
          <p>
            <ProgressiveText text={safeAnalysisText(trace.current_answer.summary)} />
          </p>
          {trace.current_answer.remaining_questions?.map((question, index) => (
            <p className="aw-warning" key={index}>
              <ProgressiveText text={safeAnalysisText(question)} />
            </p>
          ))}
        </WorkbenchDetails>
      )}
      <div className="aw-task-tabs">
        {entries.map(([id, item]) => (
          <button key={id} className={selected?.[0] === id ? 'active' : ''} onClick={() => onSelect(id)}>
            <ProgressiveText text={item.spec.purpose} inline />
            {sql && entries.length > 1 && ` · ${taskResults(item).filter((result) => result.sql?.trim()).length} 条 SQL`}
          </button>
        ))}
      </div>
      {task ? (
        <>
          <span className="aw-badge">{taskStatusLabel(taskDisplayStatus(task, trace))}</span>
          <h4>
            <ProgressiveText text={task.spec.purpose} />
          </h4>
          <p>
            <ProgressiveText text={task.spec.query_text} />
          </p>
          <div className="aw-item">
            <div className="aw-between">
              <span>负责人</span>
              <span>取数助手</span>
            </div>
            <div className="aw-between">
              <span>前置任务</span>
              <span>
                {task.spec.depends_on?.length
                  ? task.spec.depends_on.map((id) => trace.tasks?.[id]?.spec.purpose || '关联任务').join('、')
                  : '无'}
              </span>
            </div>
          </div>
          {terminalTaskIssue(taskDisplayStatus(task, trace), task.completion?.status) && (
            <div className="aw-warning">
              {terminalTaskIssue(taskDisplayStatus(task, trace), task.completion?.status)}
            </div>
          )}
          {!sql && (
            <>
              <h4>交付说明</h4>
              <p>
                {task.completion?.summary ? (
                  <ProgressiveText
                    text={safeAnalysisText(task.completion.summary)}
                    itemKey={`task:${selected?.[0]}:completion`}
                  />
                ) : (
                  '尚未提交完成说明。查询成功后仍可能需要核对与整理。'
                )}
              </p>
              {task.completion?.remaining_questions?.map((question, index) => (
                <div className="aw-warning" key={index}>
                  <ProgressiveText text={safeAnalysisText(question)} />
                </div>
              ))}
            </>
          )}
          {taskResults(task).map((result, index) => (
            <div className="aw-item" key={result.evidence_id || index}>
              <div className="aw-between">
                <b>
                  {result.kind === 'computation'
                    ? '计算结果'
                    : result.kind === 'reuse'
                      ? '复用结果'
                      : `查询结果 ${index + 1}`}
                </b>
                <small>{result.row_count == null ? '' : `${result.row_count} 行`}</small>
              </div>
              {sql && result.sql && <SQL sql={result.sql} />}
              {!sql && result.preview_rows?.length ? (
                <ResultPreview
                  rows={result.preview_rows}
                  identity={`${selected?.[0]}:${result.evidence_id || index}`}
                />
              ) : null}
              {sql && result.kind === 'computation' && <p>输入证据：{readable(result.input_evidence_refs)}</p>}
              {result.limitations?.map((limitation, i) => (
                <p key={i} className="aw-warning">
                  {safeAnalysisText(
                    (
                      {
                        truncated: '结果达到行数上限',
                        sample_truncated: '样本范围被截断',
                        materialize_truncated: '导出结果被截断',
                        input_scope_incomplete: '输入数据不完整',
                        input_scope_unknown: '输入数据范围未确认',
                      } as Record<string, string>
                    )[limitation] || limitation,
                  )}
                </p>
              ))}
              <small>证据：{result.evidence_id || '未记录'}</small>
            </div>
          ))}
          {!taskResults(task).length && <p className="aw-muted">尚无已保存结果。</p>}
        </>
      ) : (
        <p className="aw-muted">尚未提交任务计划。</p>
      )}
      {trace.report && (
        <div className="aw-item">
          <h4>最终交付</h4>
          <p>
            <ProgressiveText text={safeAnalysisText(trace.report.summary || taskStatusLabel(trace.report.status))} />
          </p>
          <small>
            {trace.report.delivery_status === 'sent'
              ? '报告已发送'
              : '发送状态：' + (trace.report.delivery_status || '未记录')}
          </small>
        </div>
      )}
    </>
  );
}
function SQL({ sql }: { sql: string }) {
  const [copied, setCopied] = useState(false);
  return (
    <div className="aw-sql">
      <div>
        <span>实际保存的 SQL</span>
        <button
          onClick={() => {
            void navigator.clipboard
              .writeText(sql)
              .then(() => setCopied(true))
              .catch(() => setCopied(false));
          }}
        >
          <Copy size={12} />
          {copied ? '已复制' : '复制'}
        </button>
      </div>
      <pre>
        <ProgressiveText text={sql} />
      </pre>
    </div>
  );
}
