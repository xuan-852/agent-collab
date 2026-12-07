"""Subprocess adapters for Codex CLI and Antigravity (agy) CLI peer nodes."""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol


def _hidden_subprocess_kwargs() -> dict[str, Any]:
    """Prevent child CLI tools from flashing console/terminal windows on Windows."""
    if sys.platform != "win32":
        return {}
    si = subprocess.STARTUPINFO()
    si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    si.wShowWindow = subprocess.SW_HIDE
    return {"creationflags": subprocess.CREATE_NO_WINDOW, "startupinfo": si}


class AdapterError(RuntimeError):
    """Raised when a peer CLI turn fails."""

    def __init__(self, message: str, *, code: str = "adapter_error"):
        super().__init__(message)
        self.code = code


def _cpu_times():
    if sys.platform != "win32":
        return None
    import ctypes
    from ctypes.wintypes import FILETIME
    idle, kernel, user = FILETIME(), FILETIME(), FILETIME()
    if not ctypes.windll.kernel32.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user)):
        raise AdapterError("无法读取系统CPU保护计数", code="resource_probe_failed")
    return tuple((v.dwHighDateTime << 32) + v.dwLowDateTime for v in (idle, kernel, user))


class CpuGate:
    """Two consecutive >=65% whole-machine samples block/cancel model dispatch."""
    def __init__(self, initial):
        self.previous = initial
        self.high = 0

    def observe(self, current):
        if current is None or self.previous is None:
            self.previous = current
            return False
        idle = current[0] - self.previous[0]
        total = current[1] + current[2] - self.previous[1] - self.previous[2]
        self.previous = current
        cpu = 100 * max(0, total - idle) / total if total > 0 else 0
        self.high = self.high + 1 if cpu >= 65 else 0
        return self.high >= 2


def _execute(cmd, *, prompt, workdir, timeout, extra_env=None, cancel_event=None):
    """Cancel/timeout only our newly-created CLI process tree; never a named app."""
    inherited = {k: v for k, v in os.environ.items() if not k.startswith("COLLAB_PEER_")}
    kwargs = dict(cwd=str(workdir), text=True, encoding="utf-8", errors="replace",
                  env={**inherited, **(extra_env or {})}, **_hidden_subprocess_kwargs())
    if cancel_event is None:
        return subprocess.run(cmd, input=prompt, capture_output=True, timeout=timeout, check=False, **kwargs)
    if cancel_event.is_set():
        raise AdapterError("节点回合已取消，未派发进程", code="cancelled")
    gate = CpuGate(_cpu_times())
    for _ in range(2):
        time.sleep(.2)
        if gate.observe(_cpu_times()):
            raise AdapterError("整机CPU连续超过65%，本次未派发模型；不自动重试", code="resource_busy")
    if cancel_event.is_set():
        raise AdapterError("节点回合已取消，未派发进程", code="cancelled")
    if sys.platform != "win32":
        kwargs["start_new_session"] = True
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, **kwargs)
    deadline = time.monotonic() + timeout
    first = True
    last_sample = time.monotonic()
    try:
        while True:
            if cancel_event.is_set():
                raise AdapterError("节点回合已取消", code="cancelled")
            if time.monotonic() >= deadline:
                raise AdapterError(f"节点回合超时（>{timeout}s）", code="timeout")
            if time.monotonic() - last_sample >= 1:
                last_sample = time.monotonic()
                if gate.observe(_cpu_times()):
                    raise AdapterError("整机CPU连续超过65%，已中止本次自建模型进程树；不自动重试", code="resource_busy")
            try:
                stdout, stderr = proc.communicate(input=prompt if first else None, timeout=.25)
                return subprocess.CompletedProcess(cmd, proc.returncode, stdout, stderr)
            except subprocess.TimeoutExpired:
                first = False
    finally:
        if proc.poll() is None:
            if sys.platform == "win32":
                subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True,
                               timeout=10, check=False, **_hidden_subprocess_kwargs())
            else:
                os.killpg(proc.pid, signal.SIGKILL)
            proc.communicate(timeout=10)


@dataclass
class AdapterResult:
    text: str
    session_id: str | None
    duration_seconds: float
    usage: dict[str, Any] | None = None
    log_path: str | None = None


class NodeAdapter(Protocol):
    def run_turn(
        self,
        *,
        prompt: str,
        workdir: Path,
        mode: str,
        session_id: str | None,
        timeout_seconds: int,
        log_file: Path,
        extra_env: dict[str, str] | None = None,
        cancel_event: Any = None,
    ) -> AdapterResult:
        ...


