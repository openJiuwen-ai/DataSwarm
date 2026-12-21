// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
import { ensureDatasourceWorkspaceId, responseBelongsToCurrentWorkspace } from '../../../stores/datasourceWorkspaceStore';
import i18n from '../../../i18n';
import { toDataApiUrl } from '../../../utils/dataEngineUrl';

export class ExtractionAdmissionError extends Error {
  constructor(public readonly decision: string, public readonly estimatedBatches: number,
    public readonly fingerprint: string) {
    super(decision);
  }
}

export interface KnowledgeAsset {
  asset_id: string;
  asset_type: string;
  title: string;
  content: string;
  status: string;
  payload?: Record<string, unknown>;
  revision: number;
  lineage_id?: string;
  version_no?: number;
  supersedes_asset_id?: string;
  validation?: { outdated?: { reason: string; event_id: string; outdated_at: string; object_id?: string } };
  scope?: Record<string, unknown>;
  source?: Record<string, unknown>;
  conflicts?: Array<{ asset_id: string; kind: string; title?: string; content?: string; status?: string; evidence?: string; name?: string }>;
  /** LLM 判定跳过的技术列：内容仍是 L1 模板文案，评审任务是命名/补定义或退役 */
  template_draft?: boolean;
  /** 语义对齐建议：other_id 只在对方有权威对齐面（glossary 术语或其活跃投影）时下发，
   * 值为可对齐的术语 id；知识资产 id 不出服务端，alignable 标记能否渲染对齐选项，
   * degraded = 判定不可用（保守留审，不渲染对齐选项），
   * tier = 命中档（exact/fuzzy = 名字撞档：判不同时不渲染合并选项），
   * comparison.other = 对方列结构（候选侧在 asset 级 candidate_structure 组级下发） */
  alignment?: Array<{
    relation: string; action?: string; reason?: string; other_name?: string; other_definition?: string;
    /** 对方条目当前状态，已退役时前端标注并跳过处理结论输入 */
    other_status?: string;
    other_id?: string; alignable?: boolean; degraded?: boolean; tier?: string; confidence?: number;
    comparison?: { other?: { qualified: string; column_type?: string; samples?: string[] } | null };
  }>;
  /** 候选侧列结构（限定名/类型/采样值）：建议组头部渲染一次，不逐条重复 */
  candidate_structure?: { qualified: string; column_type?: string; samples?: string[] } | null;
  /** scope 引用中后端目录核对不可解析的项：评审卡提示引用失效
   *  （绑定目标在当前数据源不存在，发布后永不注入分析）；kind 已知取值 column/table/metric */
  scope_issues?: Array<{ kind: string; ref: string }>;
  /** 待澄清标记：尚有未完成的前置决策（判定框/组卡定裁/规则 scope 绑定），
   *  发布按钮禁用（后端 transition 守卫同样拦截）；流程完成写 clarify_done 后清除 */
  resolution_pending?: boolean;
}

export interface KnowledgeDocument {
  version_id: string;
  document_id: string;
  source_id: string;
  name: string;
  sha256: string;
  status: string;
  created_at: string;
  updated_at: string;
  path?: string;
  chunk_count?: number | null;
  character_count?: number | null;
  extraction_status?: string | null;
  extraction_error?: string | null;
  extraction_failed_batches?: number | null;
}

