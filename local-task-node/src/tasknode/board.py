"""Terminal dashboard renderer and STATUS.md exporter."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Optional

from . import bridges, db, reconciler
from .config import get_home_dir, get_status_md_path

RESET = "\033[0m"
BOLD = "\033[1m"
DIM = "\033[90m"
RED = "\033[91m"
GREEN = "\033[92m"
YELLOW = "\033[93m"
CYAN = "\033[96m"


def _badge(severity: str, stage: str, color: bool = True) -> str:
    symbols = {
        "ok": ("●", GREEN),
        "wait": ("◆", YELLOW),
        "warn": ("▲", YELLOW),
        "err": ("✖", RED),
        "done": ("✔", DIM),
    }
    sym, col = symbols.get(severity, ("•", CYAN))
    if not color:
        return f"{sym} {stage}"
    return f"{col}{BOLD}{sym} {stage}{RESET}"


def build_snapshot(db_path: Optional[Path] = None, do_reconcile: bool = True) -> dict[str, Any]:
    reconciled = reconciler.reconcile_all(db_path) if do_reconcile else []
    tickets = db.list_tickets(db_path)
    items: list[dict[str, Any]] = []
    counts = {"running": 0, "stuck_or_wait": 0, "error": 0, "closed": 0}

    for t in tickets:
        latest_run = db.get_latest_run(t["id"], db_path)
        diag = reconciler.diagnose_ticket(t, latest_run)
        if t["state"] == "RUNNING":
            counts["running"] += 1
        elif t["state"] == "CLOSED":
            counts["closed"] += 1
        elif diag["severity"] == "err":
            counts["error"] += 1
        else:
            counts["stuck_or_wait"] += 1
        items.append({"ticket": t, "latest_run": latest_run, "diagnosis": diag})

    events = db.list_recent_events(limit=6, db_path=db_path)
    bridge_status = bridges.probe_all_bridges()
    return {
        "generated_at": db.utc_now_iso(),
        "home": str(get_home_dir()),
        "counts": counts,
        "bridges": bridge_status,
        "reconciled": reconciled,
        "items": items,
        "recent_events": events,
    }


def render_terminal_board(
    snapshot: dict[str, Any],
    show_closed: bool = False,
    color: bool = True,
    watch_mode: bool = False,
) -> str:
    lines: list[str] = []
    c = snapshot["counts"]
    bar = "=" * 80
    hdr = f" 本机任务节点看板 (Local Task Node)  |  {snapshot['generated_at']}"
    summary = (
        f" 总览: 执行中 {c['running']}  |  卡点/待处理 {c['stuck_or_wait']}  |  "
        f"异常 {c['error']}  |  已结单 {c['closed']}"
    )
    br = snapshot.get("bridges") or {}
    gb = br.get("gemini_bridge", {})
    am = br.get("agent_mail", {})
    gb_badge = _badge(gb.get("severity", "err"), f"Gemini桥:{gb.get('label', '未知')}", color=color)
    am_badge = _badge(am.get("severity", "err"), f"AgentMail:{am.get('label', '未知')}", color=color)
    bridge_line = f" 通道: {gb_badge}   {am_badge}"

    if color:
        lines.append(f"{CYAN}{bar}{RESET}")
        lines.append(f"{BOLD}{hdr}{RESET}")
        lines.append(f"{summary}  {DIM}({snapshot['home']}){RESET}")
        lines.append(bridge_line)
        lines.append(f"{CYAN}{bar}{RESET}")
    else:
        lines.append(bar)
        lines.append(hdr)
        lines.append(f"{summary}  ({snapshot['home']})")
        lines.append(bridge_line)
        lines.append(bar)

    if snapshot["reconciled"]:
        for rec in snapshot["reconciled"]:
            msg = f" [对账告警] {rec['ticket_id']} ({rec['run_id']}): {rec['reason']}"
            lines.append(f"{RED}{BOLD}{msg}{RESET}" if color else msg)

    visible = [
        it for it in snapshot["items"]
        if show_closed or it["ticket"]["state"] != "CLOSED"
    ]

    if not visible:
        lines.append("")
        lines.append("  当前没有进行中或卡住的工单。")
        lines.append("  可以运行: task demo （跑一张无害测试单体验完整闭环）")
    else:
        for it in visible:
            t = it["ticket"]
            d = it["diagnosis"]
            run = it["latest_run"]
            lines.append("")
            tid_str = f"{CYAN}{BOLD}[{t['id']}]{RESET}" if color else f"[{t['id']}]"
            badge = _badge(d["severity"], d["stage"], color=color)
            meta = f"(负责: {t['owner']})"
            if run:
                meta += f"  [第{run['attempt']}次尝试]"
            lines.append(f"  {tid_str}  {badge}  {DIM}{meta}{RESET}" if color else f"  {tid_str}  {badge}  {meta}")
            lines.append(f"    标题: {t['title']}")
            where_line = f"    现状: {d['where']}"
            if color and d["severity"] == "err":
                lines.append(f"{RED}{where_line}{RESET}")
            elif color and d["severity"] == "warn":
                lines.append(f"{YELLOW}{where_line}{RESET}")
            else:
                lines.append(where_line)
            if d["next"] != "-":
                next_line = f"    建议: {d['next']}"
                lines.append(f"{DIM}{next_line}{RESET}" if color else next_line)

    lines.append("")
    sep = "--- 最近动态 " + "-" * 67
    lines.append(f"{DIM}{sep}{RESET}" if color else sep)
    if not snapshot["recent_events"]:
        lines.append("  (暂无事件)")
    else:
        for ev in snapshot["recent_events"]:
            ts = ev["created_at"][11:19] if len(ev["created_at"]) >= 19 else ev["created_at"]
            detail = (ev.get("detail") or "")[:72]
            line = f"  {ts}  {ev['ticket_id']:<14}  {ev['event_type']:<24}  {detail}"
            lines.append(f"{DIM}{line}{RESET}" if color else line)

    lines.append("")
    if watch_mode:
        footer = " 实时刷新中 (每 2 秒) · 按 Ctrl+C 退出 | 另开终端可用: task show <单号> / task log <单号>"
    else:
        footer = " 常用指令: task watch (实时窗口) | task show <单号> | task log <单号> | task run | task check"
    lines.append(f"{CYAN}{footer}{RESET}" if color else footer)
    return "\n".join(lines)


def write_status_markdown(db_path: Optional[Path] = None) -> Path:
    """Export a clean read-only STATUS.md so the user or Dot can inspect state anytime."""
    snap = build_snapshot(db_path=db_path, do_reconcile=False)
    c = snap["counts"]
    md: list[str] = [
        "# 本机任务节点状态看板 (STATUS)",
        "",
        f"- 更新时间: `{snap['generated_at']}`",
        f"- 总览: 执行中 **{c['running']}** | 卡点/待处理 **{c['stuck_or_wait']}** | 异常 **{c['error']}** | 已结单 **{c['closed']}**",
        "",
        "| 工单 | 状态 | 标题 | 当前位置 / 卡点诊断 | 建议动作 |",
        "| :--- | :--- | :--- | :--- | :--- |",
    ]
    if not snap["items"]:
        md.append("| - | - | 暂无工单 | - | `task demo` |")
    else:
        for it in snap["items"]:
            t = it["ticket"]
            d = it["diagnosis"]
            md.append(
                f"| `{t['id']}` | {d['stage']} (`{t['state']}`) | {t['title']} | {d['where']} | {d['next']} |"
            )

    md.extend(["", "## 最近审计事件", ""])
    for ev in snap["recent_events"]:
        md.append(f"- `{ev['created_at']}` **`{ev['ticket_id']}`** `{ev['event_type']}` ({ev['actor']}): {ev.get('detail') or ''}")

    out_path = get_status_md_path()
    tmp = out_path.with_suffix(".md.tmp")
    tmp.write_text("\n".join(md) + "\n", encoding="utf-8")
    tmp.replace(out_path)
    return out_path
