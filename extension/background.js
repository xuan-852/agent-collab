const WS_URL = 'ws://127.0.0.1:17890/ws';
const KEEPALIVE_ALARM = 'gemini-bridge-keepalive';
const HEARTBEAT_INTERVAL_MS = 20_000;
const HEARTBEAT_DEADLINE_MS = 45_000;

let ws = null;
let reconnectTimer = null;
let reconnectDelayMs = 1500;
let heartbeatConfirmed = false;

async function getSettings() {
  const data = await chrome.storage.local.get({
    pinnedTabId: null,
    pinnedTabUrl: '',
    autoSend: true,
    lastStatus: 'Idle',
  });
  return data;
}

async function setStatus(text) {
  await chrome.storage.local.set({ lastStatus: `${new Date().toLocaleTimeString()} - ${text}` });
}

function getConnectionState() {
  if (ws?.readyState === WebSocket.OPEN && heartbeatConfirmed) return 'connected';
  if (ws?.readyState === WebSocket.CONNECTING || ws?.readyState === WebSocket.OPEN) return 'connecting';
  return 'disconnected';
}

function connectWs() {
  if (ws || reconnectTimer !== null) return;
  let socket;
  try {
    socket = new WebSocket(WS_URL);
  } catch {
    scheduleReconnect();
    return;
  }

  ws = socket;
  let pingTimer = null;
  let deadlineTimer;

  function closeSocket() {
    if (ws !== socket || socket.readyState >= WebSocket.CLOSING) return;
    clearInterval(pingTimer);
    clearTimeout(deadlineTimer);
    socket.close();
  }

  function armDeadline() {
    clearTimeout(deadlineTimer);
    deadlineTimer = setTimeout(closeSocket, HEARTBEAT_DEADLINE_MS);
  }

  function send(msg) {
    if (ws !== socket || socket.readyState !== WebSocket.OPEN) return;
    try {
      socket.send(JSON.stringify(msg));
    } catch {
      closeSocket();
    }
  }

  function ping() {
    send({ type: 'ping', ts: Date.now() });
  }

  armDeadline();
  socket.onopen = () => {
    if (ws !== socket || socket.readyState !== WebSocket.OPEN) return;
    pingTimer = setInterval(ping, HEARTBEAT_INTERVAL_MS);
    send({ type: 'hello', browser: 'edge/chrome', version: '0.1.0' });
    ping();
  };

  socket.onmessage = async (event) => {
    if (ws !== socket || socket.readyState !== WebSocket.OPEN) return;
    let msg;
    try {
      msg = JSON.parse(event.data);
    } catch {
      return;
    }
    if (msg?.type === 'pong') {
      armDeadline();
      if (!heartbeatConfirmed) {
        heartbeatConfirmed = true;
        reconnectDelayMs = 1500;
        setStatus('Connected to local bridge');
      }
      return;
    }
    if (!msg?.id || !msg.action) return;

    try {
      const data = await handleBridgeAction(msg.action, msg.payload || {});
      send({ id: msg.id, ok: true, data });
    } catch (err) {
      send({ id: msg.id, ok: false, error: err?.message || String(err) });
    }
  };

  socket.onclose = () => {
    clearInterval(pingTimer);
    clearTimeout(deadlineTimer);
    if (ws !== socket) return;
    ws = null;
    heartbeatConfirmed = false;
    scheduleReconnect();
  };
}

function scheduleReconnect() {
  if (reconnectTimer !== null) return;
  reconnectTimer = setTimeout(() => {
    reconnectTimer = null;
    reconnectDelayMs = Math.min(reconnectDelayMs * 1.5, 15_000);
    connectWs();
  }, reconnectDelayMs);
}

chrome.alarms.create(KEEPALIVE_ALARM, { periodInMinutes: 0.5 });
chrome.alarms.onAlarm.addListener((alarm) => {
  if (alarm.name === KEEPALIVE_ALARM) {
    connectWs();
  }
});

chrome.runtime.onStartup.addListener(connectWs);
chrome.runtime.onInstalled.addListener(connectWs);
connectWs();

async function getGeminiTabs() {
  const tabs = await chrome.tabs.query({ url: ['https://gemini.google.com/*'] });
  const settings = await getSettings();
  return tabs.map((t) => ({
    tabId: t.id,
    title: t.title || 'Gemini',
    url: t.url || '',
    active: Boolean(t.active),
    pinned: t.id === settings.pinnedTabId || (settings.pinnedTabUrl && t.url === settings.pinnedTabUrl),
  }));
}

