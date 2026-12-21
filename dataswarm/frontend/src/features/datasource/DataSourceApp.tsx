// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
import { useEffect, useState } from 'react';
import { DataSourceListPage } from './components/DataSourceListPage';
import './dataSource.css';

type DataSourcePage = 'sources';

export function DataSourceApp() {
  const [page, setPage] = useState<DataSourcePage>('sources');

  useEffect(() => {
    document.documentElement.classList.add('datasource-route');
    document.body.classList.add('datasource-route');
    const onNav = (event: Event) => {
      const detail = (event as CustomEvent<{ page?: DataSourcePage }>).detail;
      if (detail?.page) setPage(detail.page);
    };
    window.addEventListener('jiuwen:datasource-page', onNav);
    return () => {
      window.removeEventListener('jiuwen:datasource-page', onNav);
      document.documentElement.classList.remove('datasource-route');
      document.body.classList.remove('datasource-route');
    };
  }, []);

  return (
    <div className="datasource-shell">
      <main className="datasource-main">{page === 'sources' && <DataSourceListPage />}</main>
    </div>
  );
}
