# Agent Collab 与 Dot 事件桥

本目录包含协作 Hub、Web 控制台、Windows HUD 和 Dot 事件桥。Hub 可启动本机 Codex CLI 和 Antigravity CLI 参与协作，并通过独立运行的 Agent Mail 服务交换消息。Dot 事件桥将指定项目邮箱里的完成事件转发给订阅的 Dot。

## 前提

- Windows、Python 3.11 或更新版本、Git，以及需要使用的 Codex CLI 和 Antigravity CLI。
- 安装 Python 依赖：`python -m pip install -r requirements.txt`。
- 单独安装并启动兼容的 Agent Mail 服务。默认地址为 `http://127.0.0.1:8765/mcp/`。相关上游来源和许可证见根目录 README。
- 按 Agent Mail 的要求配置认证。程序读取环境变量 `HTTP_BEARER_TOKEN`，或用户目录中的 `.config/mcp-agent-mail/config.env`。不要提交该文件。

## 启动 Hub

在本目录运行 `python -m hub.server`，然后访问 `http://127.0.0.1:8780`。也可在 Windows PowerShell 中运行 `.\start-collab.ps1`，同时启动控制台和 HUD。创建房间时填写本机项目的绝对路径。

房间、日志和工作树默认写到 `~/.agent-collab`。可在启动前设置 `AGENT_COLLAB_ROOT` 指定其他数据目录。CLI 必须位于 PATH，或将 Antigravity 的 `agy.exe` 放在数据目录的 `bin` 中。

可选摘要功能读取 `~/.config/opencode/opencode.json` 中的 OpenAI 兼容 provider。用 `AGENT_COLLAB_SUMMARIZER_PROVIDER` 和 `AGENT_COLLAB_SUMMARIZER_MODEL` 设置对应 provider 和模型。默认值分别为 `a6api2` 和 `deepseek-v4.1-flash`。未配置摘要服务时，协作摘要功能无法使用。

Hub 使用本机 HTTP 控制接口，请只绑定回环地址。界面操作可运行本地 Agent 和命令，创建 worktree 前请检查项目路径与工作模式。

## Dot 完成事件

确保 Agent Mail 服务和认证已配置。在本目录执行以下命令，项目路径和发件人替换为自己的值。

```powershell
python -m hub.dot_events init --project 'C:\path\to\project' --sender YourAgent
python -m hub.dot_events serve
```

初始化创建本地配置和专用收件身份，配置位于 `~/.config/agent-collab/dot-events.env`。事件服务默认监听 `127.0.0.1:8791/mcp`。通过 OpenAI Secure MCP Tunnel 将目标指向该地址，在工作区配置对应 MCP 连接，并使用本地生成的 `DOT_EVENTS_MCP_TOKEN` 作为 Bearer 凭据。具体步骤参见 [Secure MCP Tunnel 文档](https://developers.openai.com/api/docs/guides/secure-mcp-tunnels)。

本地发布一次完成事件可执行：

```powershell
python -m hub.dot_events publish --task-id 'example-01' --status completed --summary '任务完成'
```

可选 Codex Stop hook 使用 `python <本目录绝对路径>/run_dot_events.py codex-hook`。请按 Codex 的 hooks 配置与信任流程启用。

## 验证

```powershell
python -m unittest discover -s hub/tests
```

该目录是从本机运行代码整理出的独立副本。完成真实 Agent、Agent Mail、Tunnel 的端到端测试后再正式发布。
