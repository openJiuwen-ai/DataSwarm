// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
/**
 * utils/engineApi.ts 的单元测试：替换全局 fetch，不访问网络。
 * 运行：npm run test:engine-api（node --test tests/engineApi.test.mjs）
 */
import test from 'node:test';
import assert from 'node:assert/strict';

// toDataApiUrl 缺省读 window.location；Node 下没有 window，给一个最小垫片
globalThis.window = {
  location: { protocol: 'http:', hostname: 'engine.test', origin: 'http://engine.test' },
};

const { EngineApiError, engineRequest, fetchAllPages, pickDeclared, setWorkspaceSource } = await import(
  '../src/utils/engineApi.ts'
);

// Node 下没有 import.meta.env，getDataEngineBase 走生产分支（同源），所以不带开发端口
const ENGINE = 'http://engine.test';
const LIST = '/v1/workspaces/{workspace_id}/data-sources';

/** 当前数据源工作空间（测试里随时切换） */
let currentWorkspace = 'ws-a';
setWorkspaceSource({ ensureId: async () => currentWorkspace, currentId: () => currentWorkspace });

/** 装一个 fetch 桩：记录每次请求，按 handler 回包；handler 收到 (call, ordinal)。 */
function mockFetch(handler) {
  const calls = [];
  globalThis.fetch = async (url, init = {}) => {
    const call = {
      url: new URL(url),
      method: init.method ?? 'GET',
      headers: init.headers ?? {},
      body: init.body,
      cache: init.cache,
      signal: init.signal,
    };
    calls.push(call);
    const reply = handler(call, calls.length);
    return new Response(reply.raw ?? JSON.stringify(reply.body ?? {}), {
      status: reply.status ?? 200,
      statusText: reply.statusText ?? '',
    });
  };
  return calls;
}

/** 跨空间保护的错误：按约定是普通 Error，message 固定为 workspace_changed */
const workspaceChanged = (error) => error instanceof Error && !(error instanceof EngineApiError) && error.message === 'workspace_changed';

/** 等一个 promise 拒绝并交回错误；没有拒绝则让测试失败 */
async function rejection(promise) {
  try {
    await promise;
  } catch (error) {
    return error;
  }
  throw new Error('期望请求被拒绝，但它成功了');
}

const success = (data) => ({ body: { request_id: 'req_1', trace_id: 'tr_1', data } });
const failure = (status, code, message, details, retryable = false) => ({
  status,
  body: { request_id: 'req_9', trace_id: 'tr_9', error: { code, message, retryable, ...(details ? { details } : {}) } },
});
const search = (call) => Object.fromEntries(call.url.searchParams);

test('成功信封只把 data 交给调用方，请求指向知识引擎', async () => {
  const calls = mockFetch(() => success({ types: [{ type_id: 'mysql' }] }));
  const data = await engineRequest('/v1/data-source-types');
  assert.deepEqual(data, { types: [{ type_id: 'mysql' }] });
  assert.equal(calls.length, 1);
  assert.equal(calls[0].url.href, `${ENGINE}/v1/data-source-types`);
  assert.equal(calls[0].method, 'GET');
  assert.equal(calls[0].headers.Accept, 'application/json');
  assert.equal(calls[0].body, undefined);
  assert.equal('Idempotency-Key' in calls[0].headers, false);
});

test('错误信封转成 EngineApiError：码、状态、details、可重试、request_id', async () => {
  mockFetch(() => failure(422, 'VALIDATION_FAILED', '请求体校验失败', { fields: [{ name: 'title', message: '不能为空' }] }));
  const error = await rejection(engineRequest('/v1/workspaces', { method: 'POST', body: {} }));
  assert.ok(error instanceof EngineApiError);
  assert.equal(error.name, 'EngineApiError');
  assert.equal(error.code, 'VALIDATION_FAILED');
  assert.equal(error.status, 422);
  assert.equal(error.message, '请求体校验失败');
  assert.deepEqual(error.details, { fields: [{ name: 'title', message: '不能为空' }] });
  assert.equal(error.retryable, false);
  assert.equal(error.requestId, 'req_9');
  assert.equal(error.traceId, 'tr_9');
});

