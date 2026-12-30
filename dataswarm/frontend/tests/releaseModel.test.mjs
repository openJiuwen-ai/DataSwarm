// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
// 语义版本页纯逻辑的 node --test 单测：短码、字节数、分节差与净差。
import test from 'node:test';
import assert from 'node:assert/strict';
import {
  shortReleaseId,
  formatBytes,
  isExpiredAt,
  sectionDiffs,
  groupedCounts,
  shortTimestamp,
  netDiff,
} from '../src/features/release/releaseModel.ts';

test('shortReleaseId 短编号原样、长编号截断加省略号', () => {
  assert.equal(shortReleaseId('rel_abc12345'), 'rel_abc12345');
  assert.equal(shortReleaseId('rel_20261228_abcdef123456'), 'rel_20261228_a…');
  assert.equal(shortReleaseId('rel_x', 3), 'rel…');
});

test('formatBytes 按量级取整，两位内保留一位小数', () => {
  assert.equal(formatBytes(0), '0 B');
  assert.equal(formatBytes(512), '512 B');
  assert.equal(formatBytes(2048), '2 KB');
  assert.equal(formatBytes(1536), '1.5 KB');
  assert.equal(formatBytes(15 * 1024 * 1024), '15 MB');
  assert.equal(formatBytes(2.5 * 1024 * 1024), '2.5 MB');
});

test('sectionDiffs 取分节并集，缺的分节按 0 计并排序', () => {
  const rows = sectionDiffs(
    { glossary: 12, metrics: 8, knowledge_assets: 5 },
    { glossary: 10, metrics: 8 },
  );
  assert.deepEqual(
    rows.map((row) => [row.section, row.working, row.active, row.delta]),
    [
      ['glossary', 12, 10, 2],
      ['knowledge_assets', 5, 0, 5],
      ['metrics', 8, 8, 0],
    ],
  );
});

test('netDiff 是分节差之和，正负相抵为 0', () => {
  assert.equal(netDiff({ a: 5, b: 3 }, { a: 3, b: 3 }), 2);
  assert.equal(netDiff({ a: 5 }, { b: 7 }), -2);
  assert.equal(netDiff({ a: 2, b: 1 }, { a: 1, b: 2 }), 0);
  assert.equal(netDiff({}, {}), 0);
});

test('isExpiredAt 只按可解析的 ISO 时刻判断，解析失败交给服务端兜底', () => {
  assert.equal(isExpiredAt('2000-01-01T00:00:00+00:00'), true);
  assert.equal(isExpiredAt('2999-01-01T00:00:00+00:00'), false);
  assert.equal(isExpiredAt('not-a-date'), false);
});

test('groupedCounts 按全图知识类型和业务关系统计，不计分节行、分析示例和物理绑定', () => {
  const graph = {
    items: ['entity', 'entity', 'term', 'metric', 'metric', 'rule', 'mapping', 'example'].map(
      (kind, index) => ({ id: String(index), kind, details: {} }),
    ),
    edges: [{ source: '0', target: '1' }],
    tables: [{ id: 'physical' }],
    views: [{ members: ['1'] }],
  };
  assert.deepEqual(groupedCounts(graph).map(({ label, count }) => [label, count]), [
    ['实体', 2], ['术语与指标', 3], ['规则与映射', 2], ['关系', 1],
  ]);
  assert.deepEqual(groupedCounts({ items: [], edges: [] }).map(({ count }) => count), [0, 0, 0, 0]);
});

test('发布预览只计已发布的知识和两端都已发布的关系', () => {
  const items = ['published', 'candidate', 'approved', 'outdated'].map((status) => ({
    id: status, kind: 'rule', details: { status },
  }));
  const edges = items.slice(1).map(({ id }) => ({ source: id, target: 'published' }));
  assert.deepEqual(groupedCounts({ items, edges }).map(({ count }) => count), [0, 0, 1, 0]);
});

test('shortTimestamp 紧凑显示时间（可选带年份）；不可解析原样返回', () => {
  const iso = new Date(2026, 11, 28, 11, 34, 0).toISOString();
  assert.equal(shortTimestamp(iso), '12-28 11:34');
  assert.equal(shortTimestamp(iso, true), '2026-12-28 11:34');
  assert.equal(shortTimestamp('not-a-date'), 'not-a-date');
});
