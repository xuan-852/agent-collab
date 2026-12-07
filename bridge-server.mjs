import http from 'node:http';
import crypto from 'node:crypto';
import fs from 'node:fs/promises';
import path from 'node:path';

const HOST = '127.0.0.1';
const PORT = Number(process.env.GEMINI_BRIDGE_PORT || 17890);
const WS_GUID = '258EAFA5-E914-47DA-95CA-C5AB0DC85B11';
const HEARTBEAT_DEADLINE_MS = 45_000;
const TAB_LOOKUP_TIMEOUT_MS = 2_000;
const MAX_FILE_BYTES = 25 * 1024 * 1024; // 25 MB per attachment

const MIME_MAP = {
  '.md': 'text/markdown',
  '.txt': 'text/plain',
  '.json': 'application/json',
  '.csv': 'text/csv',
  '.log': 'text/plain',
  '.zip': 'application/zip',
  '.png': 'image/png',
  '.jpg': 'image/jpeg',
  '.jpeg': 'image/jpeg',
  '.webp': 'image/webp',
  '.pdf': 'application/pdf',
  '.py': 'text/x-python',
  '.js': 'text/javascript',
  '.ts': 'text/typescript',
  '.cs': 'text/plain',
  '.yaml': 'text/yaml',
  '.yml': 'text/yaml',
};

/** @type {Set<WsClient>} */
const wsClients = new Set();
/** @type {Map<string, { client: WsClient, action: string, resolve: Function, reject: Function, timer: NodeJS.Timeout }>} */
const pendingRequests = new Map();

const startedAt = Date.now();

function log(...args) {
  const ts = new Date().toISOString();
  console.error(`[bridge ${ts}]`, ...args);
}

class WsClient {
  constructor(socket) {
    this.socket = socket;
    this.buffer = Buffer.alloc(0);
    this.fragments = [];
    this.fragmentOpcode = 0;
    this.closed = false;
    this.connectedAt = performance.now();
    this.lastActivity = null;

    socket.on('data', (chunk) => this.onData(chunk));
    socket.on('close', () => this.cleanup());
    socket.on('end', () => this.disconnect());
    socket.on('error', () => this.disconnect());
  }

  disconnect() {
    this.cleanup();
    this.socket.destroy();
  }

  cleanup() {
    if (this.closed) return;
    this.closed = true;
    wsClients.delete(this);
    for (const [id, pending] of pendingRequests) {
      if (pending.client !== this) continue;
      pendingRequests.delete(id);
      clearTimeout(pending.timer);
      pending.reject(requestError(pending.action, 'Browser extension disconnected before replying'));
    }
    log(`Extension disconnected (remaining: ${wsClients.size})`);
  }

  sendFrame(opcode, payloadBuf) {
    if (this.closed || this.socket.destroyed || !this.socket.writable) {
      this.disconnect();
      return;
    }
    const len = payloadBuf.length;
    let header;
    if (len < 126) {
      header = Buffer.alloc(2);
      header[0] = 0x80 | opcode;
      header[1] = len;
    } else if (len < 65536) {
      header = Buffer.alloc(4);
      header[0] = 0x80 | opcode;
      header[1] = 126;
      header.writeUInt16BE(len, 2);
    } else {
      header = Buffer.alloc(10);
      header[0] = 0x80 | opcode;
      header[1] = 127;
      header.writeBigUInt64BE(BigInt(len), 2);
    }
    this.socket.write(Buffer.concat([header, payloadBuf]), (err) => {
      if (err) this.disconnect();
    });
  }

  sendJson(obj) {
    const data = Buffer.from(JSON.stringify(obj), 'utf8');
    this.sendFrame(0x1, data);
  }

  onData(chunk) {
    this.buffer = Buffer.concat([this.buffer, chunk]);
    while (!this.closed && this.buffer.length >= 2) {
      const b0 = this.buffer[0];
      const b1 = this.buffer[1];
      const fin = (b0 & 0x80) !== 0;
      const opcode = b0 & 0x0f;
      const masked = (b1 & 0x80) !== 0;
      let payloadLen = b1 & 0x7f;
      let offset = 2;

      if (payloadLen === 126) {
        if (this.buffer.length < 4) return;
        payloadLen = this.buffer.readUInt16BE(2);
        offset = 4;
      } else if (payloadLen === 127) {
        if (this.buffer.length < 10) return;
        const bigLen = this.buffer.readBigUInt64BE(2);
        if (bigLen > BigInt(100 * 1024 * 1024)) {
          this.disconnect();
          return;
        }
        payloadLen = Number(bigLen);
        offset = 10;
      }

      const maskLen = masked ? 4 : 0;
      if (this.buffer.length < offset + maskLen + payloadLen) return;

      let payload = this.buffer.subarray(offset + maskLen, offset + maskLen + payloadLen);
      if (masked) {
        const mask = this.buffer.subarray(offset, offset + 4);
        const unmasked = Buffer.allocUnsafe(payloadLen);
        for (let i = 0; i < payloadLen; i++) {
          unmasked[i] = payload[i] ^ mask[i & 3];
        }
        payload = unmasked;
      }

      this.buffer = this.buffer.subarray(offset + maskLen + payloadLen);
      this.handleFrame(fin, opcode, payload);
    }
  }

