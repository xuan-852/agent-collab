"""Shared E: drive git worktree manager, subtree-aware snapshots, diff inspector, and verifier."""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any


_GIT_NOISE_EXCLUDES = [
    ":(exclude)__pycache__",
    ":(exclude)**/__pycache__/**",
    ":(exclude)*.pyc",
    ":(exclude).pytest_cache",
    ":(exclude)**/.pytest_cache/**",
]


def _hidden_subprocess_kwargs() -> dict[str, Any]:
    if sys.platform != "win32":
        return {}
    si = subprocess.STARTUPINFO()
    si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    si.wShowWindow = subprocess.SW_HIDE
    return {"creationflags": subprocess.CREATE_NO_WINDOW, "startupinfo": si}


class WorktreeError(RuntimeError):
    """Raised when git worktree provisioning, diffing, or patch application fails."""


def _run_git(
    cwd: Path,
    args: list[str],
    *,
    input_bytes: bytes | None = None,
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[bytes]:
    env = None
    if extra_env:
        env = dict(os.environ)
        env.update(extra_env)
    return subprocess.run(
        ["git", "-C", str(cwd), *args],
        input=input_bytes,
        env=env,
        capture_output=True,
        check=False,
        **_hidden_subprocess_kwargs(),
    )


def _git_text(cwd: Path, args: list[str], *, extra_env: dict[str, str] | None = None) -> str:
    proc = _run_git(cwd, args, extra_env=extra_env)
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise WorktreeError(f"git {' '.join(args)} failed: {err}")
    return proc.stdout.decode("utf-8", errors="replace")


def resolve_git_context(workspace_path: Path) -> tuple[Path | None, str | None]:
    """Return (git_root, scope_rel) for any folder inside a git repo, or (None, None)."""
    target = Path(workspace_path).resolve()
    if not target.exists() or not target.is_dir():
        return None, None
    proc = _run_git(target, ["rev-parse", "--show-toplevel"])
    if proc.returncode != 0:
        return None, None
    top = Path(proc.stdout.decode("utf-8", errors="replace").strip()).resolve()
    if target == top:
        return top, None
    try:
        rel = target.relative_to(top).as_posix()
        return top, rel
    except ValueError:
        return top, None


def _scoped_pathspecs(scope_rel: str | None) -> list[str]:
    base = scope_rel if scope_rel else "."
    return [base, *_GIT_NOISE_EXCLUDES]


def capture_workspace_tree_snapshot(
    *,
    repo_root: Path,
    index_file: Path,
    scope_rel: str | None = None,
) -> str:
    """Capture a non-invasive tree SHA of repo_root (HEAD + WIP + untracked) via temp index."""
    repo_root = Path(repo_root)
    index_file = Path(index_file)
    if not (repo_root / ".git").exists():
        raise WorktreeError(f"{repo_root} is not a git repository root")

    index_file.parent.mkdir(parents=True, exist_ok=True)
    if index_file.exists():
        index_file.unlink()
    env = {"GIT_INDEX_FILE": str(index_file)}
    _run_git(repo_root, ["read-tree", "HEAD"], extra_env=env)
    _git_text(repo_root, ["add", "-A", "--", *_scoped_pathspecs(scope_rel)], extra_env=env)
    return _git_text(repo_root, ["write-tree"], extra_env=env).strip()


def get_tree_delta(
    *,
    repo_root: Path,
    baseline_tree: str,
    temp_index_file: Path,
    scope_rel: str | None = None,
    max_diff_chars: int = 20000,
) -> dict[str, Any]:
    """Compute exact diff between baseline_tree and current working tree without touching .git/index."""
    current_tree = capture_workspace_tree_snapshot(
        repo_root=repo_root,
        index_file=temp_index_file,
        scope_rel=scope_rel,
    )
    if current_tree == baseline_tree:
        return {"files": [], "stat": "", "diff": "", "truncated": False, "current_tree": current_tree}

    path_filter = ["--", scope_rel] if scope_rel else []
    stat_text = _git_text(repo_root, ["diff", "--stat", baseline_tree, current_tree, *path_filter]).strip()
    names_raw = _git_text(repo_root, ["diff", "--name-status", baseline_tree, current_tree, *path_filter]).strip()
    files = []
    for line in names_raw.splitlines():
        parts = line.split("\t", 1)
        if len(parts) == 2:
            files.append({"status": parts[0].strip(), "path": parts[1].strip()})
    diff_text = _git_text(repo_root, ["diff", baseline_tree, current_tree, *path_filter])
    truncated = len(diff_text) > max_diff_chars
    return {
        "files": files,
        "stat": stat_text,
        "diff": diff_text[:max_diff_chars],
        "truncated": truncated,
        "current_tree": current_tree,
    }


def rollback_tree_delta(
    *,
    repo_root: Path,
    baseline_tree: str,
    temp_index_file: Path,
    scope_rel: str | None = None,
) -> dict[str, Any]:
    """Revert only edits made after baseline_tree within scope_rel, preserving pre-existing WIP."""
    current_tree = capture_workspace_tree_snapshot(
        repo_root=repo_root,
        index_file=temp_index_file,
        scope_rel=scope_rel,
    )
    if current_tree == baseline_tree:
        return {"reverted": False, "reason": "当前工作区相对施工前基线无新增改动", "files": []}

    info = get_tree_delta(
        repo_root=repo_root,
        baseline_tree=baseline_tree,
        temp_index_file=temp_index_file,
        scope_rel=scope_rel,
        max_diff_chars=2000,
    )
    path_filter = ["--", scope_rel] if scope_rel else []
    patch_proc = _run_git(repo_root, ["diff", "--binary", baseline_tree, current_tree, *path_filter])
    if patch_proc.returncode != 0:
        err = patch_proc.stderr.decode("utf-8", errors="replace").strip()
        raise WorktreeError(f"生成回滚补丁失败: {err}")
    patch = patch_proc.stdout
    if not patch.strip():
        return {"reverted": False, "reason": "选定目录范围相对基线无改动", "files": []}

    check_proc = _run_git(repo_root, ["apply", "-R", "--check"], input_bytes=patch)
    if check_proc.returncode != 0:
        err = check_proc.stderr.decode("utf-8", errors="replace").strip()
        raise WorktreeError(f"回滚预检失败: {err}")
    apply_proc = _run_git(repo_root, ["apply", "-R"], input_bytes=patch)
    if apply_proc.returncode != 0:
        err = apply_proc.stderr.decode("utf-8", errors="replace").strip()
        raise WorktreeError(f"执行回滚失败: {err}")
    return {"reverted": True, "files": info["files"], "stat": info["stat"]}


def provision_room_workspace(
    *,
    repo_root: Path,
    worktrees_root: Path,
    room_id: str,
    sync_uncommitted: bool = True,
) -> tuple[Path, str]:
    """Create or reuse one shared room execution worktree and return (worktree_root, baseline_ref)."""
    repo_root = Path(repo_root)
    if not (repo_root / ".git").exists():
        raise WorktreeError(f"{repo_root} is not a git repository root")

    workspace_dir = Path(worktrees_root) / room_id / "workspace"
    if (workspace_dir / ".git").exists():
        head = _git_text(workspace_dir, ["rev-parse", "HEAD"]).strip()
        return workspace_dir, head

    workspace_dir.parent.mkdir(parents=True, exist_ok=True)
    branch = f"collab/{room_id}/exec"
    proc = _run_git(repo_root, ["worktree", "add", "-b", branch, str(workspace_dir), "HEAD"])
    if proc.returncode != 0:
        retry = _run_git(repo_root, ["worktree", "add", str(workspace_dir), branch])
        if retry.returncode != 0:
            detail = (retry.stderr or proc.stderr).decode("utf-8", errors="replace").strip()
            raise WorktreeError(f"git worktree add failed for workspace: {detail}")

    if sync_uncommitted:
        _snapshot_uncommitted_into_workspace(repo_root=repo_root, workspace_dir=workspace_dir)

    baseline_ref = _git_text(workspace_dir, ["rev-parse", "HEAD"]).strip()
    return workspace_dir, baseline_ref


def _snapshot_uncommitted_into_workspace(*, repo_root: Path, workspace_dir: Path) -> None:
    """Copy tracked WIP and untracked non-ignored files into the isolated workspace as a baseline commit."""
    diff_proc = _run_git(repo_root, ["diff", "HEAD", "--binary"])
    if diff_proc.returncode == 0 and diff_proc.stdout:
        apply_proc = _run_git(workspace_dir, ["apply", "--whitespace=nowarn"], input_bytes=diff_proc.stdout)
        if apply_proc.returncode != 0:
            err = apply_proc.stderr.decode("utf-8", errors="replace").strip()
            raise WorktreeError(f"同步主仓未提交修改到隔离区失败: {err}")

    untracked_raw = _git_text(repo_root, ["ls-files", "--others", "--exclude-standard", "-z"])
    for rel in untracked_raw.split("\0"):
        if not rel:
            continue
        src = repo_root / rel
        dst = workspace_dir / rel
        if src.is_file():
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)

    status = _git_text(workspace_dir, ["status", "--porcelain"]).strip()
    if status:
        _git_text(workspace_dir, ["add", "-A"])
        _git_text(
            workspace_dir,
            [
                "-c",
                "user.name=AgentCollab",
                "-c",
                "user.email=collab@local",
                "commit",
                "-m",
                "chore: snapshot main working tree before execution",
            ],
        )


