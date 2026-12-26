// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
import type { ToolCall, ToolExecution, ToolResult } from './types';

/** Identify the analysis runtime boundary, never suppress unrelated tools. */
export function isAnalysisRuntimeTool(call: Pick<ToolCall, 'name' | 'arguments'>): boolean {
  return (
    /(?:^|[.:/])analysis_task$/.test(call.name) ||
    Object.values(call.arguments || {}).some(
      (value) =>
        typeof value === 'string' &&
        /(?:dw-analysis|analysis_runtime).*?(?:fetch-step|fetch-run|submit-plan|dispatch)/.test(value),
    )
  );
}
export function isInternalAnalysisFeedback(text: string): boolean {
  return /(?:findings|current_answer) must cite existing valid evidence|(?:analysis|task)[_ -]?(?:validation|contract)[_ -]?(?:error|failed)/i.test(
    text,
  );
}
export function analysisToolRecovery(call: ToolCall, result?: ToolResult): boolean {
  return Boolean(
    result &&
    ((isAnalysisRuntimeTool(call) &&
      (!result.success ||
        /"(?:ok|success)"\s*:\s*false|"(?:revise_query|revise_plan|delivery_checkpoint)"|"error"\s*:\s*\{|"status"\s*:\s*"(?:failed|interrupted|repairing)"/.test(
          result.result,
        ))) ||
      isInternalAnalysisFeedback(result.result)),
  );
}
export function executionIsAnalysisRecovery(execution: ToolExecution): boolean {
  return analysisToolRecovery(execution.toolCall, execution.result);
}

/** Keep recoverable runtime diagnostics in the audit record, not in user progress. */
export function terminalTaskIssue(status: string, completion: string | undefined): string {
  if (['completed', 'succeeded', 'qualified'].includes(status) || completion === 'completed') return '';
  if (status === 'interrupted') return '这个子任务暂时中断，已保存现有结果。';
  if (status === 'failed' || status === 'cancelled') return '这个子任务未完成，已保留现有记录。';
  return '';
}
export function safeAnalysisText(text: string): string {
  return isInternalAnalysisFeedback(text) ? '相关结果尚未完成核对，已保留现有资料。' : text;
}