  handleFrame(fin, opcode, payload) {
    if (opcode === 0x8) {
      this.sendFrame(0x8, Buffer.alloc(0));
      this.socket.end();
      this.cleanup();
      return;
    }
    if (opcode === 0x9) {
      this.sendFrame(0xA, payload);
      return;
    }
    if (opcode === 0x1 || opcode === 0x2) {
      if (fin) {
        if (opcode === 0x1) this.onTextMessage(payload.toString('utf8'));
      } else {
        this.fragmentOpcode = opcode;
        this.fragments = [payload];
      }
      return;
    }

    if (opcode === 0x0) {
      this.fragments.push(payload);
      if (fin) {
        const full = Buffer.concat(this.fragments);
        const origOpcode = this.fragmentOpcode;
        this.fragments = [];
        this.fragmentOpcode = 0;
        if (origOpcode === 0x1) this.onTextMessage(full.toString('utf8'));
      }
    }
  }

  onTextMessage(text) {
    const now = performance.now();
    if (now - (this.lastActivity ?? this.connectedAt) >= HEARTBEAT_DEADLINE_MS) {
      this.disconnect();
      return;
    }
    let msg;
    try {
      msg = JSON.parse(text);
    } catch {
      return;
    }

    if (msg?.type === 'ping') {
      this.lastActivity = now;
      this.sendJson({ type: 'pong', ts: Date.now() });
      return;
    }

    if (msg?.type === 'hello') {
      this.lastActivity = now;
      log(`Extension hello: ${msg.browser || 'unknown'} v${msg.version || '?'}`);
      return;
    }

    const pending = pendingRequests.get(msg?.id);
    if (pending?.client === this && typeof msg.ok === 'boolean') {
      this.lastActivity = now;
      pendingRequests.delete(msg.id);
      clearTimeout(pending.timer);
      if (msg.ok) {
        pending.resolve(msg.data);
      } else {
        pending.reject(new Error(msg.error || 'Extension request failed'));
      }
    }
  }
}

function getHealthyWsClients() {
  const now = performance.now();
  const healthy = [];
  for (const client of wsClients) {
    if (client.closed || client.socket.destroyed || !client.socket.writable ||
        now - (client.lastActivity ?? client.connectedAt) >= HEARTBEAT_DEADLINE_MS) {
      client.disconnect();
    } else if (client.lastActivity !== null) {
      healthy.push(client);
    }
  }
  return healthy.sort((a, b) => b.lastActivity - a.lastActivity);
}

function requestError(action, reason) {
  if (action === 'ask_gemini') {
    return new Error(`${reason}. Gemini message delivery status is unknown. The bridge did not resend it.`);
  }
  return new Error(reason);
}

function sendOnClient(client, action, payload, timeoutMs) {
  const id = crypto.randomUUID();
  return new Promise((resolve, reject) => {
    const timer = setTimeout(() => {
      pendingRequests.delete(id);
      reject(requestError(action, `Timed out waiting for Gemini Web response after ${Math.round(timeoutMs / 1000)}s`));
    }, timeoutMs);

    pendingRequests.set(id, { client, action, resolve, reject, timer });
    try {
      client.sendJson({ id, action, payload });
    } catch {
      client.disconnect();
    }
  });
}

async function sendToExtension(action, payload, timeoutMs) {
  const clients = getHealthyWsClients();
  if (clients.length === 0) {
    throw new Error('No browser extension connected. Please open Edge/Chrome, ensure the Gemini Web Bridge extension is enabled, and reload it if needed.');
  }
  if (!payload.tabUrl) return sendOnClient(clients[0], action, payload, timeoutMs);

  // Use the existing read-only action so older extensions can also serve targeted requests.
  const results = await Promise.allSettled(
    clients.map((client) => sendOnClient(client, 'list_tabs', {}, TAB_LOOKUP_TIMEOUT_MS))
  );
  const healthy = getHealthyWsClients();
  const client = clients.find((candidate, index) => {
    const result = results[index];
    return healthy.includes(candidate) && result.status === 'fulfilled' &&
      result.value?.tabs?.some((tab) => (tab.url || '').includes(payload.tabUrl));
  });
  if (!client) throw new Error(`Could not confirm an open Gemini tab matching "${payload.tabUrl}" on a healthy connection`);
  return sendOnClient(client, action, payload, timeoutMs);
}