def get_workspace_diff(
    *,
    workspace_dir: Path,
    baseline_ref: str,
    scope_rel: str | None = None,
    max_diff_chars: int = 20000,
) -> dict[str, Any]:
    """Inspect all changes (committed + working tree + untracked) relative to baseline_ref."""
    workspace_dir = Path(workspace_dir)
    if not (workspace_dir / ".git").exists():
        return {"files": [], "stat": "", "diff": "", "truncated": False}

    specs = _scoped_pathspecs(scope_rel)
    _run_git(workspace_dir, ["add", "-N", "--", *specs])
    stat_text = _git_text(workspace_dir, ["diff", "--stat", baseline_ref, "--", *specs]).strip()
    names_raw = _git_text(workspace_dir, ["diff", "--name-status", baseline_ref, "--", *specs]).strip()
    files = []
    for line in names_raw.splitlines():
        parts = line.split("\t", 1)
        if len(parts) == 2:
            files.append({"status": parts[0].strip(), "path": parts[1].strip()})
    diff_text = _git_text(workspace_dir, ["diff", baseline_ref, "--", *specs])
    truncated = len(diff_text) > max_diff_chars
    return {
        "files": files,
        "stat": stat_text,
        "diff": diff_text[:max_diff_chars],
        "truncated": truncated,
    }