test('可重试的错误保留 retryable；没有信封的响应用 errorMessage 兜底并记 HTTP 状态码', async () => {
  let reply = failure(503, 'SOURCE_UNAVAILABLE', '数据源暂时不可达', {}, true);
  mockFetch(() => reply);
  const retryable = await rejection(engineRequest('/v1/workspaces'));
  assert.ok(retryable instanceof EngineApiError);
  assert.equal(retryable.code, 'SOURCE_UNAVAILABLE');
  assert.equal(retryable.retryable, true);

  reply = { status: 502, raw: '<html>Bad Gateway</html>', statusText: 'Bad Gateway' };
  const gateway = await rejection(engineRequest('/v1/workspaces', { errorMessage: '暂时无法读取语义资料' }));
  assert.ok(gateway instanceof EngineApiError);
  assert.equal(gateway.code, 'HTTP_502');
  assert.equal(gateway.status, 502);
  assert.equal(gateway.message, '暂时无法读取语义资料');
  assert.deepEqual(gateway.details, {});
});

test('工作空间进路径、不进查询参数，也不带 X-Workspace-Id；路径参数逐个编码', async () => {
  const calls = mockFetch(() => success({ workspace_id: 'ws-x', items: [] }));
  await engineRequest(`${LIST}/{source_id}:probe`, {
    path: { workspace_id: 'ws-x', source_id: 'a/b' },
    query: { source_id: 's1', empty: '', none: undefined, nothing: null, n: 0, flag: false },
  });
  const call = calls[0];
  assert.equal(call.url.origin, ENGINE);
  assert.equal(call.url.pathname, '/v1/workspaces/ws-x/data-sources/a%2Fb:probe');
  assert.deepEqual(search(call), { source_id: 's1', n: '0', flag: 'false' });
  assert.equal('X-Workspace-Id' in call.headers, false);
  assert.equal(call.url.searchParams.has('workspace_id'), false);
});

test('没显式给 workspace_id 时用当前空间；路径参数为空是编程错误', async () => {
  const calls = mockFetch(() => success({ workspace_id: currentWorkspace }));
  await engineRequest(LIST);
  assert.equal(calls[0].url.pathname, '/v1/workspaces/ws-a/data-sources');

  currentWorkspace = 'ws-b';
  await engineRequest(LIST, { path: { workspace_id: '' } });
  assert.equal(calls[1].url.pathname, '/v1/workspaces/ws-b/data-sources');
  currentWorkspace = 'ws-a';

  await assert.rejects(engineRequest(`${LIST}/{source_id}`, { path: { source_id: '' } }), /source_id 不能为空/);
  assert.equal(calls.length, 2);
});

test('未声明的查询参数不会被发出：pickDeclared 只留声明过的键，空值一律不发', async () => {
  const picked = pickDeclared(
    { view: 'graph', page: 3, q: '', sort: 'name', focus: undefined, table_id: null, kind: 'metric' },
    ['view', 'q', 'sort', 'focus', 'table_id'],
  );
  assert.deepEqual(picked, { view: 'graph', sort: 'name' });
  const calls = mockFetch(() => success({ workspace_id: 'ws-a' }));
  await engineRequest('/v1/workspaces/{workspace_id}/semantic/browse', { query: picked });
  assert.deepEqual(search(calls[0]), { view: 'graph', sort: 'name' });
});

test('POST 自动带新的 Idempotency-Key 和 JSON 头；GET / PATCH / DELETE 不带；undefined 字段不进请求体', async () => {
  const calls = mockFetch(() => success({ workspace_id: 'ws-a' }));
  await engineRequest(LIST, { method: 'POST', body: { a: 1, b: undefined } });
  await engineRequest(LIST, { method: 'POST' });
  await engineRequest(`${LIST}/{source_id}`, { method: 'PATCH', path: { source_id: 's1' }, body: { type: 'mysql' } });
  await engineRequest(`${LIST}/{source_id}`, { method: 'DELETE', path: { source_id: 's1' } });
  await engineRequest(LIST);

  const keys = calls.map((call) => call.headers['Idempotency-Key']);
  assert.match(keys[0], /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/);
  assert.match(keys[1], /^[0-9a-f]{8}-/);
  assert.notEqual(keys[0], keys[1]);
  assert.equal(calls[0].headers['Content-Type'], 'application/json');
  assert.equal(calls[0].body, '{"a":1}');
  assert.equal(calls[1].headers['Content-Type'], undefined);
  assert.equal(calls[1].body, undefined);
  for (const index of [2, 3, 4]) assert.equal(keys[index], undefined);
  assert.equal(calls[2].method, 'PATCH');
  assert.equal(calls[3].method, 'DELETE');
});

test('AbortSignal 与 cache 透传', async () => {
  const calls = mockFetch(() => success({ workspace_id: 'ws-a', items: [] }));
  const controller = new AbortController();
  await engineRequest(LIST, { signal: controller.signal, cache: 'no-store' });
  assert.equal(calls[0].signal, controller.signal);
  assert.equal(calls[0].cache, 'no-store');
});

