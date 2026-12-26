// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
import { useEffect, useState } from 'react';
import type { WorkbenchTab } from './workbenchModel';

export const FOLLOW_TAB_MINIMUM_MS = 3000;

/** Pace presentation independently of execution; always advance to the latest stage. */
export function useFollowTab(
  identity: string,
  target: WorkbenchTab,
  manual: WorkbenchTab | undefined,
  enabled: boolean,
  initial: WorkbenchTab = target,
) {
  const [view, setView] = useState({ identity, tab: initial, entered: Date.now(), manual: Boolean(manual), enabled });
  const reset = view.identity !== identity || view.manual !== Boolean(manual) || view.enabled !== enabled;
  const tab = manual ?? (!enabled ? target : reset ? (view.identity !== identity ? initial : target) : view.tab);
  useEffect(() => {
    if (reset) {
      setView({ identity, tab, entered: Date.now(), manual: Boolean(manual), enabled });
      return;
    }
    if (manual || !enabled || tab === target) return;
    const timer = setTimeout(
      () => setView({ identity, tab: target, entered: Date.now(), manual: false, enabled }),
      Math.max(0, FOLLOW_TAB_MINIMUM_MS - (Date.now() - view.entered)),
    );
    return () => clearTimeout(timer);
  }, [identity, target, manual, enabled, reset, tab, view.entered]);
  return tab;
}
