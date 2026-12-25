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
  for (const key of ['window', 'document', 'HTMLElement', 'SVGElement', 'ShadowRoot', 'Node', 'Element', 'localStorage', 'getComputedStyle']) {
    globalThis[key] = window[key];
  }
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  return window;
}

function footerFrame(revision, selected, chosen, ids) {
  const event = (id, args) => ({ id, args });
  return {
    target: {
      scope: 'application', slot_id: 'application.sidebar.footer', package_id: 'dataswarm.iframe.pages',
      instance_key: 'ds.iframe.footer',
    },
    revision, mode: 'replace', schema_version: 1,
    root: {
      component: 'Popover',
      props: {
        open: false,
        content: ids.map((id) => ({
          component: 'Button', props: { value: id },
          events: { 'ui.click': event('ds.workspace.select', { workspace_id: id }) },
        })),
      },
      events: { 'ui.change': event('ds.workspace.menu', { workspace_id: selected, chosen }) },
      children: [{ component: 'Text', props: { value: '切换空间' } }],
    },
  };
}

async function footer({ remembered, loaded = ['default-ws', 'sales', 'finance'] }) {
  const window = setup('http://127.0.0.1:30002/');
  window.matchMedia = () => ({ matches: false, addListener() {}, removeListener() {} });
  globalThis.ResizeObserver = class { observe() {} unobserve() {} disconnect() {} };
  if (remembered) localStorage.setItem('dw.workspace', remembered);
  let lists = 0;
  globalThis.fetch = async (url) => {
    assert.equal(url, 'http://127.0.0.1:30003/v1/workspaces?page_size=500');
    lists += 1;
    return Response.json({ request_id: 'r', trace_id: 't', data: {
      items: loaded.map((id) => ({ workspace_id: id, name: id })), next_page_token: '',
    } });
  };
  const { WebUIInstanceView, componentCatalog, componentRendererRegistry, createMockTransport, createWebUIRuntime, store } = bundle(`
    export { WebUIInstanceView } from './src/features/webui/react/WebUIInstanceView';
    export { componentRendererRegistry } from './src/features/webui/renderer/adapters/componentRegistry';
    export { componentCatalog } from './src/features/webui/catalog/componentCatalog';
    export { createWebUIRuntime } from './src/features/webui/runtime';
    export { createMockTransport } from './src/features/webui/transport';
    export { useDatasourceWorkspaceStore as store } from './src/stores/datasourceWorkspaceStore';
  `);
  const transport = createMockTransport();
  const runtime = createWebUIRuntime({ transport, catalog: componentCatalog });
  runtime.start();
  runtime.mountSlot('', 'application.sidebar.footer');
  const root = require('react-dom/client').createRoot(document.querySelector('#root'));
  await act(async () => root.render(createElement(WebUIInstanceView, {
    runtime, registry: componentRendererRegistry,
    instanceKey: '|application.sidebar.footer|dataswarm.iframe.pages|ds.iframe.footer',
  })));
  return {
    show: (...frame) => act(async () => transport.injectRenderFrame(footerFrame(...frame))),
    dispatches: transport.dispatches,
    current: () => store.getState().currentWorkspaceId,
    names: () => store.getState().workspaces.map(({ name }) => name),
    lists: () => lists,
    async close() {
      await act(async () => root.unmount());
      runtime.dispose();
      window.close();
    },
  };
}

test('a new connection is told the remembered workspace, then conversations follow the plugin', async () => {
  const view = await footer({ remembered: 'sales' });
  await view.show(1, 'default-ws', false, ['default-ws', 'sales', 'finance']);
  assert.equal(view.dispatches.length, 1);
  assert.match(JSON.stringify(view.dispatches[0]), /ds\.workspace\.select.*"workspace_id":"sales"/);
  assert.equal(view.current(), 'sales');

  await view.show(2, 'sales', true, ['default-ws', 'sales', 'finance']);
  await view.show(3, 'finance', true, ['default-ws', 'sales', 'finance']);
  assert.equal(view.dispatches.length, 1);
  assert.equal(view.current(), 'finance');
  assert.equal(localStorage.getItem('dw.workspace'), 'finance');
  assert.deepEqual(view.names(), ['default-ws', 'sales', 'finance']);
  await view.close();
});

test('a browser without a usable memory adopts the workspace of the plugin', async () => {
  for (const remembered of [undefined, 'deleted']) {
    const view = await footer({ remembered });
    await view.show(1, 'default-ws', false, ['default-ws', 'sales']);
    assert.equal(view.dispatches.length, 0);
    assert.equal(view.current(), 'default-ws');
    await view.close();
  }
});

test('an unavailable workspace list leaves the remembered workspace alone', async () => {
  const view = await footer({ remembered: 'sales' });
  await view.show(1, 'default-ws', false, []);
  assert.equal(view.dispatches.length, 0);
  assert.equal(view.lists(), 0);
  assert.equal(view.current(), 'sales');
  await view.close();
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
    return Response.json({ request_id: 'r', trace_id: 't', data: { items: [], next_page_token: '' } });
  };
  const result = await api.list(store.getState().currentWorkspaceId);
  assert.equal(requested, 'https://engine.example:31003/v1/workspaces/sales/data-sources?page_size=1000');
  assert.deepEqual(result, { ok: true, datasources: [], yaml_workspace: false });
  window.close();
});

test('a data page uses the language of its URL', () => {
  for (const lang of ['en', 'zh']) {
    const window = setup(`https://engine.example:31003/embed?page=glossary&workspace_id=sales&embed=1&lang=${lang}`);
    localStorage.setItem('i18nextLng', lang === 'en' ? 'zh' : 'en');
    const { i18n } = bundle("export { default as i18n } from './src/i18n';",
      new URL('../../../dataswarm/frontend/', import.meta.url));
    assert.equal(i18n.resolvedLanguage, lang);
    window.close();
  }
});
