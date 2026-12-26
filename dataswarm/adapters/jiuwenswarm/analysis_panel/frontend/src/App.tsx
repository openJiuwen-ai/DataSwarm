// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
import { AnalysisWorkbench } from './analysis/AnalysisWorkbench';
import { pageConfig } from './analysis/config';
import { useAnalysisWorkbench } from './analysis/useAnalysisWorkbench';
import './analysis/profile.css';

export function App() {
  const { sessionId } = pageConfig();
  const { traces, error } = useAnalysisWorkbench();
  const running = traces.some((trace) => trace.status === 'running');
  if (!sessionId) {
    return <main className="analysis-panel-page analysis-panel-empty">缺少会话标识，无法读取分析依据。</main>;
  }
  if (!traces.length) {
    return (
      <main className="analysis-panel-page analysis-panel-empty">
        {error || '当前会话还没有分析记录。'}
      </main>
    );
  }
  return (
    <main className="analysis-panel-page">
      <AnalysisWorkbench
        isActive
        traces={traces}
        error={error}
        messages={[]}
        executions={[]}
        placement="panel"
        embedded
        live={running}
        liveSince={0}
      />
    </main>
  );
}
