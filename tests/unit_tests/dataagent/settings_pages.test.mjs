// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import { setImmediate } from 'node:timers/promises';
import { runInNewContext } from 'node:vm';

for (const domain of ['graph', 'embedding']) {
  test(`${domain} loads automatically, retries and submits to the injected endpoint`, async () => {
    const root = new URL(`../../../dataswarm/extension/${domain}_settings/assets/`, import.meta.url);
    const html = readFileSync(new URL('index.html', root), 'utf8');
    const script = readFileSync(new URL('settings.js', root), 'utf8');
    const elements = new Map(Array.from(html.matchAll(/id="(\w+)"/g), ([, id]) =>
      [id, { value: '', checked: false, classList: { toggle() {} } }]));
    const el = id => elements.get(id);
    const endpoint = 'https://engine.example/prefix/config';
    const calls = [];
    const page = {
      URL, AbortSignal,
      location: new URL('https://ui.example/settings?engine=https://other.invalid'),
      document: {
        getElementById: el,
        querySelector: selector => selector === 'meta[name="settings-api"]' && { content: endpoint },
        querySelectorAll: () => Array.from(elements.values()),
      },
      window: { addEventListener() {} },
      async fetch(url, options) {
        calls.push([url, options]);
        if (calls.length === 1) throw new Error('offline');
        // /v1 成功信封：配置在 data 里（settings.js 只读 payload.data）
        return { ok: true, json: async () => ({ data: {
          revision: 7, enabled: false, base_url: '', model: '', uri: '', username: '', database: 'neo4j',
        } }) };
      },
    };
    runInNewContext(script, page);
    await setImmediate();
    assert.equal(calls.length, 1);
    assert.equal(el('retry').hidden, false);
    await el('test').onclick();
    assert.equal(calls.length, 1);
    await el('retry').onclick();
    assert.equal(el('settings').hidden, false);
    assert.equal(el('retry').hidden, true);
    el('password').value = 'draft';
    await el('test').onclick();
    assert.equal(el('password').value, 'draft');
    el('settings').onsubmit({ preventDefault() {} });
    await setImmediate();
    assert.equal(el('password').value, '');
    assert.deepEqual(calls.map(([url, options]) => [url, options.method]), [
      [endpoint, 'GET'], [endpoint, 'GET'], [endpoint + ':test', 'POST'], [endpoint, 'PUT'],
    ]);
    for (const [, options] of calls) {
      assert.equal(options.credentials, 'omit');
      assert.equal(options.redirect, 'error');
      assert.equal(options.headers.Authorization, undefined);
      if (options.method === 'GET') continue;
      const body = JSON.parse(options.body);
      assert.equal(body.revision, 7);
      assert.equal(body[domain === 'graph' ? 'password' : 'api_key'], 'draft');
    }
  });
}
