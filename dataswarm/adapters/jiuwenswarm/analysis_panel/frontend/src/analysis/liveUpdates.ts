// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
export interface AnalysisUpdate {
  session_id: string;
  workspace_id: string;
  analysis_id: string;
  revision: number;
}

export function matchesAnalysisUpdate(value: unknown, sessionId: string, workspaceId: string): value is AnalysisUpdate {
  if (!value || typeof value !== 'object') return false;
  const event = value as Partial<AnalysisUpdate>;
  return (
    event.session_id === sessionId &&
    event.workspace_id === workspaceId &&
    typeof event.analysis_id === 'string' &&
    Boolean(event.analysis_id) &&
    Number.isInteger(event.revision) &&
    Number(event.revision) >= 0
  );
}

/** One read in flight; retain a push received during that read and refresh again. */
export function createAnalysisUpdates(refresh: () => Promise<void>, initiallyConnected: boolean) {
  let stopped = false,
    connected = initiallyConnected,
    inFlight = false,
    dirty = false;
  let timer: ReturnType<typeof setTimeout> | undefined;
  let scheduledAt = 0;
  const schedule = (delay: number) => {
    if (stopped) return;
    const deadline = Date.now() + delay;
    if (timer !== undefined && scheduledAt <= deadline) return;
    clearTimeout(timer);
    scheduledAt = deadline;
    timer = setTimeout(() => {
      timer = undefined;
      void run();
    }, delay);
  };
  const run = async () => {
    if (stopped) return;
    if (inFlight) {
      dirty = true;
      return;
    }
    inFlight = true;
    dirty = false;
    let failed = false;
    try {
      await refresh();
    } catch {
      failed = true;
    } finally {
      inFlight = false;
      if (!stopped) {
        if (dirty) schedule(100);
        else if (failed) schedule(2000);
        else if (!connected) schedule(6500);
      }
    }
  };
  void run();
  return {
    invalidate() {
      if (inFlight) dirty = true;
      else schedule(100);
    },
    setConnected(value: boolean) {
      if (connected === value) return;
      connected = value;
      if (value) {
        clearTimeout(timer);
        timer = undefined;
        if (inFlight) dirty = true;
        else void run();
      } else schedule(6500);
    },
    stop() {
      stopped = true;
      clearTimeout(timer);
    },
  };
}
