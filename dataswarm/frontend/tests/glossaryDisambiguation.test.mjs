// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
/**
 * features/dashboard/api/glossaryDisambiguation.ts 的单元测试：把 /v1 术语创建接口的各种回答归一成界面可用的结果。
 * 运行：npm run test:glossary-disambiguation
 */
import test from 'node:test';
import assert from 'node:assert/strict';

const { classifyCreateTermResponse } = await import(
  '../src/features/dashboard/api/glossaryDisambiguation.ts'
);

const warning = { term_id: 'term_amount', name: '订单金额', definition: '订单总金额', relation: 'conflict' };
/** 解析后的候选项把缺失的字段补成 undefined；比较时只看有值的字段 */
const present = (items) => JSON.parse(JSON.stringify(items));

test('创建成功：从 data 里取术语、投影状态和消歧结论', () => {
  const outcome = classifyCreateTermResponse(201, {
    data: {
      term: { term_id: 'term_1', name: '退款金额' },
      sync: { graph: { status: 'ok' }, vector: { status: 'skipped', reason: 'embedding_not_configured' } },
      disambiguation: { mode: 'auto', decision: 'created', warnings: [warning] },
    },
  }, 'manual');
  assert.equal(outcome.kind, 'created');
  assert.equal(outcome.term.term_id, 'term_1');
  assert.deepEqual(outcome.sync.vector, { status: 'skipped', reason: 'embedding_not_configured' });
  assert.equal(outcome.disambiguation.mode, 'auto');
  assert.deepEqual(present(outcome.disambiguation.warnings), [{
    term_id: 'term_amount', name: '订单金额', definition: '订单总金额', relation: 'conflict',
  }]);
});

test('201 的信封里没有术语：按无效响应处理', () => {
  const outcome = classifyCreateTermResponse(201, { data: { sync: {} } });
  assert.deepEqual(outcome, { kind: 'error', message: 'invalid_response', status: 201 });
});

test('409 冲突：说明取 error.message，模式和候选取自 error.details', () => {
  const outcome = classifyCreateTermResponse(409, {
    error: {
      code: 'DISAMBIGUATION_CONFLICT', message: '与已有术语冲突', retryable: false,
      details: { mode: 'auto', decision: 'blocked', suggestions: [warning] },
    },
  });
  assert.equal(outcome.kind, 'conflict');
  assert.equal(outcome.mode, 'auto');
  assert.equal(outcome.detail, '与已有术语冲突');
  // 候选项逐个字段取出，缺失的字段留空
  assert.deepEqual(present(outcome.suggestions), [{
    term_id: 'term_amount', name: '订单金额', definition: '订单总金额', relation: 'conflict',
  }]);
});

test('503 模型不可用：原因和说明各自取自 details 和 message', () => {
  assert.deepEqual(
    classifyCreateTermResponse(503, {
      error: { code: 'SEMANTIC_UNAVAILABLE', message: '模型暂时不可用', retryable: true, details: { reason: 'llm' } },
    }),
    { kind: 'semantic_unavailable', reason: 'llm', detail: '模型暂时不可用' },
  );
});

test('422 业务校验失败：错误码和业务层的原话', () => {
  assert.deepEqual(
    classifyCreateTermResponse(422, { error: { code: 'VALIDATION_FAILED', message: '术语名（name）不能为空' } }),
    { kind: 'invalid', error: 'VALIDATION_FAILED', detail: '术语名（name）不能为空' },
  );
});

test('其他失败：带状态码和说明；没有说明时用错误码', () => {
  assert.deepEqual(
    classifyCreateTermResponse(500, { error: { code: 'INTERNAL_ERROR', message: '处理请求时出错' } }),
    { kind: 'error', message: '处理请求时出错', status: 500 },
  );
  assert.deepEqual(classifyCreateTermResponse(502, {}), { kind: 'error', message: 'HTTP 502', status: 502 });
});
