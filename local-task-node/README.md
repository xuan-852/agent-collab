# Local Task Node (`task`)

纯确定性本机任务节点（零第三方依赖、零模型额度消耗）：SQLite 任务账本 + Windows `(PID, create_time)` 进程指纹监控 + 产物哈希落盘 + 实时终端卡点看板。

用来解决“云端总控（如 Dot）断线后不知道本机 OpenCode CLI 死活、重复派单、长思考超时后找不到评审、人工看不清卡在哪”的问题。

## 快速安装（Windows，Python 3.10+）

```powershell
cd local-task-node
.\install-task-cmd.ps1
task demo
task watch
```

## 只需要记住一个词：`task`

| 指令 | 作用 |
| :--- | :--- |
| `task` | 立刻看当前所有工单与**卡在哪里**（顶部同时显示 Gemini 桥和 AgentMail 在线状态） |
| `task watch` | 打开**实时刷新终端窗口**（每 2 秒自动对账并刷新） |
| `task show <单号>` | 看某张单的完整状态、运行记录、产物路径和审计事件（加 `--json` 给 AI 读） |
| `task log <单号>` | 看最近一次执行的输出日志（加 `--err` 看错误日志） |
| `task add <单号> --title "..." --cmd "..." --workdir "..."` | 录入一张已批准 (`APPROVED`) 工单 |
| `task run [单号]` | 认领并执行一张工单（SQLite `BEGIN IMMEDIATE` 原子锁防双跑） |
| `task serve` | 常驻巡检，自动认领 `APPROVED` 工单并持续对账（绝不擅自派单） |
| `task check` | 立即核对 Windows `(PID, create_time)` 进程指纹，抓出掉电/强杀进程 |
| `task review <单号> --state sent\|received --anchor "..."` | 记录 Gemini 评审状态（带锚点幂等防重发） |
| `task review <单号> --pull` | 直接通过 Gemini Web Bridge (`/api/latest`) 捞回最新完整回复并入账 |
| `task decide <单号> --action close\|rework\|block --note "..."` | 记录裁决（结单 / 返工 / 升级人工） |
| `task demo` | 跑一张无害测试单，一键验证全链路 |

### 配合 OpenCode CLI 跑隔离工单示例

```powershell
task add G1-01 --title "隔离目录诊断" --workdir "C:\path\to\isolated-worktree" --cmd "opencode run \"检查基线并输出诊断，不改主仓\""
task run G1-01
```

## 运行数据与测试

- 运行账本默认存放在 `~/.local-task-node/`（含 `ledger.db`、`STATUS.md` 和 `runs/`，可用 `TASKNODE_HOME` 覆盖）。
- 运行单元测试：

```powershell
python -m unittest discover -s tests -v
```
