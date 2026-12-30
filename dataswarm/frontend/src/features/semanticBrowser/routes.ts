// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
export function semanticPath(view: string, fieldId = '', focus = '', workspaceId = ''): string {
  const query = new URLSearchParams({ view });
  if (fieldId) query.set('field_id', fieldId);
  if (focus) query.set('focus', focus);
  if (workspaceId) query.set('workspace_id', workspaceId);
  return `/dataagent/semantic-browser?${query}`;
}

// 页内切换字段画像会改写地址，仍应沿用宿主首次加载 /embed 时指定的来源。
const hostOrigin = typeof window === 'undefined' ? null : new URLSearchParams(window.location.search).get('nav_origin');
const navNonce = typeof window === 'undefined' ? null : new URLSearchParams(window.location.hash.slice(1)).get('nav_nonce');

/** 受管页面由宿主切换菜单；独立打开或旧宿主仍在本页切换，保留工作空间和深链。 */
export function openSemanticPage(page: 'semantic-browser' | 'releases', id: string, workspace: string): void {
  if (window.parent !== window && hostOrigin && /^https?:\/\//.test(hostOrigin)) {
    window.parent.postMessage({ type: 'dataswarm.navigate', page, id, navNonce }, hostOrigin);
    return;
  }
  const query = new URLSearchParams(window.location.search);
  for (const key of ['view', 'field_id', 'release', 'focus']) query.delete(key);
  query.set('page', page);
  if (workspace) query.set('workspace_id', workspace);
  if (id) query.set(page === 'releases' ? 'release' : 'focus', id);
  window.history.pushState(null, '', `/embed?${query}`);
  window.dispatchEvent(new CustomEvent('jiuwen:nav', { detail: page }));
  window.dispatchEvent(new Event('jiuwen:routechange'));
}
