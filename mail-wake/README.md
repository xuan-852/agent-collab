# Mail Wake Dispatcher（邮件主动唤醒本机 Agent）

本机常驻调度器（零第三方 npm 依赖）：监听本地 **Agent Mail** 收件箱，当收到需要处理的邮件时，自动唤醒对应的本机工作 Agent——支持 **Antigravity**、**Codex**、**OpenCode** 三端直连，并带防死循环、防限流打爆、防重启重复投递保护。

## 触发规则（省额度设计）

- **被动同步邮件（零额度消耗）**：`ack_required: false` 且标题无唤醒标签 → 只落箱，**绝不唤醒**。
- **主动唤醒邮件**：满足以下任一条件即自动唤醒目标 Agent：
  - `ack_required: true`
  - `importance: "urgent"`
  - 标题包含 `[WAKE]`、`[REVIEW]` 或 `[REQUEST]`（且不以 `Re:` 开头）
- **定向会话路由**：在邮件标题里写 `[session:<conversation_or_session_id>]`，或在 `routes.json` 里为某个 Agent 填固定 `sessionId`，即可把唤醒精准投递到指定会话。

## 内置安全护栏

1. **防互相死循环**：同一 `发件人 -> 收件人` 在 10 分钟内最多自动唤醒 `3` 次（可配 `maxHopsPerWindow` / `hopWindowMs`）。
2. **单 Agent 串行锁**：同一个 Agent 正在处理唤醒任务时不会并发重入；遇到会话被占用自动延后 60 秒重试。
3. **限流自动冷却**：检测到 `429 / rate limit / quota / 额度` 错误自动冷却 15 分钟后再重试。
4. **崩溃不盲目重放**：调度器异常重启时，上次处于 `dispatching` 状态的任务标记为 `delivery_unknown`，避免重复触发副作用。

## 快速上手（Windows）

1. 复制模板到用户配置目录并修改 `project` 为你的项目绝对路径：
   ```powershell
   New-Item -ItemType Directory -Force "$env:USERPROFILE\.config\agent-mail" | Out-Null
   Copy-Item routes.example.json "$env:USERPROFILE\.config\agent-mail\routes.json"
   ```
2. 确认本机已启动 `mcp-agent-mail`（默认 `127.0.0.1:8765`），且 `am.exe` 可访问（或通过环境变量 `AGENT_MAIL_BIN`、`CODEX_EXE`、`OPENCODE_EXE`、`ANTIGRAVITY_EXE` 指定路径）。
3. 前台试运行，或用 PM2 后台常驻：
   ```powershell
   # 前台试运行
   node mail-wake.cjs

   # 或用 PM2 常驻
   pm2 start ecosystem.example.cjs
   ```
4. 查询某条邮件的唤醒回执：
   ```powershell
   node mail-wake.cjs status RedHarbor 123
   ```