def run_verify_command(*, workspace_dir: Path, command: str, timeout_seconds: int = 180) -> dict[str, Any]:
    """Execute a verification shell command inside workspace_dir and capture objective output."""
    cmd = command.strip()
    if not cmd:
        return {"command": "", "returncode": 0, "passed": True, "stdout": "", "stderr": "", "duration_seconds": 0.0}
    start = time.monotonic()
    env = dict(os.environ)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(workspace_dir),
            shell=True,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_seconds,
            check=False,
            **_hidden_subprocess_kwargs(),
        )
        elapsed = round(time.monotonic() - start, 2)
        return {
            "command": cmd,
            "returncode": proc.returncode,
            "passed": proc.returncode == 0,
            "stdout": (proc.stdout or "")[-6000:],
            "stderr": (proc.stderr or "")[-4000:],
            "duration_seconds": elapsed,
        }
    except subprocess.TimeoutExpired:
        return {
            "command": cmd,
            "returncode": -1,
            "passed": False,
            "stdout": "",
            "stderr": f"验证命令超时 (>{timeout_seconds}s)",
            "duration_seconds": float(timeout_seconds),
        }


def apply_workspace_changes_to_repo(
    *,
    workspace_dir: Path,
    baseline_ref: str,
    repo_root: Path,
    scope_rel: str | None = None,
) -> dict[str, Any]:
    """Safely check and apply workspace delta back onto repo_root working tree."""
    workspace_dir = Path(workspace_dir)
    repo_root = Path(repo_root)
    specs = _scoped_pathspecs(scope_rel)
    _run_git(workspace_dir, ["add", "-N", "--", *specs])
    patch_proc = _run_git(workspace_dir, ["diff", "--binary", baseline_ref, "--", *specs])
    if patch_proc.returncode != 0:
        err = patch_proc.stderr.decode("utf-8", errors="replace").strip()
        raise WorktreeError(f"生成补丁失败: {err}")
    patch = patch_proc.stdout
    if not patch.strip():
        return {"applied": False, "reason": "工作区没有相对基线的新增改动", "files": []}

    check_proc = _run_git(repo_root, ["apply", "--check"], input_bytes=patch)
    if check_proc.returncode != 0:
        err = check_proc.stderr.decode("utf-8", errors="replace").strip()
        raise WorktreeError(f"补丁冲突预检未通过（未改动主仓库）: {err}")

    apply_proc = _run_git(repo_root, ["apply"], input_bytes=patch)
    if apply_proc.returncode != 0:
        err = apply_proc.stderr.decode("utf-8", errors="replace").strip()
        raise WorktreeError(f"应用补丁失败: {err}")

    info = get_workspace_diff(
        workspace_dir=workspace_dir,
        baseline_ref=baseline_ref,
        scope_rel=scope_rel,
        max_diff_chars=2000,
    )
    return {"applied": True, "files": info["files"], "stat": info["stat"]}


def remove_agent_worktree(*, repo_root: Path, worktree_dir: Path, branch_name: str | None = None) -> None:
    """Remove an isolated worktree (and optional temp branch) without touching the main working tree."""
    worktree_dir = Path(worktree_dir)
    if worktree_dir.exists():
        _run_git(repo_root, ["worktree", "remove", "--force", str(worktree_dir)])
        _run_git(repo_root, ["worktree", "prune"])
    if branch_name:
        _run_git(repo_root, ["branch", "-D", branch_name])
