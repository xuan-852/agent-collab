"""Deterministic runner wrapper for executing approved tickets in isolated directories."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import subprocess
import time
from typing import Any, Optional

from . import db
from .config import get_runs_dir
from .winproc import current_process_fingerprint, get_process_create_time


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _capture_git_evidence(workdir: Path, run_dir: Path) -> dict[str, Any]:
    """If workdir is inside a git repo, record HEAD hash, status, and diff patch."""
    try:
        inside = subprocess.run(
            ["git", "rev-parse", "--is-inside-work-tree"],
            cwd=str(workdir),
            capture_output=True,
            text=True,
            timeout=5,
        )
        if inside.returncode != 0 or inside.stdout.strip() != "true":
            return {"is_git_repo": False}

        head = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=str(workdir),
            capture_output=True,
            text=True,
            timeout=5,
        ).stdout.strip()
        status = subprocess.run(
            ["git", "status", "--short"],
            cwd=str(workdir),
            capture_output=True,
            text=True,
            timeout=5,
        ).stdout.strip()
        diff = subprocess.run(
            ["git", "diff"],
            cwd=str(workdir),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
        ).stdout

        patch_path = None
        patch_sha = None
        if diff.strip():
            p = run_dir / "git_diff.patch"
            p.write_text(diff, encoding="utf-8")
            patch_path = str(p)
            patch_sha = _sha256_file(p)

        return {
            "is_git_repo": True,
            "head": head,
            "status_short": status.splitlines()[:50],
            "diff_patch_path": patch_path,
            "diff_patch_sha256": patch_sha,
        }
    except Exception as exc:
        return {"is_git_repo": False, "git_probe_error": str(exc)}


def run_claimed_ticket(
    ticket: dict[str, Any],
    run: dict[str, Any],
    db_path: Optional[Path] = None,
    heartbeat_interval: float = 5.0,
    on_state_change: Optional[Any] = None,
) -> dict[str, Any]:
    """Execute an already-claimed ticket, track real process fingerprint, and persist manifest."""
    ticket_id = ticket["id"]
    run_id = run["run_id"]
    workdir = Path(ticket["workdir"])
    workdir.mkdir(parents=True, exist_ok=True)

    run_dir = get_runs_dir() / ticket_id / run_id
    run_dir.mkdir(parents=True, exist_ok=True)

    stdout_path = run_dir / "stdout.log"
    stderr_path = run_dir / "stderr.log"
    heartbeat_path = run_dir / "heartbeat.txt"
    manifest_path = run_dir / "manifest.json"

    env = os.environ.copy()
    env["TASKNODE_TICKET_ID"] = ticket_id
    env["TASKNODE_RUN_ID"] = run_id
    env["PYTHONUTF8"] = "1"

    with stdout_path.open("wb") as out_f, stderr_path.open("wb") as err_f:
        proc = subprocess.Popen(
            ticket["command"],
            cwd=str(workdir),
            shell=True,
            stdout=out_f,
            stderr=err_f,
            env=env,
        )
        proc_ct = get_process_create_time(proc.pid)
        db.mark_run_started(
            ticket_id=ticket_id,
            run_id=run_id,
            pid=proc.pid,
            proc_create_time=proc_ct,
            stdout_path=str(stdout_path),
            stderr_path=str(stderr_path),
            db_path=db_path,
        )
        if on_state_change:
            on_state_change()

        last_hb = 0.0
        while True:
            rc = proc.poll()
            now_mono = time.monotonic()
            if now_mono - last_hb >= heartbeat_interval:
                ts = db.utc_now_iso()
                heartbeat_path.write_text(f"pid={proc.pid}\nts={ts}\n", encoding="utf-8")
                db.update_run_heartbeat(run_id, db_path=db_path)
                last_hb = now_mono
            if rc is not None:
                exit_code = int(rc)
                break
            time.sleep(0.5)

    git_info = _capture_git_evidence(workdir, run_dir)
    manifest = {
        "ticket_id": ticket_id,
        "run_id": run_id,
        "attempt": run["attempt"],
        "title": ticket["title"],
        "command": ticket["command"],
        "workdir": str(workdir),
        "pid": proc.pid,
        "proc_create_time": proc_ct,
        "exit_code": exit_code,
        "finished_at": db.utc_now_iso(),
        "artifacts": {
            "stdout_log": {
                "path": str(stdout_path),
                "bytes": stdout_path.stat().st_size,
                "sha256": _sha256_file(stdout_path),
            },
            "stderr_log": {
                "path": str(stderr_path),
                "bytes": stderr_path.stat().st_size,
                "sha256": _sha256_file(stderr_path),
            },
        },
        "git": git_info,
    }
    tmp_manifest = run_dir / "manifest.json.tmp"
    tmp_manifest.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp_manifest, manifest_path)
    manifest_sha = _sha256_file(manifest_path)

    final_state = db.complete_run(
        ticket_id=ticket_id,
        run_id=run_id,
        exit_code=exit_code,
        manifest_path=str(manifest_path),
        artifact_sha256=manifest_sha,
        db_path=db_path,
    )
    if on_state_change:
        on_state_change()

    return {
        "ticket_id": ticket_id,
        "run_id": run_id,
        "pid": proc.pid,
        "exit_code": exit_code,
        "final_state": final_state,
        "manifest_path": str(manifest_path),
        "artifact_sha256": manifest_sha,
    }


def claim_and_run_once(
    ticket_id: Optional[str] = None,
    db_path: Optional[Path] = None,
    on_state_change: Optional[Any] = None,
) -> Optional[dict[str, Any]]:
    runner_pid, runner_ct = current_process_fingerprint()
    claimed = db.claim_ticket(
        ticket_id=ticket_id,
        runner_pid=runner_pid,
        runner_create_time=runner_ct,
        db_path=db_path,
    )
    if not claimed:
        return None
    ticket, run = claimed
    return run_claimed_ticket(ticket, run, db_path=db_path, on_state_change=on_state_change)
