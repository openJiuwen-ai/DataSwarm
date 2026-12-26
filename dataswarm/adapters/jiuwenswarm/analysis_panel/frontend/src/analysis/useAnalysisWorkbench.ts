// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
import { useEffect, useState } from 'react';
import type { TaskTrace } from './taskTraceModel';
import { reconcileTraces } from './workbenchModel';
import { createAnalysisUpdates, matchesAnalysisUpdate } from './liveUpdates';
import { engineUrl, pageConfig } from './config';

export function useAnalysisWorkbench() {
  const { sessionId, workspaceId } = pageConfig();
  const [state, setState] = useState<{ traces: TaskTrace[]; error: string }>({ traces: [], error: '' });

  useEffect(() => {
    if (!sessionId) return undefined;
    let disposed = false;
    const revisions = new Map<string, number>();
    const controller = new AbortController();
    const refresh = async () => {
      const requestController = new AbortController();
      const cancelRequest = () => requestController.abort();
      controller.signal.addEventListener('abort', cancelRequest, { once: true });
      const timeout = setTimeout(cancelRequest, 12000);
      try {
        const params = new URLSearchParams({ session_id: sessionId });
        const response = await fetch(
          engineUrl(`/v1/workspaces/${encodeURIComponent(workspaceId)}/analyses?${params}`),
          {
            signal: requestController.signal,
            cache: 'no-store',
            headers: { Accept: 'application/json' },
          },
        );
        if (!response.ok) throw new Error('分析进度暂时无法更新');
        const result = (await response.json()) as { data?: { items?: TaskTrace[] } };
        const sessions = (result.data?.items ?? []).filter(
          (trace) => (!trace.session_id || trace.session_id === sessionId)
            && (!trace.workspace_id || trace.workspace_id === workspaceId),
        );
        for (const trace of sessions) {
          revisions.set(trace.analysis_id, Math.max(revisions.get(trace.analysis_id) ?? -1, trace.revision ?? 0));
        }
        if (!disposed) {
          setState((previous) => {
            const traces = reconcileTraces(previous.traces, sessions);
            if (previous.traces === traces && !previous.error) return previous;
            return { traces, error: '' };
          });
        }
      } catch {
        if (!disposed) {
          setState((previous) => ({ ...previous, error: '进度更新暂时延迟，已保留最近一次记录。' }));
        }
        throw new Error('analysis refresh failed');
      } finally {
        clearTimeout(timeout);
        controller.signal.removeEventListener('abort', cancelRequest);
      }
    };
    const updates = createAnalysisUpdates(refresh, true);
    const source = new EventSource(
      engineUrl(
        `/v1/workspaces/${encodeURIComponent(workspaceId)}/analyses:events?${new URLSearchParams({ session_id: sessionId })}`,
      ),
    );
    const onMessage = (event: MessageEvent<string>) => {
      let payload: unknown;
      try {
        payload = JSON.parse(event.data);
      } catch {
        return;
      }
      if (matchesAnalysisUpdate(payload, sessionId, workspaceId)) {
        if (payload.revision <= (revisions.get(payload.analysis_id) ?? -1)) return;
        updates.invalidate();
      } else if (
        payload && typeof payload === 'object'
        && (payload as { session_id?: string }).session_id === sessionId
        && (payload as { workspace_id?: string }).workspace_id === workspaceId
      ) {
        updates.invalidate();
      }
    };
    source.addEventListener('invalidate', onMessage as EventListener);
    source.addEventListener('sync', onMessage as EventListener);
    source.addEventListener('open', () => updates.setConnected(true));
    source.addEventListener('error', () => updates.setConnected(false));
    const onFocus = () => updates.invalidate();
    window.addEventListener('focus', onFocus);
    return () => {
      disposed = true;
      source.close();
      updates.stop();
      window.removeEventListener('focus', onFocus);
      controller.abort();
    };
  }, [sessionId, workspaceId]);

  return state;
}