def _wrap_command(exe: str, args: list[str]) -> list[str]:
    if exe.lower().endswith(".ps1"):
        return ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", exe, *args]
    return [exe, *args]


class CodexAdapter:
    """Invokes Codex non-interactively via `codex exec --json` and `codex exec resume`."""

    def __init__(self, codex_exe: str | None) -> None:
        self.codex_exe = codex_exe

    def run_turn(
        self,
        *,
        prompt: str,
        workdir: Path,
        mode: str,
        session_id: str | None,
        timeout_seconds: int,
        log_file: Path,
        extra_env: dict[str, str] | None = None,
        cancel_event: Any = None,
    ) -> AdapterResult:
        if not self.codex_exe:
            raise AdapterError("未找到 codex 可执行文件，请检查安装路径")

        sandbox_mode = "workspace-write" if mode == "worktree" else "read-only"
        if session_id:
            args = [
                "exec",
                "resume",
                session_id,
                "--json",
                "--skip-git-repo-check",
                "-c",
                f'sandbox_mode="{sandbox_mode}"',
                "-",
            ]
        else:
            args = [
                "exec",
                "--json",
                "--sandbox",
                sandbox_mode,
                "--skip-git-repo-check",
                "-C",
                str(workdir),
                "-",
            ]

        cmd = _wrap_command(self.codex_exe, args)
        start = time.monotonic()
        try:
            proc = _execute(cmd, prompt=prompt, workdir=workdir, timeout=timeout_seconds,
                            extra_env=extra_env, cancel_event=cancel_event)
        except subprocess.TimeoutExpired:
            raise AdapterError(f"Codex 回合超时（>{timeout_seconds}s）", code="timeout") from None

        elapsed = round(time.monotonic() - start, 2)
        log_file.parent.mkdir(parents=True, exist_ok=True)
        log_file.write_text(
            f"CMD: {cmd}\nRC: {proc.returncode}\n\n--- STDOUT ---\n{proc.stdout}\n\n--- STDERR ---\n{proc.stderr}\n",
            encoding="utf-8",
        )

        parsed_session, text, usage, err = self.parse_jsonl(proc.stdout)
        if err:
            raise AdapterError(f"Codex 执行失败: {err}")
        if proc.returncode != 0 and not text:
            stderr_tail = (proc.stderr or proc.stdout).strip()[-400:]
            raise AdapterError(f"Codex 返回非零退出码 {proc.returncode}: {stderr_tail}")
        if not text:
            raise AdapterError("Codex 未返回有效回复文本；可能有部分产物，未判定完成", code="empty_response")

        return AdapterResult(
            text=text,
            session_id=parsed_session or session_id,
            duration_seconds=elapsed,
            usage=usage,
            log_path=str(log_file),
        )

    @staticmethod
    def parse_jsonl(stdout: str) -> tuple[str | None, str, dict[str, Any] | None, str | None]:
        thread_id: str | None = None
        messages: list[str] = []
        usage: dict[str, Any] | None = None
        error_msg: str | None = None
        turn_failed = False

        for raw_line in stdout.splitlines():
            line = raw_line.strip()
            if not line.startswith("{"):
                continue
            try:
                event = json.loads(line)
            except ValueError:
                continue
            etype = event.get("type")
            if etype == "thread.started":
                thread_id = event.get("thread_id") or thread_id
            elif etype == "item.completed":
                item = event.get("item") or {}
                if item.get("type") == "agent_message" and item.get("text"):
                    messages.append(str(item["text"]))
                elif item.get("type") == "error" and item.get("message"):
                    error_msg = str(item["message"])
            elif etype == "turn.completed":
                usage = event.get("usage")
            elif etype == "turn.failed":
                turn_failed = True
                err_obj = event.get("error") or {}
                error_msg = str(err_obj.get("message") or event)
            elif etype == "error":
                error_msg = str(event.get("message") or event)

        joined = "\n\n".join(m.strip() for m in messages if m.strip())
        # Only treat error as fatal when no agent message was produced or turn failed.
        fatal_error = error_msg if turn_failed or not joined else None
        return thread_id, joined, usage, fatal_error


