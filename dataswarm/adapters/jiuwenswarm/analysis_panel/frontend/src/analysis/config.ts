// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
export interface AnalysisPageConfig {
  sessionId: string;
  workspaceId: string;
  engineBase: string;
}

let cached: AnalysisPageConfig | null = null;

function cleanBase(value: string): string {
  const base = value.trim().replace(/\/+$/, '');
  if (!base) return 'http://127.0.0.1:30003';
  try {
    const parsed = new URL(base);
    if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') return 'http://127.0.0.1:30003';
    return base;
  } catch {
    return 'http://127.0.0.1:30003';
  }
}

export function pageConfig(): AnalysisPageConfig {
  if (cached) return cached;
  const query = new URLSearchParams(window.location.search);
  cached = {
    sessionId: (query.get('session_id') || '').trim(),
    workspaceId: (query.get('workspace_id') || '').trim() || 'default',
    engineBase: cleanBase(query.get('engine') || ''),
  };
  return cached;
}

export function engineUrl(path: string): string {
  const { engineBase } = pageConfig();
  return `${engineBase}${path.startsWith('/') ? path : `/${path}`}`;
}