test('workspace_changed：响应回显的 workspace_id 与请求时的空间不一致', async () => {
  mockFetch(() => success({ workspace_id: 'ws-other' }));
  await assert.rejects(engineRequest(LIST, { path: { workspace_id: 'ws-a' } }), workspaceChanged);
});

test('workspace_changed：等待期间用户切换了空间（按当前空间解析的请求）', async () => {
  mockFetch(() => {
    currentWorkspace = 'ws-b';
    return success({ workspace_id: 'ws-a', items: [] });
  });
  await assert.rejects(engineRequest(LIST), workspaceChanged);
  currentWorkspace = 'ws-a';
});

test('调用方显式指定空间的请求不因 afterwards 切换而丢弃，但仍校验回显', async () => {
  mockFetch(() => {
    currentWorkspace = 'ws-b';
    return success({ workspace_id: 'ws-a', items: [1] });
  });
  const data = await engineRequest(LIST, { path: { workspace_id: 'ws-a' } });
  assert.deepEqual(data.items, [1]);
  currentWorkspace = 'ws-a';

  mockFetch(() => {
    currentWorkspace = 'ws-b';
    return success({ workspace_id: 'ws-b', items: [1] });
  });
  await assert.rejects(engineRequest(LIST, { path: { workspace_id: 'ws-a' } }), workspaceChanged);
  currentWorkspace = 'ws-a';
});

test('不属于工作空间的接口不做跨空间校验', async () => {
  mockFetch(() => success({ notify_forwarded: false, workspace: { workspace_id: 'ws-z' } }));
  const data = await engineRequest('/v1/workspaces', { method: 'POST', body: { name: 'z' } });
  assert.equal(data.workspace.workspace_id, 'ws-z');
});

test('取完所有页：合并 items、沿 next_page_token 翻页、保留每页载荷', async () => {
  const pages = [
    { items: [1, 2], next_page_token: 't2', total: 5, status_counts: { candidate: 5 } },
    { items: [3, 4], next_page_token: 't3', total: 5, status_counts: { candidate: 5 } },
    { items: [5], next_page_token: '', total: 5, status_counts: { candidate: 5 } },
  ];
  const calls = mockFetch((_call, ordinal) => success({ workspace_id: 'ws-a', ...pages[ordinal - 1] }));
  const controller = new AbortController();
  const result = await fetchAllPages(LIST, {
    pageSize: 2,
    query: { source_id: 's1', q: '' },
    path: { workspace_id: 'ws-a' },
    signal: controller.signal,
    cache: 'no-store',
  });
  assert.deepEqual(result.items, [1, 2, 3, 4, 5]);
  assert.equal(result.pages.length, 3);
  assert.deepEqual(result.pages[0].status_counts, { candidate: 5 });
  assert.deepEqual(
    calls.map((call) => search(call)),
    [
      { source_id: 's1', page_size: '2' },
      { source_id: 's1', page_size: '2', page_token: 't2' },
      { source_id: 's1', page_size: '2', page_token: 't3' },
    ],
  );
  assert.ok(calls.every((call) => call.signal === controller.signal && call.cache === 'no-store'));
  assert.ok(calls.every((call) => call.url.pathname === '/v1/workspaces/ws-a/data-sources'));
});

test('取完所有页：空游标即最后一页；空页仍给游标时也停止，不会死循环', async () => {
  let calls = mockFetch(() => success({ workspace_id: 'ws-a', items: [1], next_page_token: '', total: 1 }));
  let result = await fetchAllPages(LIST, { pageSize: 500 });
  assert.deepEqual(result.items, [1]);
  assert.equal(calls.length, 1);

  calls = mockFetch(() => success({ workspace_id: 'ws-a', items: [], next_page_token: 'again', total: 99 }));
  result = await fetchAllPages(LIST, { pageSize: 500 });
  assert.deepEqual(result.items, []);
  assert.equal(result.pages.length, 1);
  assert.equal(calls.length, 1);
});

test('列表某页出错时整个取页失败，错误原样抛出', async () => {
  mockFetch((_call, ordinal) => (ordinal === 2 ? failure(400, 'INVALID_PAGE_TOKEN', 'page_token 无效') : success({ workspace_id: 'ws-a', items: [1], next_page_token: 't2' })));
  const error = await rejection(fetchAllPages(LIST, { pageSize: 1 }));
  assert.ok(error instanceof EngineApiError);
  assert.equal(error.code, 'INVALID_PAGE_TOKEN');
});
