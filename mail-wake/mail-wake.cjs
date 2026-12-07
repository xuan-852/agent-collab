'use strict';

const fs = require('fs');
const os = require('os');
const path = require('path');
const net = require('net');
const { spawn } = require('child_process');

const HOME = os.homedir();
const LOCAL_APP_DATA = process.env.LOCALAPPDATA || path.join(HOME, 'AppData', 'Local');
const CONFIG_DIR = process.env.AGENT_MAIL_CONFIG_DIR || path.join(HOME, '.config', 'agent-mail');
const ROUTES_FILE = process.env.AGENT_MAIL_ROUTES || path.join(CONFIG_DIR, 'routes.json');
const STATE_FILE = process.env.AGENT_MAIL_STATE || path.join(CONFIG_DIR, 'mail-wake-state.json');

const MAIL_BIN = process.env.AGENT_MAIL_BIN || path.join(LOCAL_APP_DATA, 'Programs', 'mcp-agent-mail', 'am.exe');
const AGENTAPI =
  process.env.ANTIGRAVITY_AGENTAPI_EXE ||
  path.join(LOCAL_APP_DATA, 'Programs', 'antigravity', 'resources', 'bin', 'language_server.exe');
const AGY_EXE =
  process.env.ANTIGRAVITY_EXE || path.join(LOCAL_APP_DATA, 'Programs', 'antigravity', 'Antigravity.exe');
const AGY_DAEMON = process.env.ANTIGRAVITY_DAEMON || path.join(HOME, '.gemini', 'antigravity', 'daemon');
const OPENCODE_EXE =
  process.env.OPENCODE_EXE ||
  path.join(LOCAL_APP_DATA, 'Programs', 'ai.opencode.desktop', 'resources', 'opencode-cli.exe');

function resolveCodexExe() {
  if (process.env.CODEX_EXE && fs.existsSync(process.env.CODEX_EXE)) return process.env.CODEX_EXE;
  const candidates = [];
  // 1. Codex Desktop App (WindowsApps)
  try {
    const wa = path.join(process.env.ProgramFiles || 'C:\\Program Files', 'WindowsApps');
    for (const d of fs.readdirSync(wa).filter((n) => /^OpenAI\.Codex_/i.test(n)).sort().reverse()) {
      candidates.push(path.join(wa, d, 'app', 'resources', 'codex.exe'));
    }
  } catch {}
  // 2. VS Code Codex extension
  try {
    const ext = path.join(HOME, '.vscode', 'extensions');
    for (const d of fs.readdirSync(ext).filter((n) => /^openai\.chatgpt-/i.test(n)).sort().reverse()) {
      candidates.push(path.join(ext, d, 'bin', 'windows-x86_64', 'codex.exe'));
    }
  } catch {}
  // 3. Codex AppData bin
  try {
    const localBin = path.join(LOCAL_APP_DATA, 'OpenAI', 'Codex', 'bin');
    for (const d of fs.readdirSync(localBin).sort().reverse()) {
      candidates.push(path.join(localBin, d, 'codex.exe'));
    }
  } catch {}
  for (const p of candidates) {
    if (fs.existsSync(p)) return p;
  }
  return null;
}

const CODEX_EXE = resolveCodexExe();

