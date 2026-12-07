import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import { setImmediate } from 'node:timers/promises';
import { test } from 'node:test';
import { runInNewContext } from 'node:vm';

const background = await readFile(new URL('../extension/background.js', import.meta.url), 'utf8');
const popup = await readFile(new URL('../extension/popup.js', import.meta.url), 'utf8');

function event() {
  return { addListener(listener) { this.emit = listener; } };
}

test('worker reuses JSON heartbeats, reconnects with backoff, and keeps old replies on their socket', async (t) => {
  t.mock.timers.enable({ apis: ['setInterval', 'setTimeout'] });
  const sockets = [];
  class MockSocket {
    static CONNECTING = 0;
    static OPEN = 1;
    static CLOSING = 2;
    static CLOSED = 3;
    readyState = MockSocket.CONNECTING;
    sent = [];

    constructor() { sockets.push(this); }
    send(text) { this.sent.push(JSON.parse(text)); }
    close() { this.readyState = MockSocket.CLOSING; }
    open() {
      this.readyState = MockSocket.OPEN;
      this.onopen();
    }
    finishClose() {
      this.readyState = MockSocket.CLOSED;
      this.onclose();
    }
    receive(msg) { return this.onmessage({ data: JSON.stringify(msg) }); }
  }
  const tab = { id: 7, title: 'Mock', url: 'https://gemini.google.com/app/bound' };
  let query = async () => [tab];
  const chrome = {
    alarms: { create() {}, onAlarm: event() },
    runtime: { onStartup: event(), onInstalled: event(), onMessage: event() },
    storage: {
      local: {
        get: async (defaults) => ({ ...defaults, pinnedTabId: tab.id, pinnedTabUrl: tab.url }),
        set: async () => {},
      },
    },
    tabs: { query: () => query() },
  };
  runInNewContext(background, { chrome, WebSocket: MockSocket, setTimeout, clearTimeout, setInterval, clearInterval });
  const popupState = () => new Promise((resolve) => chrome.runtime.onMessage.emit({ type: 'POPUP_GET_STATE' }, null, resolve));
  const first = sockets[0];
  assert.equal((await popupState()).connectionState, 'connecting');
  first.open();
  assert.deepEqual(first.sent.map(({ type }) => type), ['hello', 'ping']);
  assert.equal((await popupState()).connectionState, 'connecting');
  await first.receive({ type: 'pong' });
  const connected = await popupState();
  assert.equal(connected.connectionState, 'connected');
  assert.equal(connected.tabs[0].pinned, true);
  t.mock.timers.tick(20_000);
  assert.equal(first.sent.at(-1).type, 'ping');
  t.mock.timers.tick(20_000);
  assert.equal(first.sent.filter(({ type }) => type === 'ping').length, 3);

  const oldTabs = Promise.withResolvers();
  query = () => oldTabs.promise;
  const oldReply = first.receive({ id: 'old-request', action: 'list_tabs' });
  query = async () => [tab];
  t.mock.timers.tick(5_000);
  assert.equal(first.readyState, MockSocket.CLOSING);
  chrome.alarms.onAlarm.emit({ name: 'gemini-bridge-keepalive' });
  assert.equal(sockets.length, 1);
  assert.equal((await popupState()).connectionState, 'disconnected');
  first.finishClose();
  chrome.runtime.onStartup.emit();
  t.mock.timers.tick(1499);
  assert.equal(sockets.length, 1);
  t.mock.timers.tick(1);
  assert.equal(sockets.length, 2);
  sockets[1].finishClose();
  t.mock.timers.tick(2249);
  assert.equal(sockets.length, 2);
  t.mock.timers.tick(1);
  const replacement = sockets[2];
  replacement.open();
  await replacement.receive({ type: 'pong' });
  assert.equal((await popupState()).connectionState, 'connected');
  oldTabs.resolve([tab]);
  await oldReply;
  assert.deepEqual(replacement.sent.map(({ type }) => type), ['hello', 'ping']);
  assert.equal(first.sent.filter(({ type }) => type === 'ping').length, 3);
});

test('popup polls immediately and each second, ignores stale results, and stops on close', async (t) => {
  t.mock.timers.enable({ apis: ['setInterval'] });
  const pending = [];
  const elements = new Map();
  const window = {
    addEventListener(type, listener) {
      assert.equal(type, 'pagehide');
      this.close = listener;
    },
  };
  function element() {
    return {
      classList: { toggle(name, enabled) { this[name] = enabled; } },
      addEventListener() {},
      appendChild() {},
      replaceChildren() {},
    };
  }
  const document = {
    getElementById(id) {
      if (!elements.has(id)) elements.set(id, element());
      return elements.get(id);
    },
    createElement: element,
  };
  const chrome = {
    runtime: {
      sendMessage({ type }) {
        assert.equal(type, 'POPUP_GET_STATE');
        const request = Promise.withResolvers();
        pending.push(request);
        return request.promise;
      },
    },
  };
  runInNewContext(popup, { chrome, document, window, setInterval, clearInterval });
  const label = elements.get('statusLabel');
  const dot = elements.get('statusDot');
  assert.equal(pending.length, 1);
  assert.equal(label.textContent, 'Connecting');
  pending[0].resolve({ connectionState: 'connecting' });
  await setImmediate();

  t.mock.timers.tick(1_000);
  t.mock.timers.tick(1_000);
  pending[2].resolve({ connectionState: 'connected' });
  await setImmediate();
  assert.equal(label.textContent, 'Bridge Connected');
  assert.equal(dot.classList.ok, true);
  pending[1].resolve({ connectionState: 'disconnected' });
  await setImmediate();
  assert.equal(label.textContent, 'Bridge Connected');

  t.mock.timers.tick(1_000);
  pending[3].reject(new Error('worker unavailable'));
  await setImmediate();
  assert.equal(label.textContent, 'Disconnected');
  assert.equal(dot.classList.ok, false);
  t.mock.timers.tick(1_000);
  window.close();
  pending[4].resolve({ connectionState: 'connected' });
  await setImmediate();
  t.mock.timers.tick(2_000);
  assert.equal(pending.length, 5);
  assert.equal(label.textContent, 'Disconnected');
});
