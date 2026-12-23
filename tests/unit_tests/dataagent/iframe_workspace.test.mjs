// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
import assert from 'node:assert/strict';
import { createRequire } from 'node:module';
import { fileURLToPath } from 'node:url';
import test from 'node:test';

const host = new URL('../../../jiuwenswarm/channels/web/frontend/', import.meta.url);
const require = createRequire(new URL('package.json', host));
const { JSDOM } = require('jsdom');
const { buildSync } = require('esbuild');
const React = require('react');
const { act, createElement } = React;

function bundle(source, root = host) {
  const { outputFiles } = buildSync({
    stdin: { contents: source, resolveDir: fileURLToPath(root), loader: 'tsx' },
    bundle: true, platform: 'node', format: 'cjs', write: false,
    jsx: 'automatic',
    external: ['react', 'react-dom', 'react-dom/*', 'react/*', '*.svg?react'],
    loader: { '.css': 'empty', '.svg': 'empty' }, define: { 'import.meta.env': '{}' },
  });
  const module = { exports: {} };
  const load = (id) => id.endsWith('.svg?react') ? () => null : require(id);
  new Function('require', 'module', 'exports', outputFiles[0].text)(load, module, module.exports);
  return module.exports;
}

function setup(url) {
  const { window } = new JSDOM('<div id="root"></div>', { url });
  for (const key of ['window', 'document', 'HTMLElement', 'Node', 'Element', 'localStorage']) {
    globalThis[key] = window[key];
  }
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  return window;
}

test('host switches and creates workspaces, including when the plugin reports a different default', async () => {
  const window = setup('http://127.0.0.1:30002/');
  const { createRoot } = require('react-dom/client');
  const { WebUIInstanceView, WebUIIframe } = bundle(`
    export { WebUIInstanceView } from './src/features/webui/react/WebUIInstanceView';
    export { WebUIIframe } from './src/features/webui/renderer/adapters/webuiIframe/WebUIIframe';
  `);
  const workspaces = [{ workspace_id: 'empty', name: 'Empty' }, { workspace_id: 'sales', name: 'Sales' }];
  globalThis.fetch = async (url, init) => {
    assert.equal(url, 'http://127.0.0.1:30003/api/dataagent/workspaces');
    if (init.method === 'POST') {
      const { name } = JSON.parse(init.body);
      const workspace = { workspace_id: 'new-id', name };
      workspaces.push(workspace);
      return Response.json({ workspace }, { status: 201 });
    }
    return Response.json({ workspaces });
  };
  const root = createRoot(document.querySelector('#root'));
  const click = async (selector) => act(async () => document.querySelector(selector).click());
  function slot(slotId, instanceKey, component, props) {
    const target = { source: 'service', packageId: 'dataswarm.iframe.pages', sessionId: '', slotId, instanceKey };
    const tree = { component, key: '0', props, children: [], events: {} };
    const instance = { target, frame: { target, tree, revision: 1 }, connected: true, localFrameId: 1 };
    const runtime = {
      subscribeInstance: () => () => {}, getInstanceVersion: () => 1, getInstance: () => instance,
      getCatalog: () => ({ getSlot: () => ({}) }), reportDisplayed() {}, bindNode: () => null,
    };
    const registry = { get: (name) => name === 'Iframe' ? WebUIIframe : () => null };
    return createElement(WebUIInstanceView, { runtime, registry, instanceKey });
  }
  const footer = slot('application.sidebar.footer', 'ds.iframe.footer', 'Box', {});
  const page = slot('application.menu.main', 'ds.page.data-source', 'Iframe', {
    title: 'Data Source', src: 'http://127.0.0.1:30003/embed?page=data-source&workspace_id=empty&embed=1',
  });
  const url = () => new URL(document.querySelector('iframe').src);
  await act(async () => root.render(createElement(React.Fragment, {}, footer, page)));
  assert.equal(document.querySelector('iframe'), null);
  const trigger = '[data-testid="workspace-switcher-trigger"]';
  await click(trigger);
  await click('[role="menuitemradio"]');
  assert.equal(url().searchParams.get('workspace_id'), 'empty');
  await click(trigger);
  await act(async () => document.querySelectorAll('[role="menuitemradio"]')[1].click());
  assert.equal(url().searchParams.get('workspace_id'), 'sales');
  await click(trigger);
  await click('[data-testid="workspace-switcher-create"]');
  const input = document.querySelector('[role="dialog"] input');
  await act(async () => {
    Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value').set.call(input, 'Finance');
    input.dispatchEvent(new window.Event('input', { bubbles: true }));
  });
  await click('.workspace-dialog__submit');
  assert.equal(workspaces.at(-1).name, 'Finance');
  assert.equal(localStorage.getItem('dw.workspace'), 'new-id');
  assert.equal(url().searchParams.get('workspace_id'), 'new-id');
  assert.equal(url().searchParams.get('page'), 'data-source');
  assert.equal(url().searchParams.get('embed'), '1');
  await act(async () => root.render(null));
  await act(async () => root.render(createElement(React.Fragment, {}, footer, page)));
  assert.equal(url().searchParams.get('workspace_id'), 'new-id');
  await act(async () => root.unmount());
  window.close();
});

test('first data request uses URL workspace and actual knowledge service origin', async () => {
  const window = setup('https://engine.example:31003/embed?page=data-source&workspace_id=sales&embed=1');
  localStorage.setItem('dw.workspace', 'empty');
  const { store, api } = bundle(`
    export { useDatasourceWorkspaceStore as store } from './src/stores/datasourceWorkspaceStore';
    export { dataSourceApi as api } from './src/features/datasource/api/dataSourceApi';
  `, new URL('../../../dataswarm/frontend/', import.meta.url));
  let requested;
  globalThis.fetch = async (url) => {
    requested = url;
    return Response.json({ ok: true, datasources: [] });
  };
  await api.list(store.getState().currentWorkspaceId);
  assert.equal(requested, 'https://engine.example:31003/api/dataagent/datasource/list?workspace_id=sales');
  window.close();
});
