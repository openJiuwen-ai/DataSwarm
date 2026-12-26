// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
import { engineUrl, pageConfig } from './config';

export function semanticPath(view: string, fieldId = '', focus = '', workspaceId = ''): string {
  const query = new URLSearchParams({ view });
  if (fieldId) query.set('field_id', fieldId);
  if (focus) query.set('focus', focus);
  const ws = workspaceId || pageConfig().workspaceId;
  if (ws) query.set('workspace_id', ws);
  return engineUrl(`/dataagent/semantic-browser?${query}`);
}
