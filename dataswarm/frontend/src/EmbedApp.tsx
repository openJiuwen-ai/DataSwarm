import { useEffect, useState, type ComponentType } from 'react';
import { useTranslation } from 'react-i18next';
import { useDatasourceWorkspaceStore } from './stores/datasourceWorkspaceStore';
import { DataManagementApp } from './features/data-management/DataManagementApp';
import { DataSourceApp } from './features/datasource/DataSourceApp';
import { MetricsV2App } from './features/metricsV2/MetricsV2App';
import { GlossaryApp } from './features/dashboard/components/GlossaryApp';
import { KnowledgeApp } from './features/dashboard/components/KnowledgeApp';
import { SemanticBrowserApp } from './features/semanticBrowser/SemanticBrowserApp';
import { ReleasesApp } from './features/release/ReleaseApp';
import { ToastHost, ConfirmHost } from './features/_shared/ui/Feedback';
import { KnowledgeDerivationBanner } from './components/KnowledgeDerivationBanner';
import './shared/embed.css';

type PageId =
  | 'data-management'
  | 'data-source'
  | 'metrics-v2'
  | 'glossary'
  | 'business-knowledge'
  | 'semantic-browser'
  | 'releases';

const PAGES: Record<PageId, ComponentType> = {
  'data-management': DataManagementApp,
  'data-source': DataSourceApp,
  'metrics-v2': MetricsV2App,
  glossary: GlossaryApp,
  'business-knowledge': KnowledgeApp,
  'semantic-browser': SemanticBrowserApp,
  releases: ReleasesApp,
};

const PATH_PAGES: Array<[string, PageId]> = [
  ['/data-management', 'data-management'],
  ['/data-source', 'data-source'],
  ['/dataagent/metrics-v2', 'metrics-v2'],
  ['/dataagent/glossary', 'glossary'],
  ['/dataagent/knowledge', 'business-knowledge'],
  ['/dataagent/semantic-browser', 'semantic-browser'],
  ['/dataagent/releases', 'releases'],
];

const NAV_EVENTS: Array<[string, PageId]> = [
  ['jiuwen:nav-data-management', 'data-management'],
  ['jiuwen:nav-data-source', 'data-source'],
  ['jiuwen:nav-metrics-v2', 'metrics-v2'],
  ['jiuwen:nav-glossary', 'glossary'],
  ['jiuwen:nav-business-knowledge', 'business-knowledge'],
  ['jiuwen:nav-semantic-browser', 'semantic-browser'],
  ['jiuwen:nav-releases', 'releases'],
];

function isPageId(value: string): value is PageId {
  return value in PAGES;
}

function resolvePage(): PageId {
  const query = new URLSearchParams(window.location.search);
  const fromQuery = query.get('page') || '';
  if (isPageId(fromQuery)) return fromQuery;
  const path = window.location.pathname;
  const fromPath = PATH_PAGES.find(([prefix]) => path === prefix || path.startsWith(`${prefix}/`));
  return fromPath ? fromPath[1] : 'data-management';
}

function EmbedAppInner() {
  const [page, setPage] = useState<PageId>(resolvePage);
  const { t } = useTranslation();
  const [query] = useState(() => new URLSearchParams(window.location.search));
  const workspaceId = query.get('workspace_id');
  const { initialized, currentWorkspaceId, error, loadWorkspaces } = useDatasourceWorkspaceStore();

  useEffect(() => {
    void loadWorkspaces();
  }, [loadWorkspaces]);

  useEffect(() => {
    if (query.get('embed') === '1') document.documentElement.classList.add('ds-embed');
    const handlers: Array<() => void> = [];
    for (const [eventName, target] of NAV_EVENTS) {
      const handler = () => setPage(target);
      window.addEventListener(eventName, handler);
      handlers.push(() => window.removeEventListener(eventName, handler));
    }
    const onNav = (event: Event) => {
      const detail = (event as CustomEvent<{ detail?: string }>).detail;
      const nav = typeof detail === 'string' ? detail : '';
      if (isPageId(nav)) setPage(nav);
    };
    window.addEventListener('jiuwen:nav', onNav);
    handlers.push(() => window.removeEventListener('jiuwen:nav', onNav));
    return () => handlers.forEach((dispose) => dispose());
  }, [query]);

  if (!initialized || !currentWorkspaceId || (workspaceId && currentWorkspaceId !== workspaceId)) {
    return <div role="status" className="p-6 text-sm">
      {error || t(initialized ? 'datasourceWorkspace.selectRequired' : 'datasourceWorkspace.loading')}
      {error && <button className="ml-2" onClick={() => void loadWorkspaces()}>{t('datasourceWorkspace.retry')}</button>}
    </div>;
  }

  const Page = PAGES[page];
  return (
    <div className="ds-embed-root" data-page={page}>
      <KnowledgeDerivationBanner />
      <div className="ds-embed-page">
        <Page />
      </div>
      <ToastHost />
      <ConfirmHost />
    </div>
  );
}

export function EmbedApp() {
  return <EmbedAppInner />;
}
