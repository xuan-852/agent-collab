"""Configuration and path helpers for Local Task Node."""

from __future__ import annotations

import os
from pathlib import Path


def get_home_dir() -> Path:
    """Return the root data directory for the local ledger, logs, and STATUS.md."""
    override = os.environ.get("TASKNODE_HOME")
    if override:
        path = Path(override).expanduser().resolve()
    else:
        path = Path.home() / ".local-task-node"
    path.mkdir(parents=True, exist_ok=True)
    return path


def get_db_path() -> Path:
    return get_home_dir() / "ledger.db"


def get_runs_dir() -> Path:
    path = get_home_dir() / "runs"
    path.mkdir(parents=True, exist_ok=True)
    return path


def get_status_md_path() -> Path:
    return get_home_dir() / "STATUS.md"
