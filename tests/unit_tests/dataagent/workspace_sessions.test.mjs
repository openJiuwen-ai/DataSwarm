// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
import assert from 'node:assert/strict';
import { createRequire } from 'node:module';
import { fileURLToPath } from 'node:url';
import test, { after, beforeEach } from 'node:test';

const host = new URL('../../../jiuwenswarm/channels/web/frontend/', import.meta.url);
const require = createRequire(new URL('package.json', host));
const { JSDOM } = require('jsdom');
const { buildSync } = require('esbuild');
const React = require('react');
const { act, createElement } = React;

const { window } = new JSDOM('<div id="root"></div>', { url: 'http://127.0.0.1:30002/' });
for (const key of ['window', 'document', 'HTMLElement', 'Node', 'Element', 'localStorage', 'sessionStorage']) {
  globalThis[key] = window[key];
}
globalThis.IS_REACT_ACT_ENVIRONMENT = true;
const { createRoot } = require('react-dom/client');

const { outputFiles } = buildSync({
  stdin: {
    contents: `
      export { createConversationSession } from './src/multi-session/state/createWorkspaceSession';
      export { useWorkspaceSessions } from './src/multi-session/state/useWorkspaceSessions';
      export { registerCreatedConversation } from './src/multi-session/state/newConversationLifecycle';
      export { sessionInWorkspace, useDatasourceWorkspaceStore } from './src/stores/datasourceWorkspaceStore';
      export { useSessionStore } from './src/stores/sessionStore';
      export { useWorkspaceStore } from './src/stores/workspaceStore';
    `,
    resolveDir: fileURLToPath(host), loader: 'tsx',
  },
  bundle: true, platform: 'node', format: 'cjs', write: false, jsx: 'automatic', logLevel: 'error',
  external: ['react', 'react-dom', 'react-dom/*', 'react/*', '*.svg?react'],
  loader: { '.css': 'empty', '.svg': 'empty', '.png': 'empty', '.webp': 'empty' },
  define: { 'import.meta.env': '{}' },
});
const bundled = { exports: {} };
new Function('require', 'module', 'exports', outputFiles[0].text)(
  (id) => (id.endsWith('.svg?react') ? () => null : require(id)), bundled, bundled.exports,
);
const {
  createConversationSession, registerCreatedConversation, sessionInWorkspace, useDatasourceWorkspaceStore,
  useSessionStore, useWorkspaceSessions, useWorkspaceStore,
} = bundled.exports;

let refreshed = 0;
let left = 0;
let root;
const leaveSession = () => { left += 1; };
const select = (id) => act(async () => useDatasourceWorkspaceStore.setState({ currentWorkspaceId: id }));
const session = (id, extra = {}) => ({
  session_id: id, title: id, mode: 'agent', status: 'active', message_count: 1, created_at: '', updated_at: '', ...extra,
});

function Page(props) {
  useWorkspaceSessions({ active: true, ready: true, leaveSession, ...props });
  return null;
}
const show = (props) => act(async () => root.render(createElement(Page, props)));

beforeEach(async () => {
  if (root) await act(async () => root.unmount());
  root = createRoot(document.querySelector('#root'));
  refreshed = 0;
  left = 0;
  useDatasourceWorkspaceStore.setState({ currentWorkspaceId: 'default-ws' });
  useWorkspaceStore.setState({ refreshWorkspaceData: async () => { refreshed += 1; } });
  useSessionStore.setState({
    currentSession: null,
    sessions: [
      session('in-default', { workspace_id: 'default-ws' }),
      session('in-sales', { workspace_id: 'sales' }),
      session('unowned'),
      session('cron-run', { workspace_id: 'sales', cron_id: 'job' }),
    ],
  });
});

after(async () => {
  await act(async () => root.unmount());
  window.close();
});

test('a new session belongs to the selected workspace, on the server and in the local list', async () => {
  const calls = [];
  const request = async (method, params) => {
    calls.push([method, params]);
    return { session_id: 'web_1' };
  };
  await select('sales');
  const created = await createConversationSession(request, { create_token: 't', title: 'Q' });
  assert.deepEqual(calls, [['session.create', { create_token: 't', title: 'Q', workspace_id: 'sales' }]]);
  assert.equal(created.workspace_id, 'sales');
  registerCreatedConversation('web_1', { mode: 'agent', selectedModelName: null }, 1, 'Q', created);
  assert.equal(useSessionStore.getState().sessions[0].workspace_id, 'sales');
});

test('session creation leaves the workspace out until one is selected', async () => {
  let sent;
  await select('');
  await createConversationSession(async (_method, params) => {
    sent = params;
    return { session_id: 'web_2' };
  }, { create_token: 't' });
  assert.deepEqual(sent, { create_token: 't' });
});

test('switching the workspace reloads the lists and leaves its session once', async () => {
  await show({ sessionId: 'in-default' });
  assert.deepEqual([refreshed, left], [0, 0]);
  await select('sales');
  assert.deepEqual([refreshed, left], [1, 1]);
  await show({ sessionId: 'new' });
  await select('default-ws');
  assert.deepEqual([refreshed, left], [2, 1]);
});

test('a data page stays in front; its hidden session is left on return to the chat', async () => {
  await show({ sessionId: 'in-default', active: false });
  await select('sales');
  assert.deepEqual([refreshed, left], [1, 0]);
  await show({ sessionId: 'in-default', active: true });
  assert.equal(left, 1);
});

test('switching away and back keeps the session behind a data page', async () => {
  await show({ sessionId: 'in-default', active: false });
  await select('sales');
  await select('default-ws');
  await show({ sessionId: 'in-default', active: true });
  assert.deepEqual([refreshed, left], [2, 0]);
});

test('opening a session of another workspace leaves it', async () => {
  await show({ sessionId: 'in-sales' });
  assert.equal(left, 1);
});

test('unowned and scheduled sessions open in any workspace and are left when it changes', async () => {
  for (const sessionId of ['unowned', 'cron-run']) {
    left = 0;
    await select('default-ws');
    await show({ sessionId });
    assert.equal(left, 0, sessionId);
    await select('finance');
    assert.equal(left, 1, sessionId);
  }
});

test('the first resolved workspace keeps the restored session open', async () => {
  await select('');
  await show({ sessionId: 'unowned', ready: false });
  await select('default-ws');
  await show({ sessionId: 'unowned' });
  assert.deepEqual([refreshed, left], [0, 0]);
});

test('a session without a workspace is listed in the default one only', () => {
  for (const owner of [undefined, null, '']) {
    assert.equal(sessionInWorkspace(owner, 'default-ws'), true);
    assert.equal(sessionInWorkspace(owner, 'default'), true);
    assert.equal(sessionInWorkspace(owner, 'sales'), false);
  }
  assert.equal(sessionInWorkspace('sales', 'sales'), true);
  assert.equal(sessionInWorkspace('sales', 'default-ws'), false);
});
