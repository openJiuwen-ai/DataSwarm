// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
/**
 * 术语创建消歧响应解析（纯函数，node --test 覆盖）。
 *
 * 后端契约（`POST /v1/workspaces/{workspace_id}/glossary/terms`，统一信封）：
 * - 201 `{request_id, trace_id, data:{term, sync, disambiguation:{mode, decision:"created", warnings}}}`
 * - 409 `{error:{code:"DISAMBIGUATION_CONFLICT", message, details:{mode, decision:"blocked", suggestions}}}`
 * - 503 `{error:{code:"SEMANTIC_UNAVAILABLE", message, details:{reason:"embedding"|"llm"}}}`
 * - 422 `{error:{code:"VALIDATION_FAILED", message}}`（业务层校验：名称重复、别名冲突等）
 */

import type { TermDef } from '../types/dashboard';

export type DisambiguationMode = 'auto' | 'manual';

/** 409 suggestions / 200 warnings 单条（不携带 allow/alert/block 动作字段）。 */
export interface DisambiguationWarning {
  term_id: string;
  name: string;
  definition?: string;
  qualified_name?: string;
  tier?: string;
  relation?: string;
  confidence?: number;
  reason?: string;
}

/** 双投影同步状态（与 glossaryApi.TermSyncStatus 结构一致，避免纯模块运行时依赖）。 */
export interface ProjectionSyncStatus {
  graph: { status: string; reason?: string };
  vector: { status: string; reason?: string };
}

export interface CreateTermSuccessPayload {
  term: TermDef;
  sync: ProjectionSyncStatus;
  disambiguation: {
    mode: DisambiguationMode;
    decision: 'created';
    warnings: DisambiguationWarning[];
  } | null;
}

export type CreateTermOutcome =
  | ({ kind: 'created' } & CreateTermSuccessPayload)
  | {
      kind: 'conflict';
      mode: DisambiguationMode;
      decision: 'blocked';
      detail: string;
      suggestions: DisambiguationWarning[];
    }
  | { kind: 'semantic_unavailable'; reason: string; detail: string }
  | { kind: 'invalid'; error: string; detail: string }
  | { kind: 'error'; message: string; status?: number; aborted?: boolean };

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

function textValue(value: unknown): string | undefined {
  return typeof value === 'string' ? value : undefined;
}

function numberValue(value: unknown): number | undefined {
  if (typeof value === 'number' && Number.isFinite(value)) return value;
  if (typeof value === 'string' && value.trim() !== '') {
    const parsed = Number(value);
    if (Number.isFinite(parsed)) return parsed;
  }
  return undefined;
}

function parseMode(value: unknown, fallback: DisambiguationMode): DisambiguationMode {
  return value === 'auto' || value === 'manual' ? value : fallback;
}

function parseSyncEntry(value: unknown): { status: string; reason?: string } {
  if (!isRecord(value)) return { status: 'unknown' };
  const status = textValue(value.status) ?? 'unknown';
  const reason = textValue(value.reason);
  return reason ? { status, reason } : { status };
}

function parseSync(value: unknown): ProjectionSyncStatus {
  const body = isRecord(value) ? value : {};
  return { graph: parseSyncEntry(body.graph), vector: parseSyncEntry(body.vector) };
}

/** 解析 suggestions/warnings 列表；非对象条目丢弃，缺失字段留空，不抛异常。 */
export function parseDisambiguationWarnings(value: unknown): DisambiguationWarning[] {
  if (!Array.isArray(value)) return [];
  const entries: DisambiguationWarning[] = [];
  for (const item of value) {
    if (!isRecord(item)) continue;
    entries.push({
      term_id: textValue(item.term_id) ?? '',
      name: textValue(item.name) ?? '',
      definition: textValue(item.definition),
      qualified_name: textValue(item.qualified_name),
      tier: textValue(item.tier),
      relation: textValue(item.relation),
      confidence: numberValue(item.confidence),
      reason: textValue(item.reason),
    });
  }
  return entries;
}

/**
 * 将 create 接口的 HTTP status + JSON payload 归一到 UI 可直接消费的结构化结果。
 *
 * @param status HTTP 状态码
 * @param payload 已解析的 JSON 对象（非对象按空对象处理）
 * @param requestedMode 请求时选择的消歧方式，作为响应缺省 mode 的回退
 */
export function classifyCreateTermResponse(
  status: number,
  payload: unknown,
  requestedMode: DisambiguationMode = 'manual',
): CreateTermOutcome {
  const body = isRecord(payload) ? payload : {};

  if (status >= 200 && status < 300) {
    const data = isRecord(body.data) ? body.data : {};
    const disambiguation = isRecord(data.disambiguation) ? data.disambiguation : null;
    if (!isRecord(data.term)) {
      return { kind: 'error', message: 'invalid_response', status };
    }
    return {
      kind: 'created',
      term: data.term as unknown as TermDef,
      sync: parseSync(data.sync),
      disambiguation: disambiguation
        ? {
            mode: parseMode(disambiguation.mode, requestedMode),
            decision: 'created',
            warnings: parseDisambiguationWarnings(disambiguation.warnings),
          }
        : null,
    };
  }

  const failure = isRecord(body.error) ? body.error : {};
  const details = isRecord(failure.details) ? failure.details : {};
  const code = textValue(failure.code) ?? '';
  const message = textValue(failure.message) ?? '';

  if (status === 409) {
    return {
      kind: 'conflict',
      mode: parseMode(details.mode, requestedMode),
      decision: 'blocked',
      detail: message,
      suggestions: parseDisambiguationWarnings(details.suggestions),
    };
  }

  if (status === 503) {
    return {
      kind: 'semantic_unavailable',
      reason: textValue(details.reason) ?? 'embedding',
      detail: message,
    };
  }

  if (status === 400 || status === 422) {
    return { kind: 'invalid', error: code || 'invalid_request', detail: message || code };
  }

  return { kind: 'error', message: message || code || `HTTP ${status}`, status };
}
