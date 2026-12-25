// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
import { EngineApiError, engineRequest, fetchAllPages, pickDeclared, type EnginePage, type QueryValue } from '../../../utils/engineApi';
import i18n from '../../../i18n';

export class ExtractionAdmissionError extends Error {
  constructor(public readonly decision: string, public readonly estimatedBatches: number,
    public readonly fingerprint: string) {
    super(decision);
  }
}

const BASE = '/v1/workspaces/{workspace_id}/knowledge';
/** 各列表接口 page_size 的上限（OpenAPI）：先按上限取完所有页，再在客户端切出页码窗口 */
const ASSETS_PAGE_SIZE_MAX = 500;
const DOCUMENTS_PAGE_SIZE_MAX = 200;
const RETIRED_SOURCES_PAGE_SIZE_MAX = 500;
/** 准入门禁的稳定错误码（409）→ 评审页沿用的 decision */
const ADMISSION_DECISIONS: Record<string, string> = {
  CONFIRMATION_REQUIRED: 'confirmation_required',
  EXTRACTION_SCOPE_TOO_LARGE: 'extraction_scope_too_large',
};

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

/** 请求体校验失败（422 VALIDATION_FAILED）时服务端把逐字段的原因放在 details.fields 里，一并给用户看。 */
function fieldMessages(details: Record<string, unknown>): string {
  const fields = details.fields;
  if (!Array.isArray(fields)) return '';
  return fields
    .map((field) => (typeof field === 'object' && field !== null ? (field as { message?: unknown }).message : undefined))
    .filter((message): message is string => typeof message === 'string')
    .join('；');
}

