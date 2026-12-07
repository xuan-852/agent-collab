import { spawn } from 'node:child_process';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import readline from 'node:readline';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const BRIDGE_HOST = '127.0.0.1';
const BRIDGE_PORT = Number(process.env.GEMINI_BRIDGE_PORT || 17890);
const BRIDGE_URL = `http://${BRIDGE_HOST}:${BRIDGE_PORT}`;
const BRIDGE_SCRIPT = path.join(__dirname, 'bridge-server.mjs');

const TOOLS = [
  {
    name: 'list_gemini_tabs',
    description:
      'List all open Gemini Web (gemini.google.com) browser tabs, including their tabId, title, url, and whether one is pinned as the default target.',
    inputSchema: {
      type: 'object',
      properties: {},
    },
  },
  {
    name: 'ask_web_gemini',
    description:
      'Send a message (and optional local file attachments such as .md or .zip) to an open Gemini Web (gemini.google.com) conversation in the browser and wait for Gemini to finish replying. Returns the reply text.',
    inputSchema: {
      type: 'object',
      properties: {
        message: {
          type: 'string',
          description: 'The prompt or message text to send to Gemini Web.',
        },
        files: {
          type: 'array',
          items: { type: 'string' },
          description: 'Optional list of absolute local file paths to attach (e.g. .md, .zip, .png).',
        },
        tab_url: {
          type: 'string',
          description:
            'Optional Gemini conversation URL or ID substring (e.g. "9da396307eb3133f") to target a specific tab. Omit to use the pinned tab or active Gemini tab.',
        },
        new_chat: {
          type: 'boolean',
          description: 'If true, start a new Gemini chat before sending. Defaults to false.',
        },
        timeout_seconds: {
          type: 'number',
          description: 'Maximum seconds to wait for Gemini to finish generating its reply. Defaults to 300.',
        },
      },
      required: ['message'],
    },
  },
  {
    name: 'get_latest_gemini_reply',
    description:
      'Read the latest Gemini response from the pinned or specified Gemini Web tab without sending a new message.',
    inputSchema: {
      type: 'object',
      properties: {
        tab_url: {
          type: 'string',
          description: 'Optional Gemini conversation URL or ID substring to target a specific tab.',
        },
      },
    },
  },
];

async function checkBridgeHealth() {
  try {
    const res = await fetch(`${BRIDGE_URL}/health`, { signal: AbortSignal.timeout(1000) });
    if (!res.ok) return null;
    return await res.json();
  } catch {
    return null;
  }
}

async function ensureBridgeRunning() {
  const existing = await checkBridgeHealth();
  if (existing?.ok) return existing;

  const child = spawn(process.execPath, [BRIDGE_SCRIPT], {
    detached: true,
    stdio: 'ignore',
    windowsHide: true,
    env: { ...process.env, GEMINI_BRIDGE_PORT: String(BRIDGE_PORT) },
  });
  child.unref();

  for (let i = 0; i < 20; i++) {
    await new Promise((r) => setTimeout(r, 150));
    const health = await checkBridgeHealth();
    if (health?.ok) return health;
  }
  throw new Error(`Failed to start gemini-web-bridge on ${BRIDGE_URL}`);
}

async function callBridge(endpoint, method = 'GET', body = null, timeoutMs = 310_000) {
  await ensureBridgeRunning();
  const options = {
    method,
    headers: { 'Content-Type': 'application/json' },
    signal: AbortSignal.timeout(timeoutMs),
  };
  if (body !== null) {
    options.body = JSON.stringify(body);
  }
  const res = await fetch(`${BRIDGE_URL}${endpoint}`, options);
  const data = await res.json();
  if (!res.ok || !data.ok) {
    throw new Error(data.error || `Bridge HTTP ${res.status}`);
  }
  return data;
}

function writeMessage(msg) {
  process.stdout.write(`${JSON.stringify(msg)}\n`);
}

function sendResult(id, result) {
  writeMessage({ jsonrpc: '2.0', id, result });
}

function sendError(id, code, message) {
  writeMessage({ jsonrpc: '2.0', id, error: { code, message } });
}

async function handleToolCall(name, args = {}) {
  if (name === 'list_gemini_tabs') {
    const data = await callBridge('/api/tabs', 'GET', null, 15_000);
    return {
      content: [{ type: 'text', text: JSON.stringify(data, null, 2) }],
    };
  }

  if (name === 'ask_web_gemini') {
    const timeoutSec = Math.max(10, Number(args.timeout_seconds || 300));
    const data = await callBridge(
      '/api/ask',
      'POST',
      {
        message: args.message || '',
        files: Array.isArray(args.files) ? args.files : [],
        tab_url: args.tab_url || '',
        new_chat: Boolean(args.new_chat),
        timeout_seconds: timeoutSec,
      },
      (timeoutSec + 15) * 1000
    );

    const header = [
      `[Gemini Web Reply]`,
      `Tab: ${data.tabTitle || 'Gemini'} (${data.tabUrl || ''})`,
      data.attachmentsCount ? `Attachments sent: ${data.attachmentsCount}` : null,
      data.durationMs ? `Duration: ${(data.durationMs / 1000).toFixed(1)}s` : null,
      '---',
    ]
      .filter(Boolean)
      .join('\n');

    return {
      content: [{ type: 'text', text: `${header}\n${data.reply || '(empty reply)'}` }],
    };
  }

  if (name === 'get_latest_gemini_reply') {
    const data = await callBridge(
      '/api/latest',
      'POST',
      { tab_url: args.tab_url || '', timeout_seconds: 20 },
      25_000
    );
    return {
      content: [
        {
          type: 'text',
          text: `Tab: ${data.tabTitle || 'Gemini'} (${data.tabUrl || ''})\n---\n${data.reply || '(empty)'}`,
        },
      ],
    };
  }

  throw new Error(`Unknown tool: ${name}`);
}

const rl = readline.createInterface({ input: process.stdin, crlfDelay: Infinity });

rl.on('line', async (line) => {
  const trimmed = line.trim();
  if (!trimmed) return;

  let req;
  try {
    req = JSON.parse(trimmed);
  } catch {
    return;
  }

  const { id, method, params } = req;
  if (id === undefined || id === null) {
    // Notification (e.g., notifications/initialized) - no response required
    return;
  }

  try {
    if (method === 'initialize') {
      return sendResult(id, {
        protocolVersion: params?.protocolVersion || '2024-11-05',
        capabilities: { tools: {} },
        serverInfo: { name: 'gemini-web-bridge', version: '0.1.0' },
      });
    }
    if (method === 'ping') {
      return sendResult(id, {});
    }
    if (method === 'tools/list') {
      return sendResult(id, { tools: TOOLS });
    }
    if (method === 'tools/call') {
      const result = await handleToolCall(params?.name, params?.arguments || {});
      return sendResult(id, result);
    }
    return sendError(id, -32601, `Method not found: ${method}`);
  } catch (err) {
    if (method === 'tools/call') {
      return sendResult(id, {
        isError: true,
        content: [{ type: 'text', text: `Error: ${err.message}` }],
      });
    }
    return sendError(id, -32603, err.message);
  }
});
