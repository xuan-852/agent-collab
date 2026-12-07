# Agent Collab Hub 与 Dot 事件桥

本目录包含多 Agent 协作 Hub、Web 控制台、Windows 桌面浮窗 HUD 和 Dot 完成事件桥。

- **当前内置的本地节点**：`Codex CLI` 与 `Antigravity (agy) CLI`（通过独立运行的 Agent Mail 服务交换消息）。
- **关于 OpenCode**：本目录目前**未内置** OpenCode 节点适配器（`hub/adapters.py` 暂仅支持 Codex / Antigravity）；`opencode.json` 目前仅被可选的只读摘要功能用来读取 OpenAI 兼容 API 配置。

## 前提

- Windows、Python 3.11 或更新版本、Git，以及需要使用的 Codex CLI / Antigravity CLI。
- 安装 Python 依赖：`python -m pip install -r requirements.txt`。
- 单独安装并启动兼容的 Agent Mail 服务（默认地址 `http://127.0.0.1:8765/mcp/`，上游来源见根目录 [README.md](../README.md)）。
- 按 Agent Mail 的要求配置认证：程序会读取环境变量 `HTTP_BEARER_TOKEN`，或读取 `~/.config/mcp-agent-mail/config.env`（切勿提交该文件）。

## 启动 Hub

在本目录运行 `python -m hub.server`，然后访问 `http://127.0.0.1:8780`。也可在 Windows PowerShell 中运行 `.\start-collab.ps1`，同时启动控制台和桌面浮窗 HUD。创建房间时填写本机项目的绝对路径。

- 房间、日志和工作树默认写到 `~/.agent-collab`（可用环境变量 `AGENT_COLLAB_ROOT` 覆盖）。
- CLI 必须位于 `PATH` 中，或将 `agy.exe` 放在数据目录的 `bin/` 下。
- **可选摘要功能**：读取 `~/.config/opencode/opencode.json` 中的 OpenAI 兼容 provider。通过环境变量 `AGENT_COLLAB_SUMMARIZER_PROVIDER`（默认 `openai`）和 `AGENT_COLLAB_SUMMARIZER_MODEL`（默认 `deepseek-v4.1-flash`）指定；未配置时仅跳过自动摘要，不影响主流程。
- Hub 使用本机 HTTP 控制接口，请只绑定回环地址（`127.0.0.1`）。创建 worktree 前请确认目标项目路径与工作模式。

## Dot 完成事件桥

确保 Agent Mail 服务和认证已配置。在本目录执行（将项目路径和发件人替换为自己的值）：

```powershell
python -m hub.dot_events init --project 'C:\path\to\project' --sender YourAgent
python -m hub.dot_events serve
```

初始化会在 `~/.config/agent-collab/dot-events.env` 生成本地配置与专用收件身份。事件服务默认监听 `127.0.0.1:8791/mcp`，可通过 OpenAI Secure MCP Tunnel 暴露给工作区，并使用本地生成的 `DOT_EVENTS_MCP_TOKEN` 作为 Bearer 凭据（参见 [Secure MCP Tunnel 文档](https://developers.openai.com/api/docs/guides/secure-mcp-tunnels)）。

手动发布一条完成事件测试：

```powershell
python -m hub.dot_events publish --task-id 'example-01' --status completed --summary '任务完成'
```

可选 Codex Stop hook：`python <本目录绝对路径>/run_dot_events.py codex-hook`。

## 验证

```powershell
python -m unittest discover -s hub/tests
```