async function resolveTargetTab(tabUrlQuery = '') {
  const tabs = await chrome.tabs.query({ url: ['https://gemini.google.com/*'] });
  if (tabs.length === 0) {
    throw new Error('No open gemini.google.com tab found in browser. Please open Gemini Web first.');
  }

  if (tabUrlQuery) {
    const match = tabs.find((t) => (t.url || '').includes(tabUrlQuery));
    if (match) return match;
    throw new Error(`No open Gemini tab matching "${tabUrlQuery}"`);
  }

  const settings = await getSettings();
  if (settings.pinnedTabId) {
    const pinned = tabs.find((t) => t.id === settings.pinnedTabId);
    if (pinned) return pinned;
  }
  if (settings.pinnedTabUrl) {
    const pinnedByUrl = tabs.find((t) => t.url === settings.pinnedTabUrl);
    if (pinnedByUrl) return pinnedByUrl;
  }

  const activeTab = tabs.find((t) => t.active);
  return activeTab || tabs[0];
}

async function ensureContentScript(tabId) {
  try {
    const res = await chrome.tabs.sendMessage(tabId, { type: 'PING_GEMINI_BRIDGE' });
    if (res?.ok) return;
  } catch {
    // Inject content.js if tab was open before extension reload
  }
  await chrome.scripting.executeScript({
    target: { tabId },
    files: ['content.js'],
  });
}

async function waitForTabComplete(tabId, timeoutMs = 20_000) {
  const tab = await chrome.tabs.get(tabId);
  if (tab.status === 'complete') return;
  await new Promise((resolve, reject) => {
    const timer = setTimeout(() => {
      chrome.tabs.onUpdated.removeListener(onUpdated);
      reject(new Error('Timed out waiting for Gemini tab to load'));
    }, timeoutMs);
    function onUpdated(updatedId, info) {
      if (updatedId === tabId && info.status === 'complete') {
        clearTimeout(timer);
        chrome.tabs.onUpdated.removeListener(onUpdated);
        resolve();
      }
    }
    chrome.tabs.onUpdated.addListener(onUpdated);
  });
}

async function cdpClick(debuggee, x, y) {
  await chrome.debugger.sendCommand(debuggee, 'Input.dispatchMouseEvent', {
    type: 'mouseMoved',
    x,
    y,
  });
  await chrome.debugger.sendCommand(debuggee, 'Input.dispatchMouseEvent', {
    type: 'mousePressed',
    x,
    y,
    button: 'left',
    clickCount: 1,
  });
  await chrome.debugger.sendCommand(debuggee, 'Input.dispatchMouseEvent', {
    type: 'mouseReleased',
    x,
    y,
    button: 'left',
    clickCount: 1,
  });
}

async function attachFilesViaDebugger(tabId, filePaths) {
  const debuggee = { tabId };
  await chrome.debugger.attach(debuggee, '1.3');
  let interceptEnabled = false;
  let onEvent = null;
  let clickedPlusLabel = '';
  let clickedMenuLabel = '';

  try {
    await chrome.debugger.sendCommand(debuggee, 'DOM.enable');
    const { root } = await chrome.debugger.sendCommand(debuggee, 'DOM.getDocument', {
      depth: -1,
      pierce: true,
    });
    const { nodeIds } = await chrome.debugger.sendCommand(debuggee, 'DOM.querySelectorAll', {
      nodeId: root.nodeId,
      selector: 'input[type="file"]',
    });

    if (nodeIds && nodeIds.length > 0) {
      const targetNodeId = nodeIds[nodeIds.length - 1];
      await chrome.debugger.sendCommand(debuggee, 'DOM.setFileInputFiles', {
        nodeId: targetNodeId,
        files: filePaths,
      });
      return;
    }

    // Fallback: intercept native file chooser and use trusted CDP mouse clicks
    await chrome.debugger.sendCommand(debuggee, 'Page.enable');
    await chrome.debugger.sendCommand(debuggee, 'Page.setInterceptFileChooserDialog', { enabled: true });
    interceptEnabled = true;

    const interceptedPromise = new Promise((resolve, reject) => {
      const timer = setTimeout(() => {
        reject(
          new Error(
            `Timed out waiting for Page.fileChooserOpened (plusBtn="${clickedPlusLabel}", menuItem="${clickedMenuLabel}")`
          )
        );
      }, 10_000);

      onEvent = (source, method, params) => {
        if (source.tabId === tabId && method === 'Page.fileChooserOpened') {
          clearTimeout(timer);
          resolve(params);
        }
      };
      chrome.debugger.onEvent.addListener(onEvent);
    });

    const plusRes = await chrome.tabs.sendMessage(tabId, { type: 'GET_PLUS_BUTTON_RECT' });
    if (!plusRes?.ok || !plusRes.rect) {
      throw new Error(plusRes?.error || 'Could not locate Gemini "+" button.');
    }
    clickedPlusLabel = plusRes.rect.label || '';
    await cdpClick(debuggee, plusRes.rect.x, plusRes.rect.y);
    await new Promise((r) => setTimeout(r, 500));

    const menuRes = await chrome.tabs.sendMessage(tabId, { type: 'GET_UPLOAD_MENU_ITEM_RECT' });
    if (!menuRes?.ok || !menuRes.rect) {
      throw new Error(menuRes?.error || 'Could not locate Gemini upload menu item.');
    }
    clickedMenuLabel = menuRes.rect.label || '';
    await cdpClick(debuggee, menuRes.rect.x, menuRes.rect.y);

    const chooserParams = await interceptedPromise;
    if (chooserParams?.backendNodeId) {
      await chrome.debugger.sendCommand(debuggee, 'DOM.setFileInputFiles', {
        backendNodeId: chooserParams.backendNodeId,
        files: filePaths,
      });
    } else {
      throw new Error('Page.fileChooserOpened fired without backendNodeId.');
    }
  } finally {
    if (onEvent) {
      chrome.debugger.onEvent.removeListener(onEvent);
    }
    if (interceptEnabled) {
      try {
        await chrome.debugger.sendCommand(debuggee, 'Page.setInterceptFileChooserDialog', { enabled: false });
      } catch {
        // ignore
      }
    }
    try {
      await chrome.debugger.detach(debuggee);
    } catch {
      // ignore detach errors
    }
  }
}

