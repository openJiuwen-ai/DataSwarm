// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
export interface FieldContext {
  status: string;
  snapshot_id?: string;
  profile?: {
    sample_rows?: number | null;
    null_ratio?: number | null;
    distinct_count?: number | null;
    population_scope?: string;
    complete?: boolean;
    observed_at?: string;
    collection_status?: string;
    numeric_profile?: Record<string, unknown>;
  };
  observed_values?: Record<string, unknown>[];
}

export interface ToolCall {
  id: string;
  name: string;
  arguments: Record<string, unknown>;
}

export interface ToolResult {
  result: string;
  success: boolean;
  summary?: string;
}

export interface ToolExecution {
  toolCallId: string;
  toolCall: ToolCall;
  result?: ToolResult;
  status?: string;
  startedAt: string;
  updatedAt?: string;
}

export interface Message {
  id: string;
  role: 'user' | 'assistant' | 'system';
  content: string;
  timestamp: string;
  toolResult?: ToolResult;
}
