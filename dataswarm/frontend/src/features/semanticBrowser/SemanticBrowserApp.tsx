// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
import { useEffect, useState } from 'react';
import { useDatasourceWorkspaceStore } from '../../stores/datasourceWorkspaceStore';
import { SemanticBrowserApp as FieldBrowserApp } from './FieldBrowserApp';
import { WorkbenchApp } from './WorkbenchApp';
import { openSemanticBrowser } from './api';

export function SemanticBrowserApp() {
  const currentWorkspace = useDatasourceWorkspaceStore((state) => state.currentWorkspaceId);
  const [route, setRoute] = useState(() => new URLSearchParams(window.location.search));
  useEffect(() => {
    const update = () => setRoute(new URLSearchParams(window.location.search));
    window.addEventListener('popstate', update);
    window.addEventListener('jiuwen:routechange', update);
    return () => {
      window.removeEventListener('popstate', update);
      window.removeEventListener('jiuwen:routechange', update);
    };
  }, []);
  const workspace = route.get('workspace_id') || currentWorkspace || '';
  if (['profile', 'values'].includes(route.get('view') || ''))
    return (
      <div className="ow-field-browser">
        <button className="ow-back" onClick={() => openSemanticBrowser('directory', '', '', workspace)}>
          ← 返回本体工作台
        </button>
        <FieldBrowserApp key={workspace} fieldsOnly />
      </div>
    );
  return <WorkbenchApp key={workspace} workspace={workspace} />;
}