async function handleBridgeAction(action, payload) {
  if (action === 'list_tabs') {
    const tabs = await getGeminiTabs();
    return { tabs, connected: getConnectionState() === 'connected' };
  }

  if (action === 'ask_gemini') {
    const tab = await resolveTargetTab(payload.tabUrl || '');
    if (payload.newChat) {
      await chrome.tabs.update(tab.id, { url: 'https://gemini.google.com/app' });
      await waitForTabComplete(tab.id);
      await new Promise((r) => setTimeout(r, 1500));
    }

    await ensureContentScript(tab.id);
    const settings = await getSettings();
    const attachments = Array.isArray(payload.attachments) ? payload.attachments : [];

    await setStatus(`Sending message to "${tab.title || 'Gemini'}"...`);

    const step1 = await chrome.tabs.sendMessage(tab.id, {
      type: 'PREPARE_AND_SEND_GEMINI',
      message: payload.message || '',
      attachments,
      autoSend: settings.autoSend,
      timeoutMs: payload.timeoutMs || 300_000,
    });

    if (step1?.needsDebuggerUpload && attachments.length > 0) {
      const paths = attachments.map((a) => a.path).filter(Boolean);
      if (paths.length > 0) {
        await attachFilesViaDebugger(
          tab.id,
          paths
        );
        const step2 = await chrome.tabs.sendMessage(tab.id, {
          type: 'FINISH_SEND_AND_WAIT_GEMINI',
          autoSend: settings.autoSend,
          timeoutMs: payload.timeoutMs || 300_000,
        });
        await setStatus('Received Gemini reply');
        return {
          ...step2,
          tabId: tab.id,
          tabTitle: tab.title || 'Gemini',
          tabUrl: tab.url || '',
          attachmentsCount: attachments.length,
        };
      }
    }

    if (!step1?.ok) {
      throw new Error(step1?.error || 'Failed to interact with Gemini page');
    }

    await setStatus('Received Gemini reply');
    return {
      ...step1,
      tabId: tab.id,
      tabTitle: tab.title || 'Gemini',
      tabUrl: tab.url || '',
      attachmentsCount: attachments.length,
    };
  }

  if (action === 'get_latest_reply') {
    const tab = await resolveTargetTab(payload.tabUrl || '');
    await ensureContentScript(tab.id);
    const res = await chrome.tabs.sendMessage(tab.id, { type: 'GET_LATEST_GEMINI_REPLY' });
    if (!res?.ok) {
      throw new Error(res?.error || 'Failed to read latest Gemini reply');
    }
    return {
      reply: res.reply,
      tabId: tab.id,
      tabTitle: tab.title || 'Gemini',
      tabUrl: tab.url || '',
    };
  }

  throw new Error(`Unknown action: ${action}`);
}

chrome.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
  if (msg?.type === 'POPUP_GET_STATE') {
    (async () => {
      const settings = await getSettings();
      const tabs = await getGeminiTabs();
      const connectionState = getConnectionState();
      sendResponse({
        connectionState,
        wsConnected: connectionState === 'connected',
        settings,
        tabs,
      });
    })();
    return true;
  }

  if (msg?.type === 'POPUP_RECONNECT') {
    clearTimeout(reconnectTimer);
    reconnectTimer = null;
    connectWs();
    sendResponse({ ok: true });
    return false;
  }

  if (msg?.type === 'POPUP_SET_PIN') {
    chrome.storage.local
      .set({ pinnedTabId: msg.tabId ?? null, pinnedTabUrl: msg.tabUrl || '' })
      .then(() => sendResponse({ ok: true }));
    return true;
  }

  if (msg?.type === 'POPUP_SET_AUTOSEND') {
    chrome.storage.local.set({ autoSend: Boolean(msg.autoSend) }).then(() => sendResponse({ ok: true }));
    return true;
  }
});
