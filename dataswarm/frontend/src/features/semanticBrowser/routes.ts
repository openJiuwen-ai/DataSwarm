// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
export function semanticPath(view: string, fieldId = '', focus = '', workspaceId = ''): string {
  const query = new URLSearchParams({ view });
  if (fieldId) query.set('field_id', fieldId);
  if (focus) query.set('focus', focus);
  if (workspaceId) query.set('workspace_id', workspaceId);
  return `/dataagent/semantic-browser?${query}`;
}
