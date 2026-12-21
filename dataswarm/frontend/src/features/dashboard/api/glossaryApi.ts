// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
/** 业务术语库 REST API（/api/dataagent/glossary/*，方案 docs/archive/delivered/dataagent-glossary-p0-design.md §4.2）。 */

import type { TermDef } from '../types/dashboard';
import {
  getCurrentDatasourceWorkspaceId,
  responseBelongsToCurrentWorkspace,
} from '../../../stores/datasourceWorkspaceStore';
import type { DisambiguationMode } from './glossaryDisambiguation';
import { toDataApiUrl } from '../../../utils/dataEngineUrl';

export type {
  CreateTermOutcome,
  DisambiguationMode,
  DisambiguationWarning,
} from './glossaryDisambiguation';

async function request<T>(url: string, init?: RequestInit): Promise<T> {
  // 与 metricsApi 相同的 workspace 注入约定
  const wsId = getCurrentDatasourceWorkspaceId();
  const requestAt = wsId;
  const target = wsId ? `${url}${url.includes('?') ? '&' : '?'}workspace_id=${encodeURIComponent(wsId)}` : url;
  const response = await fetch(toDataApiUrl(target), {
    ...init,
    headers: { Accept: 'application/json', 'Content-Type': 'application/json', ...init?.headers },
  });
  const payload = await response.json().catch(() => ({})) as Record<string, unknown>;
  if (!response.ok) {
    const detail = typeof payload.error === 'string' ? payload.error
      : typeof payload.detail === 'string' ? payload.detail
      : `${response.status} ${response.statusText}`;
    throw new Error(detail);
  }
  if (!responseBelongsToCurrentWorkspace(payload, requestAt)) {
    throw new Error('workspace_changed');
  }
  return payload as T;
}

/**
 * 术语创建专用 request：返回 status + payload，不丢 409 suggestions / 503 reason。
 * 与共享 request 的 workspace 注入约定一致，但不抛业务状态错误（由调用方分类）。
 */
export interface DetailedApiResponse {
  status: number;
  payload: Record<string, unknown>;
  /** 请求发出后用户切换了数据源空间（仅成功响应判定） */
  workspaceChanged: boolean;
}

async function requestDetailed(url: string, init?: RequestInit): Promise<DetailedApiResponse> {
  const wsId = getCurrentDatasourceWorkspaceId();
  const requestAt = wsId;
  const target = wsId ? `${url}${url.includes('?') ? '&' : '?'}workspace_id=${encodeURIComponent(wsId)}` : url;
  const response = await fetch(toDataApiUrl(target), {
    ...init,
    headers: { Accept: 'application/json', 'Content-Type': 'application/json', ...init?.headers },
  });
  const raw = await response.json().catch(() => ({}));
  const payload = (typeof raw === 'object' && raw !== null && !Array.isArray(raw))
    ? raw as Record<string, unknown>
    : {};
  return {
    status: response.status,
    payload,
    workspaceChanged: response.ok && !responseBelongsToCurrentWorkspace(payload, requestAt),
  };
}

/** 语义消歧（auto）最长等待时间，与设计 §3.2.1 的 200s 约定对齐。 */
export const CREATE_TERM_TIMEOUT_MS = 200_000;

const enc = encodeURIComponent;

/** 与 knowledgeApi.buildQuery 同款：跳过 undefined / 空串 / 非正数，产出 ?a=b&c=d */
function buildQuery(params: Record<string, string | number | undefined>): string {
  const search = new URLSearchParams();
  for (const [key, value] of Object.entries(params)) {
    if (value === undefined || value === '') continue;
    if (typeof value === 'number' && value <= 0) continue;
    search.set(key, String(value));
  }
  const query = search.toString();
  return query ? `?${query}` : '';
}

/** 单术语写操作的投影同步结果（失败不影响写成功语义，仅透出状态） */
export interface TermSyncStatus {
  graph: { status: string; reason?: string };
  vector: { status: string; reason?: string };
}

/** 导入条目：term/name 二选一；后端兼容 defenition 拼写与字符串/数组 synonyms */
export interface TermImportItem {
  term?: string;
  name?: string;
  definition?: string;
  defenition?: string;
  synonyms?: string | string[];
  owner?: string;
  tags?: string;
}

/** 批量导入结果：单条失败不阻断整批（方案 P0 §4.4） */
export interface TermImportResult {
  imported: number;
  updated: number;
  failed: { index: number; name?: string; reason: string }[];
  sync: TermSyncStatus;
}

export const glossaryApi = {
  list: (params?: { keyword?: string; page?: number; pageSize?: number }) =>
    request<{ terms: TermDef[]; total: number; page: number; page_size: number }>(
      `/api/dataagent/glossary/terms${buildQuery({ keyword: params?.keyword, page: params?.page, page_size: params?.pageSize })}`),
  get: (id: string) => request<TermDef>(`/api/dataagent/glossary/terms/${enc(id)}`),
  create: (input: { name: string; definition: string; synonyms?: string | string[]; owner?: string; tags?: string }) =>
    request<{ term: TermDef; sync: TermSyncStatus }>('/api/dataagent/glossary/terms', {
      method: 'POST',
      body: JSON.stringify(input),
    }),
  /**
   * 带消歧开关的创建（详细响应，不丢 409 suggestions / 503 reason）。
   * 未传 signal 时内置 200s AbortController，超时由调用方按错误处理。
   */
  createDetailed: (
    input: {
      name: string;
      definition: string;
      synonyms?: string | string[];
      owner?: string;
      tags?: string;
      disambiguation_mode?: DisambiguationMode;
    },
    options?: { signal?: AbortSignal },
  ): Promise<DetailedApiResponse> => {
    const controller = options?.signal ? null : new AbortController();
    const timer = controller ? globalThis.setTimeout(() => controller.abort(), CREATE_TERM_TIMEOUT_MS) : undefined;
    return requestDetailed('/api/dataagent/glossary/terms', {
      method: 'POST',
      body: JSON.stringify(input),
      signal: options?.signal ?? controller?.signal,
    }).finally(() => {
      if (timer !== undefined) globalThis.clearTimeout(timer);
    });
  },
  update: (id: string, input: { name?: string; definition?: string; synonyms?: string | string[]; owner?: string; tags?: string }) =>
    request<{ term: TermDef; sync: TermSyncStatus }>(`/api/dataagent/glossary/terms/${enc(id)}/update`, {
      method: 'POST',
      body: JSON.stringify(input),
    }),
  remove: (id: string) =>
    request<{ term: TermDef; sync: TermSyncStatus }>(`/api/dataagent/glossary/terms/${enc(id)}/delete`, {
      method: 'POST',
    }),
  importTerms: (items: TermImportItem[]) =>
    request<TermImportResult>('/api/dataagent/glossary/terms/import', {
      method: 'POST',
      body: JSON.stringify({ items }),
    }),
  reindex: () =>
    request<{ workspace: string; terms: number; graph: { status: string }; vector: { status: string; rebuilt?: number } }>(
      '/api/dataagent/glossary/reindex', { method: 'POST' }),
};