/** 后端错误 → 中文引导文案（技术细节保留在括号里，方便排查）。 */
function friendlyError(payload: Record<string, unknown>, statusText: string): Error {
  const code = String(payload.error ?? '');
  const raw = String(payload.detail ?? (code || statusText));
  const diagnostic = `${code} ${raw}`;
  if (diagnostic.includes('workspace_id is required') || diagnostic.includes('WORKSPACE_CONTEXT')) {
    return new Error('当前部署配置了多个工作空间，请先在数据源管理中选定工作空间后再使用业务知识');
  }
  if (diagnostic.includes('workspace_changed')) {
    return new Error('工作空间已切换，列表正在按新空间刷新');
  }
  if (diagnostic.includes('unsupported document type')) {
    return new Error('不支持的文件类型，请上传 PDF / DOCX / HTML / TXT / Markdown 格式的文档');
  }
  if (diagnostic.includes('pdf_has_no_text_layer')) {
    return new Error('该 PDF 无文字层（扫描件/纯图片），请先 OCR 生成文字版后再上传');
  }
  if (diagnostic.includes('document_text_empty')) {
    return new Error('文档没有可识别的文字内容（正文为空），请检查文件内容');
  }
  if (diagnostic.includes('document_encoding_ambiguous')) {
    return new Error('无法可靠识别文档编码，请转换为 UTF-8 后重新上传');
  }
  if (diagnostic.includes('document_text_corrupted')) {
    return new Error('文档中无法可靠识别的文字比例过高，请检查文件内容或转换格式后重新上传');
  }
  if (diagnostic.includes('document_quality_blocked')) {
    return new Error('文档质量检查未通过，无法开始知识抽取');
  }
  if (diagnostic.includes('document_chunking_empty')) {
    return new Error('文档清洗后没有可用于抽取的正文片段，请检查文件内容');
  }
  if (diagnostic.includes('doc_already_exists') || diagnostic.includes('40901')) {
    return new Error('同名文档已存在，请勿重复导入');
  }
  if (diagnostic.includes('rule requires reviewed applicability')) {
    return new Error('该规则未绑定适用范围。请编辑条目：绑定适用的指标/术语/表列/维度/场景，或声明为全工作空间生效');
  }
  if (diagnostic.includes('mapping requires physical targets')) {
    return new Error('该映射未绑定物理目标。请编辑条目：绑定来源表或列（如 orders.customer_state）');
  }
  if (diagnostic.includes('need an authority link') || diagnostic.includes('alignment decision')) {
    return new Error('该候选发布前需权威对齐。术语留空会自动对齐（同名术语优先，否则新建术语）；'
      + '指标需先在指标系统完成建模，再发布对齐');
  }
  if (diagnostic.includes('must be modeled and published through the existing OSSIE')) {
    return new Error('指标候选必须先在指标系统建模并发布（指标=SQL 口径，列名给不了），再对齐 metric:<key> 发布');
  }
  if (diagnostic.includes('evidence no longer matches') || diagnostic.includes('source document version is unavailable')) {
    return new Error('该条目的证据已与源文档不一致（文档可能被删除或重新导入），请重新导入文档或编辑修正');
  }
  if (diagnostic.includes('published assets are immutable')) {
    return new Error('已发布的知识不可直接修改，请新建一条候选版本');
  }
  if (diagnostic.includes('unresolved knowledge conflicts')) {
    return new Error('存在未解决的冲突，请在条目上填写冲突处理结论后再评审');
  }
  return new Error(raw);
}

async function request<T>(url: string, init?: RequestInit, originWorkspaceId?: string): Promise<T> {
  const workspaceId = originWorkspaceId ?? await ensureDatasourceWorkspaceId();
  if (!workspaceId) throw new Error(i18n.t('datasourceWorkspace.selectRequired'));
  // url 可能已带 query（listAssets/listDocuments 的分页参数）——追加须判 & 还是 ?，
  // 双问号会让 workspace_id 被吞、请求落到 default 空间（两页空列表的根因）。
  const target = workspaceId
    ? `${url}${url.includes('?') ? '&' : '?'}workspace_id=${encodeURIComponent(workspaceId)}`
    : url;
  const response = await fetch(toDataApiUrl(target), {
    ...init,
    headers: { Accept: 'application/json', 'Content-Type': 'application/json', ...init?.headers },
  });
  const payload = await response.json().catch(() => ({})) as Record<string, unknown>;
  if (!response.ok) {
    if (payload.decision === 'confirmation_required' || payload.decision === 'extraction_scope_too_large') {
      throw new ExtractionAdmissionError(String(payload.decision), Number(payload.estimated_batches),
        String(payload.estimate_fingerprint));
    }
    throw friendlyError(payload, response.statusText);
  }
  if (typeof payload.workspace_id === 'string' && payload.workspace_id !== workspaceId) {
    throw new Error('workspace_changed');
  }
  // A successful mutation belongs to its origin even when the viewer moved.
  if (originWorkspaceId === undefined && !responseBelongsToCurrentWorkspace(payload, workspaceId)) {
    throw new Error('workspace_changed');
  }
  return payload as T;
}