const RATE_LIMIT_RE = /rate.?limit|quota|429|usage.?limit|too many requests|额度/i;
const SESSION_TAG_RE = /\[session:([A-Za-z0-9._-]+)\]/i;
const WAKE_TAG_RE = /\[(WAKE|REVIEW|REQUEST)\b/i;

const busyAgents = new Set();

function loadRoutes() {
  const defaults = {
    project: process.env.AGENT_MAIL_PROJECT || process.cwd(),
    host: process.env.AGENT_MAIL_HOST || '127.0.0.1',
    port: Number(process.env.AGENT_MAIL_PORT || 8765),
    pollMs: Number(process.env.AGENT_MAIL_WAKE_POLL_MS || 5000),
    maxHopsPerWindow: 3,
    hopWindowMs: 600000,
    rateLimitCooldownMs: 900000,
    commandTimeoutMs: 600000,
    agents: {
      GreenCastle: { enabled: true, adapter: 'antigravity', sessionId: null },
      BlueLake: { enabled: true, adapter: 'codex', sessionId: null, fallbackLast: false },
      RedHarbor: { enabled: true, adapter: 'opencode', sessionId: null, fallbackContinue: false }
    }
  };
  try {
    const raw = JSON.parse(fs.readFileSync(ROUTES_FILE, 'utf8'));
    return {
      ...defaults,
      ...raw,
      agents: { ...defaults.agents, ...(raw.agents || {}) }
    };
  } catch {
    return defaults;
  }
}

function loadState() {
  try {
    const raw = JSON.parse(fs.readFileSync(STATE_FILE, 'utf8'));
    const cursors = raw.cursors || {};
    const sessions = raw.sessions || {};
    if (raw.cursor !== undefined && cursors.GreenCastle === undefined) {
      cursors.GreenCastle = raw.cursor;
    }
    if (raw.conversationId && !sessions.GreenCastle) {
      sessions.GreenCastle = raw.conversationId;
    }
    return {
      cursors,
      sessions,
      pending: raw.pending || {},
      recent: raw.recent || {},
      hops: raw.hops || {},
      cooldownUntil: raw.cooldownUntil || {}
    };
  } catch (error) {
    if (error.code !== 'ENOENT') throw error;
    return { cursors: {}, sessions: {}, pending: {}, recent: {}, hops: {}, cooldownUntil: {} };
  }
}

let state = loadState();

function saveState() {
  fs.mkdirSync(path.dirname(STATE_FILE), { recursive: true });
  const tmp = STATE_FILE + '.tmp';
  fs.writeFileSync(tmp, JSON.stringify(state, null, 2));
  fs.renameSync(tmp, STATE_FILE);
}

function runCmd(file, args, opts = {}) {
  return new Promise((resolve, reject) => {
    const { timeout, ...spawnOpts } = opts;
    const child = spawn(file, args, {
      windowsHide: true,
      stdio: ['ignore', 'pipe', 'pipe'],
      ...spawnOpts
    });
    let stdout = '';
    let stderr = '';
    let timedOut = false;
    let timer = null;
    if (timeout && timeout > 0) {
      timer = setTimeout(() => {
        timedOut = true;
        try { child.kill(); } catch {}
      }, timeout);
    }
    child.stdout.on('data', (chunk) => {
      if (stdout.length < 8 * 1024 * 1024) stdout += chunk.toString('utf8');
    });
    child.stderr.on('data', (chunk) => {
      if (stderr.length < 2 * 1024 * 1024) stderr += chunk.toString('utf8');
    });
    child.on('error', (err) => {
      if (timer) clearTimeout(timer);
      reject(Object.assign(err, { stdout, stderr }));
    });
    child.on('close', (code) => {
      if (timer) clearTimeout(timer);
      if (timedOut) {
        reject(Object.assign(new Error(`Command timed out after ${timeout}ms`), { stdout, stderr }));
      } else if (code !== 0) {
        reject(Object.assign(new Error(`Command exited with code ${code}`), { code, stdout, stderr }));
      } else {
        resolve({ stdout, stderr });
      }
    });
  });
}

function canConnect(port) {
  return new Promise((resolve) => {
    const sock = net.createConnection({ host: '127.0.0.1', port }, () => {
      sock.destroy();
      resolve(true);
    });
    sock.setTimeout(500, () => {
      sock.destroy();
      resolve(false);
    });
    sock.on('error', () => resolve(false));
  });
}

function isPidAlive(pid) {
  try {
    process.kill(Number(pid), 0);
    return true;
  } catch {
    return false;
  }
}

async function findAntigravityHub() {
  let files = [];
  try {
    files = fs.readdirSync(AGY_DAEMON).filter((n) => /^hub_\d+\.json$/.test(n));
  } catch {
    return null;
  }
  for (const name of files) {
    try {
      const info = JSON.parse(fs.readFileSync(path.join(AGY_DAEMON, name), 'utf8'));
      if (isPidAlive(info.pid) && (await canConnect(info.httpPort))) return info;
    } catch {
      // ignore stale hub file
    }
  }
  return null;
}

async function fetchInboxEvents(cfg, agent, extraArgs) {
  const { stdout } = await runCmd(MAIL_BIN, [
    'inbox-events',
    '--host',
    cfg.host,
    '--port',
    String(cfg.port),
    '--project',
    cfg.project,
    '--agent',
    agent,
    '--format',
    'json',
    ...extraArgs
  ]);
  return JSON.parse(stdout);
}

function shouldWakeEvent(ev, recipient) {
  if (!ev) return false;
  if (ev.from && ev.from === recipient) return false;
  if (ev.kind && ev.kind !== 'to') return false;
  if (ev.ack_required === true) return true;
  if (String(ev.importance || '').toLowerCase() === 'urgent') return true;
  const subj = String(ev.subject || '').trim();
  if (/^re:/i.test(subj)) return false;
  if (WAKE_TAG_RE.test(subj)) return true;
  return false;
}

function extractExplicitSession(events) {
  for (let i = events.length - 1; i >= 0; i--) {
    const m = SESSION_TAG_RE.exec(events[i].subject || '');
    if (m && m[1]) return m[1];
  }
  return null;
}

function checkAndRecordHop(cfg, from, to) {
  const now = Date.now();
  const key = `${from || 'unknown'}->${to}`;
  const list = (state.hops[key] || []).filter((ts) => now - ts < cfg.hopWindowMs);
  if (list.length >= cfg.maxHopsPerWindow) {
    state.hops[key] = list;
    saveState();
    return false;
  }
  list.push(now);
  state.hops[key] = list;
  saveState();
  return true;
}

function buildWakePrompt(cfg, recipient, wakeEvents) {
  const lines = wakeEvents.map(
    (e) => `- msg#${e.message_id} from ${e.from} (${e.importance || 'normal'}, ack=${Boolean(e.ack_required)}): ${e.subject || '(no subject)'}`
  );
  return [
    `Agent Mail wake-up for ${recipient}.`,
    `Project: ${cfg.project}`,
    `Pending review/action message(s):`,
    ...lines,
    `Instructions:`,
    `1. Read only the indicated message via MCP resources/read: resource://message/${wakeEvents[0].message_id}?project=${encodeURIComponent(cfg.project)}.`,
    `2. After reading this message, call mark_message_read for its ID (acknowledge_message if acknowledgement was requested). If MCP tools are hidden, use the same local MCP HTTP endpoint http://${cfg.host}:${cfg.port}/mcp/. Act only on this request.`,
    `3. Reply via reply_message (or send_message) to the sender. Only set ack_required=true on your reply if you explicitly need another automated wake-up turn.`
  ].join('\n');
}

function extractUuid(text) {
  try {
    const x = JSON.parse(text);
    const id =
      x.conversationId ||
      x.conversation_id ||
      x.sessionID ||
      x.sessionId ||
      x.session_id ||
      x.response?.newConversation?.conversationId ||
      x.response?.conversationId ||
      x.data?.conversationId;
    if (id) return id;
  } catch {
    // fall through
  }
  const m = String(text || '').match(/[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}/i);
  return m ? m[0] : null;
}

function extractOpenCodeSessionId(stdout) {
  const lines = String(stdout || '').split(/\r?\n/);
  for (const line of lines) {
    if (!line.trim().startsWith('{')) continue;
    try {
      const obj = JSON.parse(line);
      const sid = obj.sessionID || obj.sessionId || obj.session_id || obj.part?.sessionID;
      if (sid) return sid;
    } catch {
      // ignore non-json line
    }
  }
  return null;
}

async function wakeAntigravity(cfg, recipient, targetSession, prompt) {
  let hub = await findAntigravityHub();
  if (!hub) {
    spawn(AGY_EXE, [], { detached: true, stdio: 'ignore', windowsHide: false }).unref();
    for (let i = 0; i < 60 && !hub; i++) {
      await new Promise((r) => setTimeout(r, 1000));
      hub = await findAntigravityHub();
    }
  }
  if (!hub) throw new Error('Antigravity hub unavailable');

  const env = {
    ...process.env,
    ANTIGRAVITY_LS_ADDRESS: `http://127.0.0.1:${hub.httpPort}`,
    ANTIGRAVITY_LS_CSRF_TOKEN: hub.csrfToken,
    ANTIGRAVITY_CSRF_TOKEN: hub.csrfToken
  };

  if (targetSession) {
    await runCmd(AGENTAPI, ['agentapi', 'send-message', '--title=Agent Mail wake-up', targetSession, prompt], {
      env,
      timeout: cfg.commandTimeoutMs
    });
    console.log(`[wake] Antigravity (${recipient}) delivered to session ${targetSession}`);
    return;
  }

  const { stdout } = await runCmd(AGENTAPI, ['agentapi', 'new-conversation', '--title=Agent Mail inbox monitor', prompt], {
    env,
    timeout: cfg.commandTimeoutMs
  });
  const cid = extractUuid(stdout);
  if (cid) {
    state.sessions[recipient] = cid;
    saveState();
    console.log(`[wake] Antigravity (${recipient}) started new session ${cid}`);
  }
}

async function wakeCodex(cfg, recipient, agentCfg, targetSession, prompt) {
  const codexBin = agentCfg.codexExe || CODEX_EXE || resolveCodexExe();
  if (!codexBin) throw new Error('Codex desktop codex.exe not found');

  const buildArgs = (session) => {
    const a = ['exec'];
    if (agentCfg.model) a.push('-m', agentCfg.model);
    if (session) {
      a.push('resume', session, prompt);
    } else if (agentCfg.fallbackLast && !targetSession) {
      a.push('resume', '--last', prompt);
    } else {
      a.push(prompt);
    }
    return a;
  };

  const res = await runCmd(codexBin, buildArgs(targetSession), {
    cwd: cfg.project,
    timeout: cfg.commandTimeoutMs
  });
  const sidMatch = String(res.stderr || '').match(/session id:\s*([0-9a-f-]{36})/i);
  if (sidMatch && sidMatch[1]) {
    state.sessions[recipient] = sidMatch[1];
    saveState();
  }
  const preview = String(res.stdout || '').replace(/\s+/g, ' ').trim().slice(0, 240);
  console.log(`[wake] Codex (${recipient}) finished (stdout=${res.stdout.length}B): ${preview}`);
}

async function wakeOpenCode(cfg, recipient, agentCfg, targetSession, prompt) {
  const opencodeBin = agentCfg.opencodeExe || OPENCODE_EXE;
  const args = ['run', '--auto', '--format', 'json'];
  if (agentCfg.model) {
    args.push('-m', agentCfg.model);
  }
  if (targetSession) {
    args.push('-s', targetSession);
  } else if (agentCfg.fallbackContinue) {
    args.push('-c');
  } else {
    args.push('--title', 'Agent Mail Review');
  }
  args.push(prompt);

  console.log(`[wake] OpenCode (${recipient}) invoking headless run (session=${targetSession || (agentCfg.fallbackContinue ? '-c' : 'new')})`);
  const res = await runCmd(opencodeBin, args, {
    cwd: cfg.project,
    timeout: cfg.commandTimeoutMs
  });
  const sid = extractOpenCodeSessionId(res.stdout);
  if (sid && !targetSession) {
    state.sessions[recipient] = sid;
    saveState();
  }
  console.log(`[wake] OpenCode (${recipient}) finished (session=${sid || targetSession || 'unknown'}, stdout=${res.stdout.length}B)`);
}

async function dispatchAgent(cfg, recipient, agentCfg) {
  if (!agentCfg || !agentCfg.enabled) return;
  if (busyAgents.has(recipient)) return;

  busyAgents.add(recipient);
  let job;
  try {
    const cursor = state.cursors[recipient];
    if (cursor === undefined || cursor === null) {
      const init = await fetchInboxEvents(cfg, recipient, ['--position-now']);
      state.cursors[recipient] = init.next_cursor;
      saveState();
      console.log(`[wake] initialized cursor for ${recipient} at ${init.next_cursor}`);
      return;
    }

    const payload = await fetchInboxEvents(cfg, recipient, ['--after', String(cursor), '--limit', '100']);
    const events = payload.events || [];
    const queue = state.pending[recipient] ||= [];
    if (events.length) {
      for (const event of events) {
        if (!shouldWakeEvent(event, recipient)) continue;
        if (queue.some((entry) => entry.event.message_id === event.message_id)) continue;
        const session = extractExplicitSession([event]) || agentCfg.sessionId || state.sessions[recipient] || null;
        queue.push({ event, session, status: 'queued', retryAt: 0 });
      }
      state.cursors[recipient] = payload.next_cursor;
      saveState();
    }

    const now = Date.now();
    const cooldownUntil = state.cooldownUntil[recipient] || 0;
    if (now < cooldownUntil) return;
    job = queue.find((entry) => entry.status === 'queued' && entry.retryAt <= now);
    if (!job) return;
    const primarySender = job.event.from || 'unknown';
    if (!checkAndRecordHop(cfg, primarySender, recipient)) {
      job.reason = 'local_hop_limit';
      job.retryAt = state.hops[`${primarySender}->${recipient}`][0] + cfg.hopWindowMs;
      saveState();
      return;
    }

    const targetSession = job.session;
    const prompt = buildWakePrompt(cfg, recipient, [job.event]);
    job.status = 'dispatching';
    delete job.reason;
    saveState();

    if (agentCfg.adapter === 'antigravity') {
      await wakeAntigravity(cfg, recipient, targetSession, prompt);
    } else if (agentCfg.adapter === 'codex') {
      await wakeCodex(cfg, recipient, agentCfg, targetSession, prompt);
    } else if (agentCfg.adapter === 'opencode') {
      await wakeOpenCode(cfg, recipient, agentCfg, targetSession, prompt);
    } else {
      throw new Error(`Unknown adapter: ${agentCfg.adapter}`);
    }
    finishJob(recipient, job, 'dispatched');
  } catch (err) {
    const tailErr = `${err.message || ''}\n${String(err.stderr || '').slice(-800)}\n${String(err.stdout || '').slice(-400)}`;
    if (job && RATE_LIMIT_RE.test(tailErr)) {
      state.cooldownUntil[recipient] = Date.now() + cfg.rateLimitCooldownMs;
      Object.assign(job, { status: 'queued', reason: 'provider_rate_limit', retryAt: state.cooldownUntil[recipient] });
      saveState();
      console.error(`[wake] ${recipient} hit rate limit; cooling down for ${cfg.rateLimitCooldownMs / 60000}m`);
    } else if (job && /already has an active writer|thread-store conflict/i.test(tailErr)) {
      Object.assign(job, { status: 'queued', reason: 'session_busy', retryAt: Date.now() + 60000 });
      saveState();
    } else {
      if (job) finishJob(recipient, job, 'failed', err.message);
      console.error(`[wake] ${recipient} error:`, err.message || err);
      if (err.stderr) console.error(`[wake] ${recipient} stderr tail:`, String(err.stderr).slice(-600));
    }
  } finally {
    busyAgents.delete(recipient);
  }
}

function finishJob(recipient, job, status, reason) {
  const recent = state.recent[recipient] ||= [];
  recent.push({ message_id: job.event.message_id, session: job.session, status, reason, time: Date.now() });
  if (recent.length > 200) recent.shift();
  state.pending[recipient] = state.pending[recipient].filter((item) => item !== job);
  saveState();
}

async function tickAll() {
  const cfg = loadRoutes();
  const entries = Object.entries(cfg.agents || {});
  await Promise.all(entries.map(([name, agentCfg]) => dispatchAgent(cfg, name, agentCfg)));
}

if (require.main === module) {
  if (process.argv[2] === 'status') {
    const [, , , recipient, id] = process.argv;
    const job = state.pending[recipient]?.find((item) => String(item.event.message_id) === id);
    const receipt = state.recent[recipient]?.findLast((item) => String(item.message_id) === id);
    console.log(
      JSON.stringify({
        receipt: job
          ? { message_id: job.event.message_id, session: job.session, status: job.status, reason: job.reason, retryAt: job.retryAt }
          : receipt || null,
        cooldownUntil: state.cooldownUntil[recipient] || null,
        providerRemaining: null
      })
    );
  } else {
    // After a crash the adapter may already have accepted the request. Do not replay side effects.
    for (const [recipient, jobs] of Object.entries(state.pending)) {
      for (const job of jobs.filter((item) => item.status === 'dispatching')) {
        finishJob(recipient, job, 'delivery_unknown', 'dispatcher_restarted');
      }
    }
    const startupCfg = loadRoutes();
    console.log(
      `[wake] tri-agent dispatcher watching ${startupCfg.project} -> ${Object.keys(startupCfg.agents).join(', ')} (poll=${startupCfg.pollMs}ms)`
    );
    tickAll();
    setInterval(tickAll, startupCfg.pollMs);
  }
}

module.exports = {
  shouldWakeEvent,
  extractExplicitSession,
  extractUuid,
  extractOpenCodeSessionId,
  buildWakePrompt
};
