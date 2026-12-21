// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
/** 术语库顶层壳（glossary P0）：单层直出术语列表（对齐指标语义 MetricsV2App 的页面结构）。 */

import { useEffect } from 'react';
import { useDashboardStore } from '../store/dashboardStore';
import { TermListPage } from './TermListPage';
import '../../_shared/ui/shell.css';

export function GlossaryApp() {
  const loadTerms = useDashboardStore((s) => s.loadTerms);

  useEffect(() => {
    void loadTerms();
  }, [loadTerms]);

  return (
    <div className="flex h-full w-full bg-bg text-text">
      <main className="min-w-0 flex-1 overflow-auto">
        <div className="dw-content">
          <TermListPage />
        </div>
      </main>
    </div>
  );
}