export interface RetiredSource {
  document_version_id: string;
  name: string;
  count: number;
}

export interface AssetListResult {
  assets: KnowledgeAsset[];
  total: number;
  page: number;
  page_size: number;
  status_counts?: Record<string, number>;
  type_counts?: Record<string, number>;
  /** exclude_pending=1 响应携带：过滤后行数（与分页窗口同口径）。total 是排除前
   * 全量（页签计数语义），算页数须用本字段；后端未上线时缺省 → 前端回退 total。 */
  filtered_total?: number;
  /** grouped=1 分组响应：同标题 ∪ 同义判定链成组的候选（逐候选响应无此字段——
   *  后端未上线时前端按无 groups 回退逐候选渲染）。 */
  groups?: KnowledgeAssetGroup[];
  total_groups?: number;
  /** 工作空间候选全集的待澄清数量（任意筛选下都有值）：【待澄清】页签角标；
   *  后端未上线时缺省 → 前端角标不渲染（不显示 0） */
  pending_count?: number;
}

/** grouped=1 分组单元：members 为完整资产 dict（含 conflicts 与 alignment 投影）。 */
export interface KnowledgeAssetGroup {
  members: KnowledgeAsset[];
  member_count: number;
  title: string;
}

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

export const knowledgeApi = {
  cloneCandidate: (assetId: string) => request<{ asset: KnowledgeAsset; incoming_references: Array<{ asset_id: string; title: string; status: string }> }>(
    `/api/dataagent/knowledge/assets/${encodeURIComponent(assetId)}/clone-candidate`,
    { method: 'POST', body: JSON.stringify({}) },
  ),
  /** grouped/resolution_pending/exclude_pending 为评审目录分区专用（可独立或组合）：
   *  grouped=1 同标题 ∪ 同义判定链成组；resolution_pending=1 只返回有待决策的候选；
   *  exclude_pending=1 排除待澄清候选（【待审核】页签与待澄清目录互斥分区）。
   *  参数后端未上线时被忽略、返回现状逐候选响应——前端按无 groups 字段回退，
   *  待审核页签另按行内 resolution_pending 标记回退过滤。 */
  listAssets: (params?: { status?: string; type?: string; page?: number; pageSize?: number;
    grouped?: boolean; resolutionPending?: boolean; excludePending?: boolean }) =>
    request<AssetListResult>(`/api/dataagent/knowledge/assets${buildQuery({
      status: params?.status, type: params?.type, page: params?.page, page_size: params?.pageSize,
      grouped: params?.grouped ? 1 : undefined,
      resolution_pending: params?.resolutionPending ? 1 : undefined,
      exclude_pending: params?.excludePending ? 1 : undefined,
    })}`),
  upload: async (file: File, sourceId: string, originWorkspaceId?: string) => {
    const workspaceId = originWorkspaceId ?? await ensureDatasourceWorkspaceId();
    if (file.size > 30 * 1024 * 1024) throw new Error(i18n.t('knowledge.list.fileTooLarge'));
    return new Promise<{ version_id: string; quality: { chunk_count: number } }>((resolve, reject) => {
    const reader = new FileReader();
    reader.onerror = () => reject(new Error('文件读取失败'));
    reader.onload = async () => {
      try {
        const dataUrl = String(reader.result ?? '');
        const contentBase64 = dataUrl.split(',', 2)[1] ?? '';
        resolve(await request('/api/dataagent/knowledge/documents/upload', {
          method: 'POST', body: JSON.stringify({ file_name: file.name, content_base64: contentBase64, source_id: sourceId }),
        }, workspaceId));
      } catch (error) { reject(error); }
    };
    reader.readAsDataURL(file);
    });
  },
  /** 批量提交后台抽取：立即返回，状态由文档列表轮询反映。 */
  extractBatch: (versionIds: string[], workspaceId?: string, fingerprint = '') =>
    request<{ queued: string[]; skipped: Array<{ version_id: string; reason: string }> }>(
      '/api/dataagent/knowledge/documents/extract',
      { method: 'POST', body: JSON.stringify({ version_ids: versionIds, estimate_fingerprint: fingerprint }) }, workspaceId,
    ),
  extract: (versionId: string, workspaceId?: string, fingerprint = '') =>
    request<{ candidates: KnowledgeAsset[]; invalid_candidates: unknown[]; status?: string;
      failed_batches?: Array<{ evidence_ids: string[]; reason: string }> }>(
      `/api/dataagent/knowledge/documents/${encodeURIComponent(versionId)}/candidates/extract`,
      { method: 'POST', body: JSON.stringify({ estimate_fingerprint: fingerprint }) }, workspaceId,
    ),
  createAsset: (payload: { asset_type: string; title: string; content: string; scope?: Record<string, unknown>; payload?: Record<string, unknown> }) =>
    request<{ asset: KnowledgeAsset }>('/api/dataagent/knowledge/assets', {
      method: 'POST', body: JSON.stringify({ ...payload, source: { origin: 'manual' } }),
    }),
  update: (assetId: string, payload: { title?: string; content?: string; scope?: Record<string, unknown>; payload?: Record<string, unknown>; source?: Record<string, unknown> }) =>
    request<{ asset: KnowledgeAsset }>(`/api/dataagent/knowledge/assets/${encodeURIComponent(assetId)}/update`, {
      method: 'POST', body: JSON.stringify(payload),
    }),
  transition: (assetId: string, action: 'approve' | 'publish' | 'retire', resolution = '') =>
    request<{ asset: KnowledgeAsset }>(`/api/dataagent/knowledge/assets/${encodeURIComponent(assetId)}/transition`, {
      method: 'POST', body: JSON.stringify({ action, resolution }),
    }),
  /** 已退役条目按来源文档聚合（供「按文档清理」下拉）。 */
  retiredSources: () => request<{ sources: RetiredSource[] }>('/api/dataagent/knowledge/retired/sources'),
  /** 物理清理已退役条目（审计事件保留）；三种条件至少给一个。 */
  purgeRetired: (payload: { older_than_days?: number; document_version_id?: string; all?: boolean }) =>
    request<{ deleted: number; asset_ids: string[] }>('/api/dataagent/knowledge/retired/purge', {
      method: 'POST', body: JSON.stringify(payload),
    }),
  /** 提交知识派生后台任务（L1 schema 正则 + L2 LLM 深化）；绑定数据源时服务端也会自动触发。 */
  runDerivation: () => request<{ status: string; reason?: string; message?: string }>(
    '/api/dataagent/knowledge/schema-enrichment/run', { method: 'POST', body: '{}' }),
  listDocuments: (params?: { page?: number; pageSize?: number }) =>
    request<{ documents: KnowledgeDocument[]; total: number; page: number; page_size: number }>(
      `/api/dataagent/knowledge/documents${buildQuery({ page: params?.page, page_size: params?.pageSize })}`),
  deleteDocument: (versionId: string) =>
    request<{ version_id: string; retired_candidates: string[]; retire_failed: string[] }>(
      `/api/dataagent/knowledge/documents/${encodeURIComponent(versionId)}`, { method: 'DELETE' }),
};