/** 后端错误 → 中文引导文案（技术细节保留在括号里，方便排查）。错误种类按稳定错误码判断，不靠文字。 */
function friendlyError(error: EngineApiError): Error {
  const code = error.code;
  const raw = error.message + fieldMessages(error.details);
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
  if (code === 'PDF_HAS_NO_TEXT_LAYER') {
    return new Error('该 PDF 无文字层（扫描件/纯图片），请先 OCR 生成文字版后再上传');
  }
  if (code === 'DOCUMENT_TEXT_EMPTY') {
    return new Error('文档没有可识别的文字内容（正文为空），请检查文件内容');
  }
  if (code === 'DOCUMENT_ENCODING_AMBIGUOUS') {
    return new Error('无法可靠识别文档编码，请转换为 UTF-8 后重新上传');
  }
  if (code === 'DOCUMENT_TEXT_CORRUPTED') {
    return new Error('文档中无法可靠识别的文字比例过高，请检查文件内容或转换格式后重新上传');
  }
  if (code === 'DOCUMENT_QUALITY_BLOCKED') {
    return new Error('文档质量检查未通过，无法开始知识抽取');
  }
  if (code === 'DOCUMENT_CHUNKING_EMPTY') {
    return new Error('文档清洗后没有可用于抽取的正文片段，请检查文件内容');
  }
  if (code === 'DOCUMENT_SIZE_LIMIT') {
    return new Error('文档超过大小上限，请拆分或压缩后重新上传');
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

interface CallOptions {
  method?: 'GET' | 'POST' | 'PATCH' | 'DELETE';
  path?: Record<string, string | undefined>;
  query?: Record<string, QueryValue>;
  body?: unknown;
}

/**
 * 发一次业务知识请求。`originWorkspaceId` 是调用方发起时所在的空间：显式给出时结果属于它，
 * 不因用户 afterwards 切换空间而丢弃（请求层仍校验回显）；缺省时由请求层按当前空间解析并做跨空间保护。
 */
async function call<T>(template: string, options: CallOptions, originWorkspaceId?: string): Promise<T> {
  try {
    return await engineRequest<T>(template, { ...options, path: { ...options.path, workspace_id: originWorkspaceId } });
  } catch (error) {
    if (!(error instanceof EngineApiError)) throw error;
    const decision = ADMISSION_DECISIONS[error.code];
    if (decision) {
      throw new ExtractionAdmissionError(
        decision,
        Number(error.details.estimated_batches) || 0,
        String(error.details.estimate_fingerprint ?? ''),
      );
    }
    throw friendlyError(error);
  }
}

function pageNumber(page: EnginePage<unknown> | undefined, key: string): number | undefined {
  const value = page?.[key];
  return typeof value === 'number' ? value : undefined;
}

function pageCounters(page: EnginePage<unknown> | undefined, key: string): Record<string, number> | undefined {
  const value = page?.[key];
  return typeof value === 'object' && value !== null ? (value as Record<string, number>) : undefined;
}

/** 取完所有页后按调用方的页码切窗口：page / pageSize 缺省或非正数表示不分页（与旧接口一致）。 */
function pageWindow<T>(all: T[], page?: number, pageSize?: number): T[] {
  if (!page || !pageSize || page <= 0 || pageSize <= 0) return all;
  return all.slice((page - 1) * pageSize, page * pageSize);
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

/** 列表第一页里的计数（各页相同，服务端按整个工作空间算），有就带上。 */
function listCounters(first: EnginePage<unknown> | undefined): Partial<AssetListResult> {
  const status_counts = pageCounters(first, 'status_counts');
  const type_counts = pageCounters(first, 'type_counts');
  const pending_count = pageNumber(first, 'pending_count');
  return {
    ...(status_counts ? { status_counts } : {}),
    ...(type_counts ? { type_counts } : {}),
    ...(pending_count !== undefined ? { pending_count } : {}),
  };
}

export const knowledgeApi = {
  cloneCandidate: (assetId: string) => call<{ asset: KnowledgeAsset; incoming_references: Array<{ asset_id: string; title: string; status: string }> }>(
    `${BASE}/assets/{asset_id}:clone`,
    { method: 'POST', path: { asset_id: assetId }, body: {} },
  ),
  /** grouped/resolution_pending/exclude_pending 为评审目录分区专用（可独立或组合）：
   *  grouped=1 同标题 ∪ 同义判定链成组；resolution_pending=1 只返回有待决策的候选；
   *  exclude_pending=1 排除待澄清候选（【待审核】页签与待澄清目录互斥分区）。
   *  接口是游标分页（items / next_page_token）：这里按上限取完所有页，再按 page / pageSize
   *  切窗口并回显页码，评审页的页码语义不变；计数（status_counts 等）取第一页的。 */
  listAssets: async (params?: { status?: string; type?: string; page?: number; pageSize?: number;
    grouped?: boolean; resolutionPending?: boolean; excludePending?: boolean }): Promise<AssetListResult> => {
    const query: Record<string, QueryValue> = {
      status: params?.status,
      type: params?.type,
      grouped: params?.grouped ? 'true' : undefined,
      resolution_pending: params?.resolutionPending ? 'true' : undefined,
      exclude_pending: params?.excludePending ? 'true' : undefined,
    };
    const page = params?.page ?? 0;
    const pageSize = params?.pageSize ?? 0;
    if (params?.grouped) {
      const { items, pages } = await fetchAllPages<KnowledgeAssetGroup>(`${BASE}/assets`, { pageSize: ASSETS_PAGE_SIZE_MAX, query });
      const first = pages[0];
      // 分组形态只有组（assets 与旧接口一样为空）；total 随组内成员走，页数按 total_groups 算
      return {
        assets: [],
        total: pageNumber(first, 'total') ?? items.reduce((sum, group) => sum + group.member_count, 0),
        page,
        page_size: pageSize,
        groups: pageWindow(items, page, pageSize),
        total_groups: pageNumber(first, 'total_groups') ?? items.length,
        ...listCounters(first),
      };
    }
    const { items, pages } = await fetchAllPages<KnowledgeAsset>(`${BASE}/assets`, { pageSize: ASSETS_PAGE_SIZE_MAX, query });
    const first = pages[0];
    const filtered_total = pageNumber(first, 'filtered_total');
    return {
      assets: pageWindow(items, page, pageSize),
      // total 是排除前全量（页签计数语义）；exclude_pending 时页数按 filtered_total 算
      total: pageNumber(first, 'total') ?? items.length,
      page,
      page_size: pageSize,
      ...listCounters(first),
      ...(filtered_total !== undefined ? { filtered_total } : {}),
    };
  },
  upload: async (file: File, sourceId: string, originWorkspaceId?: string) => {
    if (file.size > 30 * 1024 * 1024) throw new Error(i18n.t('knowledge.list.fileTooLarge'));
    return new Promise<{ version_id: string; quality: { chunk_count: number } }>((resolve, reject) => {
    const reader = new FileReader();
    reader.onerror = () => reject(new Error('文件读取失败'));
    reader.onload = async () => {
      try {
        const dataUrl = String(reader.result ?? '');
        const contentBase64 = dataUrl.split(',', 2)[1] ?? '';
        resolve(await call(`${BASE}/documents:upload`, {
          method: 'POST', body: { file_name: file.name, content_base64: contentBase64, source_id: sourceId },
        }, originWorkspaceId));
      } catch (error) { reject(error); }
    };
    reader.readAsDataURL(file);
    });
  },
  /** 批量提交后台抽取：立即返回，状态由文档列表轮询反映。 */
  extractBatch: (versionIds: string[], workspaceId?: string, fingerprint = '') =>
    call<{ queued: string[]; skipped: Array<{ version_id: string; reason: string }> }>(
      `${BASE}/documents:extract`,
      { method: 'POST', body: { version_ids: versionIds, estimate_fingerprint: fingerprint } }, workspaceId,
    ),
  extract: (versionId: string, workspaceId?: string, fingerprint = '') =>
    call<{ candidates: KnowledgeAsset[]; invalid_candidates: unknown[]; status?: string;
      failed_batches?: Array<{ evidence_ids: string[]; reason: string }> }>(
      `${BASE}/documents/{version_id}:extract`,
      { method: 'POST', path: { version_id: versionId }, body: { estimate_fingerprint: fingerprint } }, workspaceId,
    ),
  createAsset: (payload: { asset_type: string; title: string; content: string; scope?: Record<string, unknown>; payload?: Record<string, unknown> }) =>
    call<{ asset: KnowledgeAsset }>(`${BASE}/assets`, {
      method: 'POST', body: { ...payload, source: { origin: 'manual' } },
    }),
  /** 只传接口声明的字段（title / content / scope / source / payload），PATCH …/knowledge/assets/{asset_id}。 */
  update: (assetId: string, payload: { title?: string; content?: string; scope?: Record<string, unknown>; payload?: Record<string, unknown>; source?: Record<string, unknown> }) =>
    call<{ asset: KnowledgeAsset }>(`${BASE}/assets/{asset_id}`, {
      method: 'PATCH', path: { asset_id: assetId }, body: pickDeclared(payload, ['title', 'content', 'scope', 'source', 'payload']),
    }),
  transition: (assetId: string, action: 'approve' | 'publish' | 'retire', resolution = '') =>
    call<{ asset: KnowledgeAsset }>(`${BASE}/assets/{asset_id}:transition`, {
      method: 'POST', path: { asset_id: assetId }, body: { action, resolution },
    }),
  /** 已退役条目按来源文档聚合（供「按文档清理」下拉）；列表 items 拼回 sources。 */
  retiredSources: async (): Promise<{ sources: RetiredSource[] }> => {
    const { items } = await fetchAllPages<RetiredSource>(`${BASE}/retired/sources`, { pageSize: RETIRED_SOURCES_PAGE_SIZE_MAX });
    return { sources: items };
  },
  /** 物理清理已退役条目（审计事件保留）；三种条件至少给一个。 */
  purgeRetired: (payload: { older_than_days?: number; document_version_id?: string; all?: boolean }) =>
    call<{ deleted: number; asset_ids: string[] }>(`${BASE}/retired:purge`, {
      method: 'POST', body: payload,
    }),
  /** 提交知识派生后台任务（L1 schema 正则 + L2 LLM 深化）；绑定数据源时服务端也会自动触发。 */
  runDerivation: () => call<{ status: string; reason?: string; message?: string }>(
    `${BASE}/schema-enrichment:run`, { method: 'POST', body: {} }),
  /** 文档列表是游标分页：取完所有页后按 page / pageSize 切窗口并回显页码。 */
  listDocuments: async (params?: { page?: number; pageSize?: number }): Promise<{ documents: KnowledgeDocument[]; total: number; page: number; page_size: number }> => {
    const { items, pages } = await fetchAllPages<KnowledgeDocument>(`${BASE}/documents`, { pageSize: DOCUMENTS_PAGE_SIZE_MAX });
    return {
      documents: pageWindow(items, params?.page, params?.pageSize),
      total: pageNumber(pages[0], 'total') ?? items.length,
      page: params?.page ?? 0,
      page_size: params?.pageSize ?? 0,
    };
  },
  deleteDocument: (versionId: string) =>
    call<{ version_id: string; retired_candidates: string[]; retire_failed: string[] }>(
      `${BASE}/documents/{version_id}`, { method: 'DELETE', path: { version_id: versionId } }),
};