class AntigravityAdapter:
    """Invokes Antigravity CLI via `agy -p=... --output-format json --conversation <id>`."""

    def __init__(self, agy_exe: str | None) -> None:
        self.agy_exe = agy_exe

    def run_turn(
        self,
        *,
        prompt: str,
        workdir: Path,
        mode: str,
        session_id: str | None,
        timeout_seconds: int,
        log_file: Path,
        extra_env: dict[str, str] | None = None,
        cancel_event: Any = None,
    ) -> AdapterResult:
        if not self.agy_exe:
            raise AdapterError("未找到 agy.exe，请先安装 Antigravity CLI")

        log_file.parent.mkdir(parents=True, exist_ok=True)
        cli_prompt = prompt
        extra_dirs: list[str] = []
        if len(prompt) > 6000:
            prompt_file = log_file.with_suffix(".prompt.txt")
            prompt_file.write_text(prompt, encoding="utf-8")
            extra_dirs.extend(["--add-dir", str(prompt_file.parent)])
            cli_prompt = (
                f"请先完整读取文件 {prompt_file} 中的全部上下文与发言要求，"
                "然后严格按文件中的格式要求直接回复本轮意见；不要额外创建计划或等待人工点击。"
            )

        if mode == "worktree":
            mode_args = ["--mode", "accept-edits", "--dangerously-skip-permissions"]
        else:
            mode_args = ["--mode", "plan"]
        args = [
            f"--print={cli_prompt}",
            "--output-format",
            "json",
            *mode_args,
            "--sandbox",
            "--print-timeout",
            f"{max(30, timeout_seconds - 10)}s",
            *extra_dirs,
        ]
        if session_id:
            args.extend(["--conversation", session_id])

        cmd = _wrap_command(self.agy_exe, args)
        start = time.monotonic()
        try:
            proc = _execute(cmd, prompt=None, workdir=workdir, timeout=timeout_seconds,
                            extra_env=extra_env, cancel_event=cancel_event)
        except subprocess.TimeoutExpired:
            raise AdapterError(f"Antigravity CLI 回合超时（>{timeout_seconds}s）", code="timeout") from None

        elapsed = round(time.monotonic() - start, 2)
        log_file.write_text(
            f"RC: {proc.returncode}\n\n--- STDOUT ---\n{proc.stdout}\n\n--- STDERR ---\n{proc.stderr}\n",
            encoding="utf-8",
        )

        parsed = self.parse_json_output(proc.stdout)
        if parsed is None:
            detail = (proc.stderr or proc.stdout).strip()[-400:]
            raise AdapterError(f"Antigravity CLI 输出解析失败 (rc={proc.returncode}): {detail}")

        status = str(parsed.get("status", "")).upper()
        if proc.returncode != 0:
            raise AdapterError(f"Antigravity CLI 非零退出码 {proc.returncode}；部分产物需检查", code="process_error")
        if status and status != "SUCCESS":
            raise AdapterError(f"Antigravity CLI 状态异常 ({status}): {parsed}")
        response = str(parsed.get("response") or "").strip()
        if not response:
            denied = parsed.get("denied_actions")
            stderr_tail = (proc.stderr or "").strip()[-320:]
            extra = []
            if denied:
                extra.append(f"denied={denied}")
            if stderr_tail:
                extra.append(stderr_tail)
            suffix = f"（{' | '.join(extra)}）" if extra else ""
            code = "permission_denied" if denied else "empty_response"
            raise AdapterError(f"Antigravity CLI 未返回有效 response 文本{suffix}；可能有部分产物，未判定完成", code=code)

        return AdapterResult(
            text=response,
            session_id=parsed.get("conversation_id") or session_id,
            duration_seconds=float(parsed.get("duration_seconds") or elapsed),
            usage=parsed.get("usage"),
            log_path=str(log_file),
        )

    @staticmethod
    def parse_json_output(stdout: str) -> dict[str, Any] | None:
        for raw_line in reversed(stdout.splitlines()):
            line = raw_line.strip()
            if line.startswith("{") and line.endswith("}"):
                try:
                    obj = json.loads(line)
                    if isinstance(obj, dict):
                        return obj
                except ValueError:
                    continue
        try:
            obj = json.loads(stdout.strip())
            return obj if isinstance(obj, dict) else None
        except ValueError:
            return None


class AdapterRegistry:
    """Extensible registry mapping node adapter names to peer runners."""

    def __init__(self, adapters: dict[str, NodeAdapter] | None = None) -> None:
        self._adapters: dict[str, NodeAdapter] = dict(adapters or {})

    def register(self, name: str, adapter: NodeAdapter) -> None:
        self._adapters[name] = adapter

    def get(self, name: str) -> NodeAdapter:
        if name not in self._adapters:
            raise AdapterError(f"未知节点适配器: {name}")
        return self._adapters[name]
