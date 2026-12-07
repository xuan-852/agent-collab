"""SQLite ledger for Local Task Node (single source of truth)."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
import sqlite3
from typing import Any, Iterator, Optional
import uuid

from .config import get_db_path

VALID_TICKET_STATES = {
    "APPROVED",
    "RUNNING",
    "COMPLETED",
    "FAILED",
    "EXITED_UNEXPECTED",
    "REVIEW_SENT",
    "REVIEW_RECEIVED",
    "AWAITING_DECISION",
    "BLOCKED_HUMAN",
    "CLOSED",
}


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


@contextmanager
def connect(db_path: Optional[Path] = None) -> Iterator[sqlite3.Connection]:
    path = db_path or get_db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=10.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA busy_timeout=5000;")
        conn.execute("PRAGMA foreign_keys=ON;")
        yield conn
    finally:
        conn.close()


def init_db(db_path: Optional[Path] = None) -> Path:
    path = db_path or get_db_path()
    with connect(path) as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS tickets (
                id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                command TEXT NOT NULL,
                workdir TEXT NOT NULL,
                owner TEXT NOT NULL DEFAULT 'dot',
                state TEXT NOT NULL,
                active_run_id TEXT,
                review_anchor TEXT,
                review_summary TEXT,
                decision_note TEXT,
                stuck_hint TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS runs (
                run_id TEXT PRIMARY KEY,
                ticket_id TEXT NOT NULL REFERENCES tickets(id),
                attempt INTEGER NOT NULL,
                state TEXT NOT NULL,
                pid INTEGER,
                proc_create_time TEXT,
                runner_pid INTEGER,
                runner_create_time TEXT,
                exit_code INTEGER,
                started_at TEXT NOT NULL,
                heartbeat_at TEXT,
                finished_at TEXT,
                stdout_path TEXT,
                stderr_path TEXT,
                manifest_path TEXT,
                artifact_sha256 TEXT
            );

            CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ticket_id TEXT NOT NULL,
                run_id TEXT,
                event_type TEXT NOT NULL,
                actor TEXT NOT NULL,
                detail TEXT,
                created_at TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_runs_ticket_id ON runs(ticket_id, attempt);
            CREATE INDEX IF NOT EXISTS idx_events_ticket_id ON events(ticket_id, id);
            """
        )
    return path


