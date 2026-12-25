// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
/** 业务术语库 REST API（`/v1/workspaces/{workspace_id}/glossary/*`）。 */

import type { TermDef } from '../types/dashboard';
import { EngineApiError, engineRequest, fetchAllPages, pickDeclared } from '../../../utils/engineApi';
import type { DisambiguationMode } from './glossaryDisambiguation';

export type {
  CreateTermOutcome,
  DisambiguationMode,
  DisambiguationWarning,
} from './glossaryDisambiguation';

const GLOSSARY = '/v1/workspaces/{workspace_id}/glossary';
const TERMS = `${GLOSSARY}/terms`;

/**
 * 术语创建专用请求的结果：状态码和信封，不丢 409 的 suggestions / 503 的 reason。
 * 成功时 payload 是 `{data}`，失败时是 `{error}`，由 classifyCreateTermResponse 归类。
 */
export interface DetailedApiResponse {
  status: number;
  payload: Record<string, unknown>;
  /** 请求发出后用户切换了数据源空间（仅成功响应判定） */
  workspaceChanged: boolean;
}

/** 语义消歧（auto）最长等待时间，与设计 §3.2.1 的 200s 约定对齐。 */
export const CREATE_TERM_TIMEOUT_MS = 200_000;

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
  /** 列表接口是游标分页的（每页最多 500 条）：这里取完所有页，再按 page/pageSize 切出要的那一页。 */
  list: async (params?: { keyword?: string; page?: number; pageSize?: number }): Promise<{
    terms: TermDef[]; total: number; page: number; page_size: number;
  }> => {
    const { items, pages } = await fetchAllPages<TermDef>(TERMS, {
      pageSize: 500,
      query: pickDeclared({ keyword: params?.keyword }, ['keyword']),
    });
    const page = params?.page && params.page > 0 ? params.page : 1;
    const pageSize = params?.pageSize && params.pageSize > 0 ? params.pageSize : Math.max(items.length, 1);
    return {
      terms: items.slice((page - 1) * pageSize, page * pageSize),
      total: pages[0]?.total ?? items.length,
      page,
      page_size: pageSize,
    };
  },
  get: (id: string) => engineRequest<TermDef>(`${TERMS}/{term_id}`, { path: { term_id: id } }),
  create: async (input: {
    name: string; definition: string; synonyms?: string | string[]; owner?: string; tags?: string;
  }): Promise<{ term: TermDef; sync: TermSyncStatus }> => {
    const data = await engineRequest<{ term: TermDef; sync: TermSyncStatus }>(TERMS, {
      method: 'POST',
      body: input,
    });
    return { term: data.term, sync: data.sync };
  },
  /**
   * 带消歧开关的创建（详细响应，不丢 409 suggestions / 503 reason）。
   * 失败信封原样放进 payload，由 classifyCreateTermResponse 按 error.code 归类。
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
    const attempt = async (): Promise<DetailedApiResponse> => {
      try {
        const data = await engineRequest(TERMS, {
          method: 'POST',
          body: input,
          signal: options?.signal ?? controller?.signal,
        });
        return { status: 201, payload: { data }, workspaceChanged: false };
      } catch (error) {
        if (error instanceof EngineApiError) {
          const failure: Record<string, unknown> = {
            code: error.code, message: error.message, retryable: error.retryable,
          };
          if (Object.keys(error.details).length > 0) failure.details = error.details;
          return { status: error.status, payload: { error: failure }, workspaceChanged: false };
        }
        throw error;
      }
    };
    return attempt()
      .catch((error: unknown) => {
        if (error instanceof Error && error.message === 'workspace_changed') {
          return { status: 200, payload: {}, workspaceChanged: true };
        }
        throw error;
      })
      .finally(() => {
        if (timer !== undefined) globalThis.clearTimeout(timer);
      });
  },
  update: async (id: string, input: {
    name?: string; definition?: string; synonyms?: string | string[]; owner?: string; tags?: string;
  }): Promise<{ term: TermDef; sync: TermSyncStatus }> => {
    const data = await engineRequest<{ term: TermDef; sync: TermSyncStatus }>(`${TERMS}/{term_id}`, {
      method: 'PATCH',
      path: { term_id: id },
      body: input,
    });
    return { term: data.term, sync: data.sync };
  },
  /** 退役（软删除）：记录还在，状态变为 deprecated */
  remove: async (id: string): Promise<{ term: TermDef; sync: TermSyncStatus }> => {
    const data = await engineRequest<{ term: TermDef; sync: TermSyncStatus }>(`${TERMS}/{term_id}`, {
      method: 'DELETE',
      path: { term_id: id },
    });
    return { term: data.term, sync: data.sync };
  },
  importTerms: (items: TermImportItem[]) =>
    engineRequest<TermImportResult>(`${TERMS}:import`, { method: 'POST', body: { items } }),
  reindex: () =>
    engineRequest<{ workspace: string; terms: number; graph: { status: string }; vector: { status: string; rebuilt?: number } }>(
      `${GLOSSARY}:reindex`, { method: 'POST', body: {} }),
};