async function loadAttachments(filePaths = []) {
  const results = [];
  for (const rawPath of filePaths) {
    if (!rawPath || typeof rawPath !== 'string') continue;
    const resolved = path.resolve(rawPath);
    const stat = await fs.stat(resolved);
    if (!stat.isFile()) {
      throw new Error(`Attachment is not a file: ${resolved}`);
    }
    if (stat.size > MAX_FILE_BYTES) {
      throw new Error(`Attachment exceeds ${MAX_FILE_BYTES / (1024 * 1024)}MB limit: ${resolved}`);
    }
    const buf = await fs.readFile(resolved);
    const ext = path.extname(resolved).toLowerCase();
    results.push({
      path: resolved,
      name: path.basename(resolved),
      mimeType: MIME_MAP[ext] || 'application/octet-stream',
      size: stat.size,
      base64: buf.toString('base64'),
    });
  }
  return results;
}

function readJsonBody(req) {
  return new Promise((resolve, reject) => {
    const chunks = [];
    let total = 0;
    req.on('data', (chunk) => {
      total += chunk.length;
      if (total > 10 * 1024 * 1024) {
        reject(new Error('Request body too large'));
        req.destroy();
        return;
      }
      chunks.push(chunk);
    });
    req.on('end', () => {
      if (chunks.length === 0) return resolve({});
      try {
        resolve(JSON.parse(Buffer.concat(chunks).toString('utf8')));
      } catch (err) {
        reject(new Error(`Invalid JSON body: ${err.message}`));
      }
    });
    req.on('error', reject);
  });
}

function sendJsonResponse(res, statusCode, body) {
  const text = JSON.stringify(body);
  res.writeHead(statusCode, {
    'Content-Type': 'application/json; charset=utf-8',
    'Content-Length': Buffer.byteLength(text, 'utf8'),
  });
  res.end(text);
}

const MCP_TOOLS = [
  {
    name: 'list_gemini_tabs',
    description:
      'List all open Gemini Web (gemini.google.com) browser tabs, including their tabId, title, url, and whether one is pinned as the default target.',
    inputSchema: { type: 'object', properties: {} },
  },
  {
    name: 'ask_web_gemini',
    description:
      'Send a message (and optional local file attachments such as .md or .zip) to an open Gemini Web (gemini.google.com) conversation in the browser and wait for Gemini to finish replying.',
    inputSchema: {
      type: 'object',
      properties: {
        message: { type: 'string', description: 'The prompt or message text to send to Gemini Web.' },
        files: {
          type: 'array',
          items: { type: 'string' },
          description: 'Optional list of absolute local file paths to attach (e.g. .md, .zip, .png).',
        },
        tab_url: {
          type: 'string',
          description: 'Optional Gemini conversation URL or ID substring to target a specific tab.',
        },
        new_chat: { type: 'boolean', description: 'If true, start a new Gemini chat before sending.' },
        timeout_seconds: { type: 'number', description: 'Max seconds to wait for reply. Defaults to 300.' },
      },
      required: ['message'],
    },
  },
  {
    name: 'get_latest_gemini_reply',
    description: 'Read the latest Gemini response from the pinned or specified Gemini Web tab.',
    inputSchema: {
      type: 'object',
      properties: {
        tab_url: { type: 'string', description: 'Optional Gemini conversation URL or ID substring.' },
      },
    },
  },
];

