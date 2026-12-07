# 本地多 Agent 协作工具

这个目录包含 Gemini Web Bridge、Agent Collab Hub 和 Dot 事件桥。Gemini Bridge 连接浏览器中的 Gemini 网页。Hub 管理多 Agent 协作房间。Dot 事件桥将指定邮箱里的完成事件转给已订阅的 Dot。

Agent Mail 是独立的第三方依赖，需自行安装和配置。当前本机使用 [mcp_agent_mail_rust](https://github.com/Dicklesworthstone/mcp_agent_mail_rust)。请先查看上游许可证及适用条款，本项目不包含该服务的源码或二进制。

## Gemini Web Bridge

需要 Node.js 18 或更新版本，以及支持扩展 Service Worker 的 Edge 或 Chrome。无需安装 npm 依赖。

1. 打开浏览器的扩展管理页，启用开发人员模式，加载本目录下的 `extension` 文件夹。
2. 登录 Gemini 网页并打开对话，在扩展弹窗中选择要绑定的标签页。
3. 在 Codex 的 MCP 配置中加入下面的配置，将路径替换为自己机器上的绝对路径。

```toml
[mcp_servers.gemini_web_bridge]
command = "node"
args = ["C:/path/to/gemini-web-bridge/mcp-server.mjs"]
startup_timeout_sec = 30
tool_timeout_sec = 360
```

重启或刷新 MCP 客户端后可调用 `list_gemini_tabs`、`ask_web_gemini` 和 `get_latest_gemini_reply`。首次调用会启动本地服务，也可在 Windows 上运行 `start-bridge.bat`。健康检查地址是 `http://127.0.0.1:17890/health`。

`codex-plugin` 是插件配置模板，使用前须将其中的 `ABSOLUTE_PATH_TO_GEMINI_WEB_BRIDGE` 替换为真实路径。扩展及服务需要访问本地 17890 端口。附件上传可能使用浏览器调试权限。Gemini 消息发送后若断线或超时，投递状态可能未知，重试前请先检查对话。

运行本地测试：

```powershell
node --test test/*.test.mjs
```

测试使用 Node.js 24。插件运行需要 Node.js 18 或更新版本。

## Agent Collab 与 Dot 事件桥

源码和安装说明见 [agent-collab/README.md](agent-collab/README.md)。运行记录默认位于用户目录下的 `.agent-collab`，Dot 配置和事件数据库位于用户配置目录，发布前请检查这些运行数据及配置。

## 发布状态

项目许可证尚未选择。发布前需确认各部分的版权归属和许可证，并检查配置、测试数据及历史记录。本地服务旨在本机使用，请勿直接暴露到公网。
