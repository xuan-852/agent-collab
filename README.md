# 本地多 Agent 协作工具（Agent Collab）

一套面向真实工程落地的本地多 Agent 协作工具箱，五个组件可以**按需拆分使用**，也可以串成完整闭环：

1. **Gemini Web Bridge（根目录）**：零 npm 依赖的本地 MCP + 浏览器扩展桥，让 Codex / OpenCode 等 MCP 客户端直接向浏览器里的 **Gemini 网页端（`gemini.google.com`）** 发送消息与本地附件并取回评审（跨 Windows / macOS / Linux）。
2. **Mail Wake Dispatcher（`mail-wake/`）**：零 npm 依赖的**邮件主动唤醒调度器**，监听本地 Agent Mail 收件箱，收到 `ack_required: true` / `urgent` / `[WAKE]` / `[REVIEW]` 邮件时自动唤醒 **Antigravity、Codex 或 OpenCode**（支持 `[session:<id>]` 定向会话路由、防死循环跳数限制、限流自动冷却和崩溃不盲目重放）。
3. **Local Task Node（`local-task-node/`，命令 `task`）**：零第三方依赖的确定性本机任务账本 + 进程指纹监控 + 终端实时卡点看板（`task watch`），专门管 OpenCode CLI 等长耗时本机任务的开工、完工、防双跑、断电对账和 Gemini 评审捞回。
4. **Agent Collab Hub（`agent-collab/`）**：Windows 下的多 Agent 协作房间、Web 控制台与桌面浮窗 HUD，支持调度本机 **Codex CLI** 与 **Antigravity (`agy`) CLI**。
5. **Dot 事件桥（`agent-collab/hub/dot_events.py`）**：将指定项目邮箱里的 `work.completed` 完成事件转发给已订阅的 Dot。

> **第三方依赖说明**：Agent Mail 为独立运行的第三方服务，需自行安装与配置（当前本机使用 [mcp_agent_mail_rust](https://github.com/Dicklesworthstone/mcp_agent_mail_rust)）。本项目不包含该服务的源码或二进制，请先查阅上游许可证。

---

## 一、Gemini Web Bridge（2 分钟上手，零 npm 依赖）

**环境要求**：Node.js 18+，支持 MV3 扩展的 Edge 或 Chrome。

1. 打开 `edge://extensions`（或 `chrome://extensions`）→ 开启**开发人员模式** → **加载解压缩的扩展** → 选择本仓库下的 `extension/` 目录。
2. 在浏览器打开 `https://gemini.google.com` 并进入对话 → 点击扩展图标 → 点击对应标签页的 **「绑定」**。
3. 在 MCP 客户端里配置本仓库路径（替换为本机绝对路径）：

### 接入 Codex（`~/.codex/config.toml`）

```toml
[mcp_servers.gemini_web_bridge]
command = "node"
args = ["C:/path/to/agent-collab/mcp-server.mjs"]
startup_timeout_sec = 30
tool_timeout_sec = 360
```

### 接入 OpenCode（`~/.config/opencode/opencode.json`）

```json
{
  "mcp": {
    "gemini_web_bridge": {
      "type": "local",
      "command": ["node", "C:/path/to/agent-collab/mcp-server.mjs"],
      "enabled": true
    }
  }
}
```

重启客户端后即可调用 `list_gemini_tabs`、`ask_web_gemini`、`get_latest_gemini_reply`。首次调用自动拉起本地服务（`http://127.0.0.1:17890/health`），Windows 上也可直接运行 `start-bridge.bat`。

> **权限与防重发提示**
> - 扩展的 `debugger` 权限**仅**在上传本地附件给 Gemini 网页时临时使用 CDP，不采集隐私数据。
> - `codex-plugin/` 是 Codex 插件模板，使用前请替换其中的 `ABSOLUTE_PATH_TO_GEMINI_WEB_BRIDGE`。
> - 若 Gemini 长思考期间断线或超时，投递状态未知，**重试前请先调用 `get_latest_gemini_reply` 或 `task review <单号> --pull`**，避免重复发送。

运行测试（`bridge-connections.test.mjs` 包含真实心跳超时验证，约需 45 秒）：

```powershell
node --test test/*.test.mjs
```

---

## 二、Mail Wake Dispatcher（`mail-wake/`，发邮件自动唤醒本机 Agent）

本机常驻调度器（零 npm 依赖），让本机各个 Agent 之间通过 Agent Mail 互相发一封带 `ack_required: true` 或 `[WAKE]` / `[REVIEW]` 的邮件，就能自动拉起对应的 **Antigravity / Codex / OpenCode** 会话开工；普通同步邮件不唤醒、零额度消耗。

- 详细配置与 PM2 常驻说明见 [mail-wake/README.md](mail-wake/README.md)。
- 路由模板见 [mail-wake/routes.example.json](mail-wake/routes.example.json)。

---

## 三、Local Task Node（`local-task-node/`，推荐配合 OpenCode CLI 使用）

解决“云端总控断线后不知道本机进程死活、重复派单、看不清任务到底卡在哪”的痛点。零第三方依赖，仅需 Python 3.10+。

```powershell
cd local-task-node
.\install-task-cmd.ps1   # 安装全局短命令 `task`
task demo                # 跑一张无害自检单
task watch               # 打开实时刷新的终端卡点看板
```

完整命令手册与 OpenCode 隔离工单示例见 [local-task-node/README.md](local-task-node/README.md)。

---

## 四、Agent Collab Hub 与 Dot 事件桥（Windows 进阶）

完整安装与启动步骤见 [agent-collab/README.md](agent-collab/README.md)。运行数据默认写入 `~/.agent-collab`，Dot 事件配置默认位于 `~/.config/agent-collab/dot-events.env`。

---

## 五、关于 OpenCode 接入方式的对照表

| 场景 | 状态 | 怎么用 |
| :--- | :--- | :--- |
| **OpenCode 调用网页 Gemini 做评审** | ✅ 已支持 | 在 `opencode.json` 配置 `gemini_web_bridge` MCP 即可。 |
| **发 Agent Mail 自动唤醒 OpenCode 开工** | ✅ 已支持 | 使用 `mail-wake/`，在 `routes.json` 启用 `adapter: "opencode"`，收到 `[WAKE]`/`[REVIEW]`/`ack_required: true` 邮件即可自动唤醒指定或新建 OpenCode 会话。 |
| **由 Dot / 本机节点隔离执行 OpenCode CLI 并落盘对账** | ✅ 已支持 | 通过 `local-task-node`（`task add --cmd "opencode run ..."` + `task run` / `task serve` + `task watch`）实现开工/完工记录、防双跑与崩溃对账。 |
| **Hub 摘要员借用 OpenCode API 配置** | ✅ 已支持 | `agent-collab` 可选摘要功能会读取 `opencode.json` 中的 OpenAI 兼容 provider。 |
| **OpenCode 直接作为 Hub 群聊房间发言节点** | ⏳ 暂未内置 | `agent-collab/hub/adapters.py` 目前内置了 `Codex CLI` 与 `Antigravity (agy) CLI`，尚未内置 `OpenCodeAdapter`。 |

---

## 安全与许可证

- 本项目所有本地 HTTP / WebSocket 服务均设计为**仅限本机回环地址（`127.0.0.1`）使用**，请勿直接暴露到公网。
- 本仓库采用 [MIT License](LICENSE)。
