// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
/**
 * 语义版本页的纯展示逻辑：短码、字节数、未发布变更差。
 * 不发请求也不碰 store，可在 node --test 里单独验证。
 */
import type { WorkbenchData } from '../semanticBrowser/workbenchApi';
import type { AssetCounts } from './api';

/** 版本短码：超长编号只保留开头一段加省略号，完整编号放 title 提示。 */
export function shortReleaseId(releaseId: string, keep = 14): string {
  return releaseId.length <= keep ? releaseId : `${releaseId.slice(0, keep)}…`;
}

/** 包大小的紧凑显示：按字节取最接近的量级，小于 1 KB 时直接显示字节数。 */
export function formatBytes(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  const kb = bytes / 1024;
  if (kb < 1024) return `${kb >= 10 ? Math.round(kb) : Math.round(kb * 10) / 10} KB`;
  const mb = kb / 1024;
  return `${mb >= 10 ? Math.round(mb) : Math.round(mb * 10) / 10} MB`;
}

export interface SectionDiff {
  section: string;
  working: number;
  active: number;
  /** 正数表示工作副本比生效版本多出的行数，负数表示少。 */
  delta: number;
}

/** 各内容分节的工作副本与生效版本行数差：分节并集按名称排序，缺的分节按 0 计。 */
export function sectionDiffs(working: AssetCounts, active: AssetCounts): SectionDiff[] {
  const sections = [...new Set([...Object.keys(working), ...Object.keys(active)])].sort();
  return sections.map((section) => {
    const from = working[section] ?? 0;
    const to = active[section] ?? 0;
    return { section, working: from, active: to, delta: from - to };
  });
}

/** 未发布变更的净行数：各分节差值之和（工具栏 `↑N` 里的 N）。 */
export function netDiff(working: AssetCounts, active: AssetCounts): number {
  return sectionDiffs(working, active).reduce((sum, row) => sum + row.delta, 0);
}

/** 到期时刻是否已过（本地时钟）：无法解析的字符串视为未过期，由服务端兜底校验。 */
export function isExpiredAt(iso: string): boolean {
  const time = Date.parse(iso);
  const expired = Number.isFinite(time) && time <= Date.now();
  return expired;
}

/** 版本图与发布预览共用知识目录口径，不把存储分节、物理绑定或分析示例当作规则。 */
export function groupedCounts({ items, edges }: Pick<WorkbenchData, 'items' | 'edges'>) {
  const published = new Set<string>();
  let entities = 0;
  let concepts = 0;
  let rules = 0;
  for (const { id, kind, details } of items) {
    // 工作台预览另含候选、待审核和已过时的知识；版本图本身只含正式知识。
    if (details.status && details.status !== 'published') continue;
    published.add(id);
    if (kind === 'entity') entities++;
    else if (kind === 'term' || kind === 'metric') concepts++;
    else if (kind === 'rule' || kind === 'mapping') rules++;
  }
  const relations = edges.filter(({ source, target }) => published.has(source) && published.has(target));
  return [
    { label: '实体', group: 'entity', count: entities },
    { label: '术语与指标', group: 'term', count: concepts },
    { label: '规则与映射', group: 'rule', count: rules },
    { label: '关系', group: 'relation', count: relations.length },
  ];
}

/** 时间戳的紧凑显示：`2026-12-28T11:34:17+08:00` → `12-28 11:34`（可带年份）；不可解析时原样返回。 */
export function shortTimestamp(iso: string, withYear = false): string {
  const time = Date.parse(iso);
  if (!Number.isFinite(time)) return iso;
  const date = new Date(time);
  const pad = (value: number) => String(value).padStart(2, '0');
  const monthDay = `${pad(date.getMonth() + 1)}-${pad(date.getDate())}`;
  const hourMinute = `${pad(date.getHours())}:${pad(date.getMinutes())}`;
  const text = `${monthDay} ${hourMinute}`;
  return withYear ? `${date.getFullYear()}-${text}` : text;
}