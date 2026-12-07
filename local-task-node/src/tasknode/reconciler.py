"""Reconciler & bottleneck diagnostics: verifies real OS processes and explains where each ticket is stuck."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from . import db
from .winproc import is_same_process_alive


def _parse_iso(ts: Optional[str]) -> Optional[datetime]:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts)
    except ValueError:
        return None


def format_age(ts: Optional[str]) -> str:
    dt = _parse_iso(ts)
    if not dt:
        return "-"
    now = datetime.now(timezone.utc).astimezone()
    secs = max(0, int((now - dt).total_seconds()))
    if secs < 60:
        return f"{secs}s"
    mins, rem = divmod(secs, 60)
    if mins < 60:
        return f"{mins}m{rem:02d}s"
    hours, rem_m = divmod(mins, 60)
    return f"{hours}h{rem_m:02d}m"


def age_seconds(ts: Optional[str]) -> int:
    dt = _parse_iso(ts)
    if not dt:
        return 0
    now = datetime.now(timezone.utc).astimezone()
    return max(0, int((now - dt).total_seconds()))


def reconcile_all(db_path: Optional[Path] = None) -> list[dict[str, Any]]:
    """Verify all RUNNING tickets against real Windows (pid, create_time) fingerprints.

    If the process or wrapper vanished without committing exit status (e.g. power loss,
    force kill, crash), mark the run & ticket as EXITED_UNEXPECTED instead of pretending
    it is still running or blindly re-running it.
    """
    db.init_db(db_path)
    reconciled: list[dict[str, Any]] = []
    tickets = db.list_tickets(db_path)

    for ticket in tickets:
        if ticket["state"] != "RUNNING":
            continue
        run_id = ticket["active_run_id"]
        if not run_id:
            continue
        detail = db.get_ticket_detail(ticket["id"], db_path)
        if not detail or not detail["runs"]:
            continue
        run = next((r for r in detail["runs"] if r["run_id"] == run_id), detail["runs"][0])

        child_pid = run.get("pid")
        child_ct = run.get("proc_create_time")
        runner_pid = run.get("runner_pid")
        runner_ct = run.get("runner_create_time")

        if child_pid:
            child_alive = is_same_process_alive(child_pid, child_ct)
            if not child_alive:
                reason = (
                    f"执行进程已消失（原 PID={child_pid} 指纹失效），疑似断电/强杀/异常崩溃；"
                    "已落账为 EXITED_UNEXPECTED，未自动重跑"
                )
                db.reconcile_unexpected_exit(ticket["id"], run_id, reason, db_path=db_path)
                reconciled.append({"ticket_id": ticket["id"], "run_id": run_id, "reason": reason})
        else:
            # Run was in STARTING before child PID was recorded; check if runner itself died.
            runner_alive = is_same_process_alive(runner_pid, runner_ct)
            if not runner_alive and age_seconds(run.get("started_at")) >= 2:
                reason = (
                    f"启动器进程已消失（runner PID={runner_pid}），未能记录子进程 PID；"
                    "已落账为 EXITED_UNEXPECTED，未自动重跑"
                )
                db.reconcile_unexpected_exit(ticket["id"], run_id, reason, db_path=db_path)
                reconciled.append({"ticket_id": ticket["id"], "run_id": run_id, "reason": reason})

    return reconciled


def diagnose_ticket(ticket: dict[str, Any], latest_run: Optional[dict[str, Any]]) -> dict[str, str]:
    """Return human-readable Chinese diagnosis of where a ticket is right now or stuck."""
    state = ticket["state"]
    tid = ticket["id"]

    if state == "APPROVED":
        wait = format_age(ticket["updated_at"])
        return {
            "severity": "wait",
            "stage": "待开工",
            "where": f"卡在「等待本机认领」（已等 {wait}）",
            "next": f"执行 task run {tid} 或开着 task serve",
        }

    if state == "RUNNING":
        if not latest_run:
            return {
                "severity": "warn",
                "stage": "执行中(缺运行记录)",
                "where": "状态为 RUNNING 但找不到 run 记录，请运行 task check",
                "next": "task check",
            }
        pid = latest_run.get("pid")
        elapsed = format_age(latest_run.get("started_at"))
        hb_sec = age_seconds(latest_run.get("heartbeat_at"))
        alive = is_same_process_alive(pid, latest_run.get("proc_create_time")) if pid else True
        if not alive:
            return {
                "severity": "err",
                "stage": "进程已消失",
                "where": f"原 PID={pid} 已不在（疑似强杀/掉电）",
                "next": "运行 task check 对账",
            }
        if hb_sec > 60:
            return {
                "severity": "warn",
                "stage": "心跳停滞",
                "where": f"PID={pid} 仍存活但心跳已停 {hb_sec}s（疑似卡死）",
                "next": f"运行 task log {tid} 看输出",
            }
        return {
            "severity": "ok",
            "stage": "真实执行中",
            "where": f"本机运行中（PID={pid or '启动中'} · 已跑 {elapsed} · 心跳正常）",
            "next": f"等待完工或 task log {tid}",
        }

    if state == "COMPLETED":
        wait = format_age(ticket["updated_at"])
        return {
            "severity": "wait",
            "stage": "已完工待验真",
            "where": f"OpenCode 已成功退出，卡在「等 {ticket['owner']} 验真/送 Gemini」（已等 {wait}）",
            "next": f"task show {tid} 查看产物与日志",
        }

    if state == "FAILED":
        code = latest_run.get("exit_code") if latest_run else "?"
        return {
            "severity": "err",
            "stage": "执行失败",
            "where": f"本机执行返回非零退出码（exit_code={code}）",
            "next": f"task log {tid} 排查后决定返工或关闭",
        }

    if state == "EXITED_UNEXPECTED":
        hint = ticket.get("stuck_hint") or "进程异常消失，未自动重跑"
        return {
            "severity": "err",
            "stage": "异常中断",
            "where": f"卡在「崩溃/掉电待人工核查」：{hint}",
            "next": f"task log {tid} 核查后用 task decide {tid} --action rework|close",
        }

    if state == "REVIEW_SENT":
        wait_s = age_seconds(ticket["updated_at"])
        wait = format_age(ticket["updated_at"])
        anchor = ticket.get("review_anchor") or "无锚点"
        if wait_s > 300:
            return {
                "severity": "warn",
                "stage": "等Gemini(超时预警)",
                "where": f"卡在「等 Gemini 评审」已 {wait}（锚点 {anchor}，切勿直接重发！）",
                "next": f"先查网页是否已有 {anchor} 回复，再执行 task review {tid} --state received",
            }
        return {
            "severity": "wait",
            "stage": "等Gemini评审",
            "where": f"已送审等回复（锚点 {anchor} · 已等 {wait}）",
            "next": f"收到后执行 task review {tid} --state received",
        }

    if state in ("REVIEW_RECEIVED", "AWAITING_DECISION"):
        wait = format_age(ticket["updated_at"])
        return {
            "severity": "warn",
            "stage": "待裁决",
            "where": f"证据与评审已齐，卡在「等 {ticket['owner']} 或你拍板下一步」（已等 {wait}）",
            "next": f"task decide {tid} --action close|rework|block --note \"...\"",
        }

    if state == "BLOCKED_HUMAN":
        hint = ticket.get("stuck_hint") or "需要你拍板"
        return {
            "severity": "err",
            "stage": "等你拍板",
            "where": f"已升级人工处理：{hint}",
            "next": f"处理后执行 task decide {tid} --action close|rework",
        }

    if state == "CLOSED":
        return {
            "severity": "done",
            "stage": "已结单",
            "where": ticket.get("decision_note") or "已完成并签收",
            "next": "-",
        }

    return {"severity": "wait", "stage": state, "where": state, "next": "-"}
