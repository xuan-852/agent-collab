const statusDot = document.getElementById('statusDot');
const statusLabel = document.getElementById('statusLabel');
const autoSendToggle = document.getElementById('autoSendToggle');
const reconnectBtn = document.getElementById('reconnectBtn');
const tabsList = document.getElementById('tabsList');
const lastStatus = document.getElementById('lastStatus');

let requestedRefresh = 0;
let appliedRefresh = 0;
let renderedTabs = '';
let closed = false;

function renderConnection(state) {
  statusDot.classList.toggle('ok', state === 'connected');
  statusLabel.textContent = {
    connecting: 'Connecting',
    connected: 'Bridge Connected',
    disconnected: 'Disconnected',
  }[state];
}

async function refresh() {
  if (closed) return;
  const request = ++requestedRefresh;
  const state = await chrome.runtime.sendMessage({ type: 'POPUP_GET_STATE' }).catch(() => null);
  if (closed || request <= appliedRefresh) return;
  appliedRefresh = request;

  renderConnection(state?.connectionState || (state?.wsConnected ? 'connected' : 'disconnected'));
  if (!state) return;
  autoSendToggle.checked = state.settings?.autoSend !== false;
  lastStatus.textContent = state.settings?.lastStatus || 'Idle';

  const tabs = state.tabs || [];
  const tabSnapshot = JSON.stringify(tabs);
  if (tabSnapshot === renderedTabs) return;
  renderedTabs = tabSnapshot;
  tabsList.replaceChildren();
  if (tabs.length === 0) {
    const empty = document.createElement('div');
    empty.className = 'status-text';
    empty.textContent = '未检测到打开的 gemini.google.com 标签页';
    tabsList.appendChild(empty);
    return;
  }

  for (const tab of tabs) {
    const item = document.createElement('div');
    item.className = `tab-item${tab.pinned ? ' pinned' : ''}`;

    const meta = document.createElement('div');
    meta.className = 'tab-meta';

    const title = document.createElement('div');
    title.className = 'tab-title';
    title.textContent = tab.title || 'Gemini';

    const url = document.createElement('div');
    url.className = 'tab-url';
    url.textContent = tab.url;

    meta.appendChild(title);
    meta.appendChild(url);

    const btn = document.createElement('button');
    btn.className = tab.pinned ? 'btn' : 'btn secondary';
    btn.textContent = tab.pinned ? '已绑定' : '绑定';
    btn.addEventListener('click', async () => {
      await chrome.runtime.sendMessage({
        type: 'POPUP_SET_PIN',
        tabId: tab.pinned ? null : tab.tabId,
        tabUrl: tab.pinned ? '' : tab.url,
      });
      refresh();
    });

    item.appendChild(meta);
    item.appendChild(btn);
    tabsList.appendChild(item);
  }
}

autoSendToggle.addEventListener('change', async () => {
  await chrome.runtime.sendMessage({
    type: 'POPUP_SET_AUTOSEND',
    autoSend: autoSendToggle.checked,
  });
});

reconnectBtn.addEventListener('click', async () => {
  await chrome.runtime.sendMessage({ type: 'POPUP_RECONNECT' }).catch(() => null);
  refresh();
});

renderConnection('connecting');
refresh();
const refreshTimer = setInterval(refresh, 1_000);
window.addEventListener('pagehide', () => {
  closed = true;
  clearInterval(refreshTimer);
}, { once: true });