def _log_event(
    conn: sqlite3.Connection,
    ticket_id: str,
    event_type: str,
    actor: str,
    detail: str = "",
    run_id: Optional[str] = None,
) -> None:
    conn.execute(
        """
        INSERT INTO events (ticket_id, run_id, event_type, actor, detail, created_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (ticket_id, run_id, event_type, actor, detail, utc_now_iso()),
    )


def add_ticket(
    ticket_id: str,
    title: str,
    command: str,
    workdir: str,
    owner: str = "dot",
    actor: str = "user",
    db_path: Optional[Path] = None,
) -> dict[str, Any]:
    init_db(db_path)
    now = utc_now_iso()
    workdir_resolved = str(Path(workdir).expanduser().resolve())
    with connect(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE;")
        try:
            existing = conn.execute("SELECT id, state FROM tickets WHERE id = ?", (ticket_id,)).fetchone()
            if existing:
                conn.execute("ROLLBACK;")
                raise ValueError(f"工单 {ticket_id} 已存在（当前状态: {existing['state']}），请使用新工单号或 decide --action rework")

            conn.execute(
                """
                INSERT INTO tickets (
                    id, title, command, workdir, owner, state,
                    active_run_id, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, 'APPROVED', NULL, ?, ?)
                """,
                (ticket_id, title, command, workdir_resolved, owner, now, now),
            )
            _log_event(
                conn,
                ticket_id=ticket_id,
                event_type="TICKET_APPROVED",
                actor=actor,
                detail=f"title={title} | owner={owner} | workdir={workdir_resolved}",
            )
            conn.execute("COMMIT;")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK;")
            raise
        row = conn.execute("SELECT * FROM tickets WHERE id = ?", (ticket_id,)).fetchone()
        return dict(row)


def claim_ticket(
    ticket_id: Optional[str] = None,
    runner_pid: Optional[int] = None,
    runner_create_time: Optional[str] = None,
    actor: str = "local-node",
    db_path: Optional[Path] = None,
) -> Optional[tuple[dict[str, Any], dict[str, Any]]]:
    """Atomically claim one APPROVED ticket. Prevents double-run across processes."""
    init_db(db_path)
    now = utc_now_iso()
    with connect(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE;")
        try:
            if ticket_id:
                row = conn.execute("SELECT * FROM tickets WHERE id = ?", (ticket_id,)).fetchone()
                if not row:
                    conn.execute("ROLLBACK;")
                    raise KeyError(f"找不到工单: {ticket_id}")
                if row["state"] != "APPROVED" or row["active_run_id"] is not None:
                    _log_event(
                        conn,
                        ticket_id=ticket_id,
                        event_type="DUPLICATE_CLAIM_BLOCKED",
                        actor=actor,
                        detail=f"blocked claim: state={row['state']} active_run_id={row['active_run_id']}",
                    )
                    conn.execute("COMMIT;")
                    return None
                target_id = row["id"]
            else:
                row = conn.execute(
                    """
                    SELECT * FROM tickets
                    WHERE state = 'APPROVED' AND active_run_id IS NULL
                    ORDER BY created_at ASC
                    LIMIT 1
                    """
                ).fetchone()
                if not row:
                    conn.execute("ROLLBACK;")
                    return None
                target_id = row["id"]

            attempt_row = conn.execute(
                "SELECT COALESCE(MAX(attempt), 0) AS max_attempt FROM runs WHERE ticket_id = ?",
                (target_id,),
            ).fetchone()
            attempt = int(attempt_row["max_attempt"]) + 1
            run_id = f"run-{attempt:03d}-{uuid.uuid4().hex[:6]}"

            cur = conn.execute(
                """
                UPDATE tickets
                SET state = 'RUNNING', active_run_id = ?, stuck_hint = NULL, updated_at = ?
                WHERE id = ? AND state = 'APPROVED' AND active_run_id IS NULL
                """,
                (run_id, now, target_id),
            )
            if cur.rowcount != 1:
                _log_event(
                    conn,
                    ticket_id=target_id,
                    event_type="DUPLICATE_CLAIM_BLOCKED",
                    actor=actor,
                    detail="concurrent claim race prevented by atomic lock",
                )
                conn.execute("COMMIT;")
                return None

            conn.execute(
                """
                INSERT INTO runs (
                    run_id, ticket_id, attempt, state,
                    runner_pid, runner_create_time, started_at, heartbeat_at
                ) VALUES (?, ?, ?, 'STARTING', ?, ?, ?, ?)
                """,
                (run_id, target_id, attempt, runner_pid, runner_create_time, now, now),
            )
            _log_event(
                conn,
                ticket_id=target_id,
                run_id=run_id,
                event_type="RUN_CLAIMED",
                actor=actor,
                detail=f"attempt={attempt} runner_pid={runner_pid}",
            )
            conn.execute("COMMIT;")

            ticket_row = conn.execute("SELECT * FROM tickets WHERE id = ?", (target_id,)).fetchone()
            run_row = conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
            return dict(ticket_row), dict(run_row)
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK;")
            raise


def mark_run_started(
    ticket_id: str,
    run_id: str,
    pid: int,
    proc_create_time: Optional[str],
    stdout_path: str,
    stderr_path: str,
    actor: str = "local-node",
    db_path: Optional[Path] = None,
) -> None:
    now = utc_now_iso()
    with connect(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE;")
        conn.execute(
            """
            UPDATE runs
            SET state = 'RUNNING', pid = ?, proc_create_time = ?,
                stdout_path = ?, stderr_path = ?, heartbeat_at = ?
            WHERE run_id = ?
            """,
            (pid, proc_create_time, stdout_path, stderr_path, now, run_id),
        )
        conn.execute("UPDATE tickets SET updated_at = ? WHERE id = ?", (now, ticket_id))
        _log_event(
            conn,
            ticket_id=ticket_id,
            run_id=run_id,
            event_type="PROCESS_STARTED",
            actor=actor,
            detail=f"pid={pid} create_time={proc_create_time}",
        )
        conn.execute("COMMIT;")


def update_run_heartbeat(run_id: str, db_path: Optional[Path] = None) -> None:
    now = utc_now_iso()
    with connect(db_path) as conn:
        conn.execute("UPDATE runs SET heartbeat_at = ? WHERE run_id = ?", (now, run_id))


def complete_run(
    ticket_id: str,
    run_id: str,
    exit_code: int,
    manifest_path: str,
    artifact_sha256: str,
    actor: str = "local-node",
    db_path: Optional[Path] = None,
) -> str:
    final_state = "COMPLETED" if exit_code == 0 else "FAILED"
    now = utc_now_iso()
    with connect(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE;")
        conn.execute(
            """
            UPDATE runs
            SET state = ?, exit_code = ?, finished_at = ?, heartbeat_at = ?,
                manifest_path = ?, artifact_sha256 = ?
            WHERE run_id = ?
            """,
            (final_state, exit_code, now, now, manifest_path, artifact_sha256, run_id),
        )
        conn.execute(
            """
            UPDATE tickets
            SET state = ?, active_run_id = NULL, updated_at = ?
            WHERE id = ? AND active_run_id = ?
            """,
            (final_state, now, ticket_id, run_id),
        )
        _log_event(
            conn,
            ticket_id=ticket_id,
            run_id=run_id,
            event_type="PROCESS_EXITED",
            actor=actor,
            detail=f"exit_code={exit_code} final_state={final_state} sha256={artifact_sha256[:12]}",
        )
        conn.execute("COMMIT;")
    return final_state


def reconcile_unexpected_exit(
    ticket_id: str,
    run_id: str,
    reason: str,
    actor: str = "reconciler",
    db_path: Optional[Path] = None,
) -> None:
    now = utc_now_iso()
    with connect(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE;")
        conn.execute(
            """
            UPDATE runs
            SET state = 'EXITED_UNEXPECTED', finished_at = ?
            WHERE run_id = ? AND state IN ('STARTING', 'RUNNING')
            """,
            (now, run_id),
        )
        conn.execute(
            """
            UPDATE tickets
            SET state = 'EXITED_UNEXPECTED', active_run_id = NULL,
                stuck_hint = ?, updated_at = ?
            WHERE id = ? AND active_run_id = ?
            """,
            (reason, now, ticket_id, run_id),
        )
        _log_event(
            conn,
            ticket_id=ticket_id,
            run_id=run_id,
            event_type="CRASH_RECONCILED",
            actor=actor,
            detail=reason,
        )
        conn.execute("COMMIT;")


def record_review(
    ticket_id: str,
    stage: str,
    anchor: str,
    summary: str = "",
    actor: str = "gemini",
    db_path: Optional[Path] = None,
) -> tuple[bool, str]:
    """Record Gemini review send/receive with idempotency check on anchor."""
    init_db(db_path)
    now = utc_now_iso()
    if stage not in ("sent", "received"):
        raise ValueError("stage 只能是 sent 或 received")

    with connect(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE;")
        row = conn.execute("SELECT * FROM tickets WHERE id = ?", (ticket_id,)).fetchone()
        if not row:
            conn.execute("ROLLBACK;")
            raise KeyError(f"找不到工单: {ticket_id}")
        if row["active_run_id"] is not None:
            conn.execute("ROLLBACK;")
            raise ValueError(f"工单 {ticket_id} 仍在运行中，不能记录评审状态")

        if stage == "sent":
            if row["review_anchor"] == anchor and row["state"] in (
                "REVIEW_SENT",
                "REVIEW_RECEIVED",
                "AWAITING_DECISION",
                "CLOSED",
            ):
                _log_event(
                    conn,
                    ticket_id=ticket_id,
                    event_type="REVIEW_DUPLICATE_PREVENTED",
                    actor=actor,
                    detail=f"anchor={anchor} already recorded in state={row['state']}",
                )
                conn.execute("COMMIT;")
                return False, f"幂等拦截：锚点 {anchor} 已发送过（当前状态 {row['state']}），避免重复发给 Gemini"

            conn.execute(
                """
                UPDATE tickets
                SET state = 'REVIEW_SENT', review_anchor = ?, stuck_hint = NULL, updated_at = ?
                WHERE id = ?
                """,
                (anchor, now, ticket_id),
            )
            _log_event(
                conn,
                ticket_id=ticket_id,
                event_type="REVIEW_SENT",
                actor=actor,
                detail=f"anchor={anchor}",
            )
            conn.execute("COMMIT;")
            return True, f"已记录送审锚点 {anchor}"

        # stage == "received"
        conn.execute(
            """
            UPDATE tickets
            SET state = 'AWAITING_DECISION', review_anchor = COALESCE(?, review_anchor),
                review_summary = ?, stuck_hint = NULL, updated_at = ?
            WHERE id = ?
            """,
            (anchor or None, summary, now, ticket_id),
        )
        _log_event(
            conn,
            ticket_id=ticket_id,
            event_type="REVIEW_RECEIVED",
            actor=actor,
            detail=f"anchor={anchor} summary={summary[:160]}",
        )
        conn.execute("COMMIT;")
        return True, "已收齐评审结果，工单进入 AWAITING_DECISION（待裁决）"


def record_decision(
    ticket_id: str,
    action: str,
    note: str = "",
    actor: str = "dot",
    db_path: Optional[Path] = None,
) -> str:
    """Record a decision: close, rework (re-approve), block (escalate to human), or await."""
    init_db(db_path)
    mapping = {
        "close": "CLOSED",
        "rework": "APPROVED",
        "block": "BLOCKED_HUMAN",
        "await": "AWAITING_DECISION",
    }
    if action not in mapping:
        raise ValueError(f"不支持的动作: {action}，可选: {', '.join(mapping)}")

    target_state = mapping[action]
    now = utc_now_iso()
    with connect(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE;")
        row = conn.execute("SELECT * FROM tickets WHERE id = ?", (ticket_id,)).fetchone()
        if not row:
            conn.execute("ROLLBACK;")
            raise KeyError(f"找不到工单: {ticket_id}")
        if row["active_run_id"] is not None:
            conn.execute("ROLLBACK;")
            raise ValueError(f"工单 {ticket_id} 仍有活动进程 ({row['active_run_id']})，请先等其退出或对账")

        stuck_hint = note if action == "block" else None
        conn.execute(
            """
            UPDATE tickets
            SET state = ?, decision_note = ?, stuck_hint = ?, updated_at = ?
            WHERE id = ?
            """,
            (target_state, note, stuck_hint, now, ticket_id),
        )
        _log_event(
            conn,
            ticket_id=ticket_id,
            event_type="DECISION_RECORDED",
            actor=actor,
            detail=f"action={action} -> {target_state} | note={note}",
        )
        conn.execute("COMMIT;")
    return target_state


def list_tickets(db_path: Optional[Path] = None) -> list[dict[str, Any]]:
    init_db(db_path)
    with connect(db_path) as conn:
        rows = conn.execute(
            """
            SELECT * FROM tickets
            ORDER BY
                CASE state
                    WHEN 'RUNNING' THEN 1
                    WHEN 'EXITED_UNEXPECTED' THEN 2
                    WHEN 'BLOCKED_HUMAN' THEN 3
                    WHEN 'FAILED' THEN 4
                    WHEN 'AWAITING_DECISION' THEN 5
                    WHEN 'REVIEW_SENT' THEN 6
                    WHEN 'COMPLETED' THEN 7
                    WHEN 'APPROVED' THEN 8
                    ELSE 9
                END,
                updated_at DESC
            """
        ).fetchall()
        return [dict(r) for r in rows]


def get_ticket_detail(ticket_id: str, db_path: Optional[Path] = None) -> Optional[dict[str, Any]]:
    init_db(db_path)
    with connect(db_path) as conn:
        t = conn.execute("SELECT * FROM tickets WHERE id = ?", (ticket_id,)).fetchone()
        if not t:
            return None
        runs = conn.execute(
            "SELECT * FROM runs WHERE ticket_id = ? ORDER BY attempt DESC",
            (ticket_id,),
        ).fetchall()
        events = conn.execute(
            "SELECT * FROM events WHERE ticket_id = ? ORDER BY id DESC LIMIT 30",
            (ticket_id,),
        ).fetchall()
        return {
            "ticket": dict(t),
            "runs": [dict(r) for r in runs],
            "events": [dict(e) for e in events],
        }


def get_latest_run(ticket_id: str, db_path: Optional[Path] = None) -> Optional[dict[str, Any]]:
    init_db(db_path)
    with connect(db_path) as conn:
        row = conn.execute(
            "SELECT * FROM runs WHERE ticket_id = ? ORDER BY attempt DESC LIMIT 1",
            (ticket_id,),
        ).fetchone()
        return dict(row) if row else None


def list_recent_events(limit: int = 8, db_path: Optional[Path] = None) -> list[dict[str, Any]]:
    init_db(db_path)
    with connect(db_path) as conn:
        rows = conn.execute(
            "SELECT * FROM events ORDER BY id DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]