async function handleMcpToolCall(name, args = {}) {
  if (name === 'list_gemini_tabs') {
    const data = await sendToExtension('list_tabs', {}, 15_000);
    return { content: [{ type: 'text', text: JSON.stringify(data, null, 2) }] };
  }
  if (name === 'ask_web_gemini') {
    const message = typeof args.message === 'string' ? args.message : '';
    const files = Array.isArray(args.files) ? args.files : [];
    const timeoutMs = Math.max(10, Number(args.timeout_seconds || 300)) * 1000;
    const attachments = await loadAttachments(files);
    const data = await sendToExtension(
      'ask_gemini',
      {
        message,
        attachments,
        tabUrl: args.tab_url || '',
        newChat: Boolean(args.new_chat),
        timeoutMs,
      },
      timeoutMs + 10_000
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
    return { content: [{ type: 'text', text: `${header}\n${data.reply || '(empty reply)'}` }] };
  }
  if (name === 'get_latest_gemini_reply') {
    const data = await sendToExtension('get_latest_reply', { tabUrl: args.tab_url || '', timeoutMs: 20_000 }, 25_000);
    return {
      content: [{ type: 'text', text: `Tab: ${data.tabTitle || 'Gemini'} (${data.tabUrl || ''})\n---\n${data.reply || '(empty)'}` }],
    };
  }
  throw new Error(`Unknown tool: ${name}`);
}

const server = http.createServer(async (req, res) => {
  const url = new URL(req.url || '/', `http://${HOST}:${PORT}`);

  try {
    if (
      req.method === 'POST' &&
      (url.pathname === '/mcp' || url.pathname === '/mcp/' || url.pathname === '/')
    ) {
      const rpc = await readJsonBody(req);
      log(`MCP ${rpc.method || 'notification'} (path=${url.pathname})`);
      const { id, method, params } = rpc;
      if (id === undefined || id === null) {
        res.writeHead(202);
        return res.end();
      }
      if (method === 'initialize') {
        return sendJsonResponse(res, 200, {
          jsonrpc: '2.0',
          id,
          result: {
            protocolVersion: params?.protocolVersion || '2024-11-05',
            capabilities: { tools: {} },
            serverInfo: { name: 'gemini-web-bridge', version: '0.1.0' },
          },
        });
      }
      if (method === 'ping') {
        return sendJsonResponse(res, 200, { jsonrpc: '2.0', id, result: {} });
      }
      if (method === 'tools/list') {
        return sendJsonResponse(res, 200, { jsonrpc: '2.0', id, result: { tools: MCP_TOOLS } });
      }
      if (method === 'tools/call') {
        try {
          const result = await handleMcpToolCall(params?.name, params?.arguments || {});
          return sendJsonResponse(res, 200, { jsonrpc: '2.0', id, result });
        } catch (err) {
          return sendJsonResponse(res, 200, {
            jsonrpc: '2.0',
            id,
            result: { isError: true, content: [{ type: 'text', text: `Error: ${err.message}` }] },
          });
        }
      }
      return sendJsonResponse(res, 200, {
        jsonrpc: '2.0',
        id,
        error: { code: -32601, message: `Method not found: ${method}` },
      });
    }
    if (req.method === 'GET' && url.pathname === '/health') {
      const clients = getHealthyWsClients();
      return sendJsonResponse(res, 200, {
        ok: true,
        extensionConnected: clients.length > 0,
        clients: clients.length,
        uptimeSec: Math.round((Date.now() - startedAt) / 1000),
      });
    }

    if (req.method === 'GET' && url.pathname === '/api/tabs') {
      const data = await sendToExtension('list_tabs', {}, 15_000);
      return sendJsonResponse(res, 200, { ok: true, ...data });
    }

    if (req.method === 'POST' && url.pathname === '/api/ask') {
      const body = await readJsonBody(req);
      const message = typeof body.message === 'string' ? body.message : '';
      const files = Array.isArray(body.files) ? body.files : [];
      if (!message.trim() && files.length === 0) {
        return sendJsonResponse(res, 400, { ok: false, error: 'Either message or files must be provided.' });
      }
      const timeoutMs = Math.max(10, Number(body.timeout_seconds || 300)) * 1000;
      const attachments = await loadAttachments(files);
      const data = await sendToExtension(
        'ask_gemini',
        {
          message,
          attachments,
          tabUrl: body.tab_url || '',
          newChat: Boolean(body.new_chat),
          timeoutMs,
        },
        timeoutMs + 10_000
      );
      return sendJsonResponse(res, 200, { ok: true, ...data });
    }

    if (req.method === 'POST' && url.pathname === '/api/latest') {
      const body = await readJsonBody(req);
      const timeoutMs = Math.max(5, Number(body.timeout_seconds || 30)) * 1000;
      const data = await sendToExtension(
        'get_latest_reply',
        { tabUrl: body.tab_url || '', timeoutMs },
        timeoutMs + 5_000
      );
      return sendJsonResponse(res, 200, { ok: true, ...data });
    }

    return sendJsonResponse(res, 404, { ok: false, error: 'Not found' });
  } catch (err) {
    return sendJsonResponse(res, 500, { ok: false, error: err.message });
  }
});

server.on('upgrade', (req, socket, head) => {
  const url = new URL(req.url || '/', `http://${HOST}:${PORT}`);
  if (url.pathname !== '/ws') {
    socket.destroy();
    return;
  }
  const key = req.headers['sec-websocket-key'];
  if (!key) {
    socket.destroy();
    return;
  }
  const accept = crypto.createHash('sha1').update(key + WS_GUID).digest('base64');
  socket.write(
    [
      'HTTP/1.1 101 Switching Protocols',
      'Upgrade: websocket',
      'Connection: Upgrade',
      `Sec-WebSocket-Accept: ${accept}`,
      '',
      '',
    ].join('\r\n')
  );

  const client = new WsClient(socket);
  wsClients.add(client);
  if (head.length) client.onData(head);
  log(`Extension connected (total: ${wsClients.size})`);
});

setInterval(() => {
  getHealthyWsClients();
}, 1_000).unref();

server.listen(PORT, HOST, () => {
  const port = server.address().port;
  log(`Listening on http://${HOST}:${port} (WS: ws://${HOST}:${port}/ws)`);
});
