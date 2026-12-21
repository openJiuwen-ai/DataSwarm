import { useCallback, useEffect, useState } from 'react';

export type DataManagementRoute = {
  kind: 'data-management';
  page: 'tables';
  db?: string;
  table?: string;
};

function parseRoute(): DataManagementRoute {
  const params = new URLSearchParams(window.location.search);
  return { kind: 'data-management', page: 'tables', db: params.get('db') || undefined, table: params.get('table') || undefined };
}

export function useDataManagementRoute() {
  const [route, setRoute] = useState<DataManagementRoute>(parseRoute);
  useEffect(() => {
    const onPopState = () => setRoute(parseRoute());
    window.addEventListener('popstate', onPopState);
    return () => window.removeEventListener('popstate', onPopState);
  }, []);
  const navigate = useCallback((page: 'tables', opts?: { db?: string; table?: string }) => {
    const params = new URLSearchParams();
    const db = opts?.db ?? route.db;
    const table = opts?.table ?? route.table;
    if (db) params.set('db', db);
    if (table) params.set('table', table);
    window.history.pushState(null, '', `/data-management/${page}${params.toString() ? `?${params}` : ''}`);
    setRoute({ kind: 'data-management', page, db, table });
  }, [route.db, route.table]);
  return { route, navigate };
}
