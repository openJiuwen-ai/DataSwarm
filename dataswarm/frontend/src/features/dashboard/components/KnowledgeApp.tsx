// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
/** 业务知识顶层壳：与业务术语同级的独立导航模块。
 * 子 tab 按知识生命周期分类：文档管理（接入/重跑/删除）/ 知识管理（候选筛选/流转/发布），
 * URL 尾段 /documents /review 可直达对应子页。 */

import { useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { KnowledgeReviewPage } from './KnowledgeReviewPage';
import '../../_shared/ui/shell.css';
import { useDatasourceWorkspaceStore } from '../../../stores/datasourceWorkspaceStore';

type TabKey = 'documents' | 'review';

function tabFromPath(pathname: string): TabKey {
  return pathname.endsWith('/review') ? 'review' : 'documents';
}

export function KnowledgeApp() {
  const workspaceId = useDatasourceWorkspaceStore((state) => state.currentWorkspaceId);
  const { t } = useTranslation();
  const [tab, setTab] = useState<TabKey>(() => tabFromPath(window.location.pathname));

  useEffect(() => {
    const handler = () => setTab(tabFromPath(window.location.pathname));
    window.addEventListener('jiuwen:routechange', handler);
    return () => window.removeEventListener('jiuwen:routechange', handler);
  }, []);

  const pick = (next: TabKey) => {
    setTab(next);
    window.history.pushState(null, '', `/dataagent/knowledge/${next}`);
    window.dispatchEvent(new Event('jiuwen:routechange'));
  };

  const tabs: { key: TabKey; label: string }[] = [
    { key: 'documents', label: t('knowledge.nav.documents') },
    { key: 'review', label: t('knowledge.nav.review') },
  ];

  return (
    <div className="flex h-full w-full bg-bg text-text">
      <main className="min-w-0 flex-1 overflow-auto">
        <div className="dw-content">
          <div className="mb-6 flex gap-1 border-b border-border">
            {tabs.map(({ key, label }) => (
              <button
                key={key}
                onClick={() => pick(key)}
                className={
                  tab === key
                    ? '-mb-px border-b-2 border-text px-3 py-2 text-sm font-medium text-text-strong'
                    : '-mb-px border-b-2 border-transparent px-3 py-2 text-sm text-text-muted hover:text-text'
                }
              >
                {label}
              </button>
            ))}
          </div>
          <KnowledgeReviewPage key={workspaceId} section={tab} />
        </div>
      </main>
    </div>
  );
}
