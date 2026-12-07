import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { once } from 'node:events';
import { setTimeout as delay } from 'node:timers/promises';
import { test } from 'node:test';
import { fileURLToPath } from 'node:url';

async function startBridge(t) {
  const child = spawn(process.execPath, [fileURLToPath(new URL('../bridge-server.mjs', import.meta.url))], {
    env: { ...process.env, GEMINI_BRIDGE_PORT: '0' },
    stdio: ['ignore', 'ignore', 'pipe'],
  });
  const childClosed = once(child, 'close');
  t.after(async () => {
    child.kill();
    await childClosed;
  });

  const port = await new Promise((resolve, reject) => {
    let output = '';
    const timer = setTimeout(() => reject(new Error(`Bridge did not start: ${output}`)), 5_000);
    childClosed.then(() => {
      clearTimeout(timer);
      reject(new Error(`Bridge exited: ${output}`));
    });
    child.stderr.on('data', (chunk) => {
      output = (output + chunk).slice(-4096);
      const match = output.match(/Listening on http:\/\/127\.0\.0\.1:(\d+)/);
      if (match) {
        clearTimeout(timer);
        resolve(match[1]);
      }
    });
  });

  const base = `http://127.0.0.1:${port}`;
  return {
    wsUrl: `ws://127.0.0.1:${port}/ws`,
    async request(path, body) {
      const res = await fetch(base + path, {
        method: body ? 'POST' : 'GET',
        headers: body ? { 'Content-Type': 'application/json' } : undefined,
        body: body && JSON.stringify(body),
        signal: AbortSignal.timeout(55_000),
      });
      return res.json();
    },
  };
}

async function browser(t, bridge, name) {
  const socket = new WebSocket(bridge.wsUrl);
  t.after(() => socket.close());
  await once(socket, 'open');
  const closed = once(socket, 'close');
  const send = (message) => socket.send(JSON.stringify(message));
  const seen = [];
  const tab = { url: `https://gemini.google.com/app/${name}` };
  socket.addEventListener('message', ({ data }) => {
    const request = JSON.parse(data);
    if (!request.action) return;
    seen.push(request);
    if (request.action === 'list_tabs') send({ id: request.id, ok: true, data: { tabs: [tab] } });
    if (request.action === 'get_latest_reply') send({ id: request.id, ok: true, data: { tabUrl: tab.url } });
  });
  async function ping() {
    const pong = once(socket, 'message');
    send({ type: 'ping', ts: Date.now() });
    assert.equal(JSON.parse((await pong)[0].data).type, 'pong');
  }
  return { socket, closed, send, seen, tab, ping };
}

async function waitForAction(client, action) {
  for (let i = 0; i < 100; i++) {
    const request = client.seen.find((item) => item.action === action);
    if (request) return request;
    await delay(10);
  }
  assert.fail(`Mock extension did not receive ${action}`);
}

test('application heartbeat expiry removes the old connection and releases its request', { timeout: 55_000 }, async (t) => {
  const bridge = await startBridge(t);
  const old = await browser(t, bridge, 'old-tab');
  assert.equal((await bridge.request('/health')).extensionConnected, false);
  assert.match((await bridge.request('/api/tabs')).error, /No browser extension connected/);
  await old.ping();
  assert.equal((await bridge.request('/health')).clients, 1);

  const latest = await browser(t, bridge, 'new-tab');
  await latest.ping();
  assert.equal((await bridge.request('/health')).clients, 2);
  assert.deepEqual((await bridge.request('/api/tabs')).tabs, [latest.tab]);
  assert.equal((await bridge.request('/api/latest', { tab_url: 'old-tab' })).tabUrl, old.tab.url);
  assert.match((await bridge.request('/api/latest', { tab_url: 'missing-tab' })).error, /matching/);
  assert.equal(latest.seen.filter(({ action }) => action === 'get_latest_reply').length, 0);

  const pending = bridge.request('/api/ask', { tab_url: 'old-tab', message: 'mock only', timeout_seconds: 90 });
  const ask = await waitForAction(old, 'ask_gemini');
  latest.send({ id: ask.id, ok: true, data: { reply: 'wrong connection' } });
  const keepalive = setInterval(() => latest.send({ type: 'ping' }), 20_000);
  t.after(() => clearInterval(keepalive));

  const [result] = await Promise.all([pending, old.closed]);
  assert.match(result.error, /disconnected.*delivery status is unknown/i);
  assert.equal((await bridge.request('/health')).clients, 1);
  assert.deepEqual((await bridge.request('/api/tabs')).tabs, [latest.tab]);
  assert.match((await bridge.request('/api/latest', { tab_url: 'old-tab' })).error, /matching/);
  assert.equal(latest.seen.filter(({ action }) => action === 'ask_gemini').length, 0);
});

test('a socket close fails its in-flight ask promptly without dispatching it again', { timeout: 5_000 }, async (t) => {
  const bridge = await startBridge(t);
  const first = await browser(t, bridge, 'first-tab');
  await first.ping();
  const pending = bridge.request('/api/ask', { message: 'mock only', timeout_seconds: 90 });
  await waitForAction(first, 'ask_gemini');
  const replacement = await browser(t, bridge, 'replacement-tab');
  await replacement.ping();
  first.socket.close();
  assert.match((await pending).error, /disconnected.*delivery status is unknown/i);
  assert.deepEqual((await bridge.request('/api/tabs')).tabs, [replacement.tab]);
  assert.equal(replacement.seen.filter(({ action }) => action === 'ask_gemini').length, 0);
});
