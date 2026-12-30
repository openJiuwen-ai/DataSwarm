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

function bundle(source, root = host, webRequest) {
  const { outputFiles } = buildSync({
    stdin: { contents: source, resolveDir: fileURLToPath(root), loader: 'tsx' },
    bundle: true, platform: 'node', format: 'cjs', write: false,
    jsx: 'automatic',
    external: ['react', 'react-dom', 'react-dom/*', 'react/*', '*.svg?react', ...(webRequest ? ['../../services/webClient'] : [])],
    supported: webRequest ? { 'dynamic-import': false } : {},
    loader: { '.css': 'empty', '.svg': 'empty' }, define: { 'import.meta.env': '{}' },
  });
  const module = { exports: {} };
  const load = (id) => id === '../../services/webClient' ? { webRequest }
    : id.endsWith('.svg?react') ? () => null : require(id);
  new Function('require', 'module', 'exports', outputFiles[0].text)(load, module, module.exports);
  return module.exports;
}

function setup(url) {
  const { window } = new JSDOM('<div id="root"></div>', { url });
  for (const key of ['window', 'document', 'HTMLElement', 'SVGElement', 'ShadowRoot', 'Node', 'Element', 'localStorage', 'getComputedStyle', 'MutationObserver']) {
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

async function footer({ remembered }) {
  const window = setup('http://127.0.0.1:30002/');
  window.matchMedia = () => ({ matches: false, addListener() {}, removeListener() {} });
  globalThis.ResizeObserver = class { observe() {} unobserve() {} disconnect() {} };
  if (remembered) localStorage.setItem('dw.workspace', remembered);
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

test('data source buttons use the owning frame and keep the path on cancel', async (t) => {
  const parent = setup('http://127.0.0.1:30002/');
  const { createRoot } = require('react-dom/client');
  const requests = [];
  const results = ['D:/data/book.xlsx', null, 'D:/data', 'D:/data/table.csv'];
  const { DataswarmIframePage, WebUIIframe } = bundle(`
    export { DataswarmIframePage } from './src/features/webui/react/DataswarmIframePage';
    export { WebUIIframe } from './src/features/webui/renderer/adapters/webuiIframe/WebUIIframe';
  `, host, async (method, params) => {
    requests.push({ method, params });
    const path = results.shift();
    return { path, cancelled: !path };
  });
  const root = createRoot(document.querySelector('#root'));
  const src = 'http://127.0.0.1:30003/embed?page=data-source&embed=1';
  await act(async () => root.render(createElement(DataswarmIframePage, {
    tree: {
      key: '0', component: 'Iframe',
      props: { src: { zh: src, en: src }, title: { zh: '数据接入', en: 'Data Source' } },
      children: [], events: {},
    },
    context: { packageId: 'dataswarm.iframe.pages', connected: true },
    registry: { get: () => WebUIIframe }, renderGeneration: 1,
  })));
  const frame = document.querySelector('iframe');
  const child = frame.contentWindow;
  assert.equal(new URL(frame.src).searchParams.get('picker_origin'), parent.location.origin);
  child.document.write('<body></body>');
  const childRoot = createRoot(child.document.body.appendChild(child.document.createElement('div')));
  t.after(async () => {
    await act(async () => childRoot.unmount());
    globalThis.window = parent;
    await act(async () => root.unmount());
    parent.close();
  });
  globalThis.window = child;
  const { DirectoryPathInput } = bundle(`
    export { DirectoryPathInput } from './src/features/datasource/components/DirectoryPathInput';
  `, new URL('../../../dataswarm/frontend/', import.meta.url));
  const changes = [];
  function Field() {
    const [value, setValue] = React.useState('D:/old.xlsx');
    return createElement(DirectoryPathInput, {
      id: 'path', sourceType: 'excel', value, onChange: (path) => { changes.push(path); setValue(path); },
    });
  }
  parent.postMessage = (data, target, ports) => {
    assert.equal(target, parent.location.origin);
    const send = (source, origin, message = data) => parent.dispatchEvent(
      new parent.MessageEvent('message', { source, origin, data: message, ports }),
    );
    const invalid = { ...data, initialPath: 'D:/rejected' };
    send(parent, child.location.origin, invalid);
    send(child, 'https://other.example', invalid);
    send(child, child.location.origin, { ...invalid, kind: 'other' });
    send(child, child.location.origin);
  };
  await act(async () => childRoot.render(createElement(Field)));
  async function click(index, error) {
    const button = child.document.querySelectorAll('button')[index];
    await act(async () => button.click());
    const deadline = Date.now() + 2000;
    while (button.disabled && Date.now() < deadline) {
      await act(async () => { await new Promise((resolve) => setTimeout(resolve, 5)); });
    }
    assert.equal(button.disabled, false);
    assert.equal(child.document.querySelector('[role="alert"]')?.textContent, error);
  }
  await click(0);
  assert.equal(child.document.querySelector('input').value, 'D:/data/book.xlsx');
  assert.equal(requests[0].method, 'path.select_file');
  assert.deepEqual(requests[0].params.extensions, ['.xlsx', '.xlsm', '.xls']);
  assert.equal(requests[0].params.initial_path, 'D:/old.xlsx');
  await click(0);
  assert.equal(child.document.querySelector('input').value, 'D:/data/book.xlsx');
  await click(1);
  assert.equal(requests.length, 3);
  assert.equal(requests[2].method, 'path.select_directory');
  assert.equal(requests[2].params.initial_dir, 'D:/data/book.xlsx');
  await click(0, 'dataSource.form.unsupportedFileFormat');
  assert.deepEqual(changes, ['D:/data/book.xlsx', 'D:/data']);
});

test('standalone path picker keeps manual fallback and desktop file filters', async () => {
  const window = setup('http://127.0.0.1:30003/data-source');
  const picker = bundle(`export * from './src/features/workspace/projectDirectoryPicker';`,
    new URL('../../../dataswarm/frontend/', import.meta.url));
  assert.equal((await picker.selectProjectFile()).reason, 'unsupported');
  assert.equal((await picker.selectProjectDirectory()).reason, 'unsupported');
  window.pywebview = { api: {
    select_local_file_path: (initial, title, extensions) => {
      assert.deepEqual(extensions, ['.csv']);
      return 'D:/data/table.csv';
    },
    select_project_directory: () => null,
  } };
  assert.equal((await picker.selectProjectFile({ extensions: ['.csv'] })).path, 'D:/data/table.csv');
  assert.equal((await picker.selectProjectDirectory()).reason, 'cancelled');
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

for (const preserveOrigin of [false, true]) {
  test(`workbench and release links select the owning menu page (preserveOrigin=${preserveOrigin})`, async (t) => {
    const parent = setup('http://127.0.0.1:16173/');
    if (preserveOrigin) {
      document.head.innerHTML = '<meta name="workswarm-iframe-host-isolation" content="true">';
    }
    const { WebUIProvider, WebUIPageHost, WebUISlotProvider, useApplicationMenu,
      registry, catalog, createMockTransport, createWebUIRuntime } = bundle(`
      export { WebUIProvider } from './src/features/webui/react/WebUIProvider';
      export { WebUIPageHost } from './src/features/webui/react/WebUINavigation';
      export { useApplicationMenu } from './src/features/webui/react/useApplicationMenu';
      export { WebUISlotProvider } from './src/features/webui/react/WebUISlotProvider';
      export { componentRendererRegistry as registry } from './src/features/webui/renderer/adapters/componentRegistry';
      export { componentCatalog as catalog } from './src/features/webui/catalog/componentCatalog';
      export { createWebUIRuntime } from './src/features/webui/runtime';
      export { createMockTransport } from './src/features/webui/transport';
    `);
    const transport = createMockTransport();
    const runtime = createWebUIRuntime({ transport, catalog });
    runtime.start();
    const root = require('react-dom/client').createRoot(document.querySelector('#root'));
    t.after(async () => {
      globalThis.window = parent;
      await act(async () => root.unmount());
      runtime.dispose();
      parent.close();
    });
    const packageId = 'dataswarm.iframe.pages';
    const opened = [];
    function MenuSelection() {
      const { visibleItems } = useApplicationMenu({ builtinItems: [] });
      return createElement('output', null, visibleItems.filter((item) => item.active).map((item) => item.label));
    }
    function Shell() {
      const [activePage, setPage] = React.useState({ packageId, slotId: 'application.menu.main',
        instanceKey: 'ds.page.semantic-browser', scope: 'application', sessionId: '' });
      return createElement(WebUISlotProvider, {
        activePage, sessionId: null, onOpenPage: (target) => { opened.push(target.instanceKey); setPage(target); },
      }, createElement(MenuSelection), createElement(WebUIPageHost, { target: activePage }));
    }
    await act(async () => root.render(createElement(WebUIProvider, { runtime, registry }, createElement(Shell))));
    let revision = 0;
    async function renderFrame(slot, page, component, props) {
      await act(async () => transport.injectRenderFrame({
        target: { scope: 'application', slot_id: slot, package_id: packageId, instance_key: `ds.page.${page}` },
        revision: ++revision, mode: 'replace', schema_version: 1, root: { component, props },
      }));
    }
    await renderFrame('application.menu', 'semantic-browser', 'MenuItem', { title: 'semantic-browser', icon: 'share-2' });
    await renderFrame('application.menu', 'releases', 'MenuItem', { title: 'releases', icon: 'git-branch' });
    async function show(page, workspace = 'demo') {
      assert.equal(document.querySelector('output').textContent, page);
      const src = `http://127.0.0.1:30003/embed?page=${page}&embed=1&workspace_id=${workspace}`;
      await renderFrame('application.menu.main', page, 'Iframe', {
        src: { zh: `${src}&lang=zh`, en: `${src}&lang=en` }, title: page,
      });
      const frame = document.querySelector('iframe');
      assert.ok(frame);
      assert.equal(frame.getAttribute('sandbox').includes('allow-same-origin'), preserveOrigin);
      return frame.contentWindow;
    }
    async function navigate(child, target, id) {
      parent.postMessage = (data, targetOrigin) => {
        assert.equal(targetOrigin, parent.location.origin);
        const send = (source, sender, message = data) => parent.dispatchEvent(
          new parent.MessageEvent('message', { source, origin: sender, data: message }),
        );
        // JSDOM does not apply sandbox origin isolation to synthetic MessageEvents.
        const origin = preserveOrigin ? child.location.origin : 'null';
        send(parent, origin);
        send(child, 'https://other.example');
        send(child, origin, { ...data, page: 'settings' });
        send(child, 'null', { ...data, navNonce: 'wrong' });
        send(child, 'null', { ...data, navNonce: undefined });
        if (preserveOrigin) send(child, 'null');
        send(child, origin);
      };
      globalThis.window = child;
      try {
        const { openSemanticPage } = bundle(`
          export { openSemanticPage } from './src/features/semanticBrowser/routes';
        `, new URL('../../../dataswarm/frontend/', import.meta.url));
        const workspace = new URL(child.location.href).searchParams.get('workspace_id');
        await act(async () => openSemanticPage(target, id, workspace));
      } finally {
        globalThis.window = parent;
      }
    }
    const first = await show('semantic-browser');
    assert.equal(new URL(first.location.href).searchParams.get('nav_origin'), parent.location.origin);
    await navigate(first, 'releases', 'rel_selected');
    assert.deepEqual(opened, ['ds.page.releases']);
    const second = await show('releases');
    assert.equal(new URL(second.location.href).searchParams.get('release'), 'rel_selected');
    await navigate(second, 'semantic-browser', 'term:order');
    assert.deepEqual(opened, ['ds.page.releases', 'ds.page.semantic-browser']);
    const third = await show('semantic-browser');
    assert.equal(new URL(third.location.href).searchParams.get('focus'), 'term:order');
    const changed = await show('semantic-browser', 'other');
    assert.equal(new URL(changed.location.href).searchParams.has('focus'), false);
    // Toolbar links do not carry a specific release or catalog record.
    await navigate(changed, 'releases', '');
    const list = await show('releases', 'other');
    assert.equal(new URL(list.location.href).searchParams.has('release'), false);
    await navigate(list, 'semantic-browser', '');
    const home = await show('semantic-browser', 'other');
    assert.equal(new URL(home.location.href).searchParams.has('focus'), false);
  });
}
