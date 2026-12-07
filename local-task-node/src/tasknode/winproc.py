"""Windows-native process fingerprinting and ANSI terminal helpers (stdlib only)."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import os
import sys
from typing import Optional

PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
STILL_ACTIVE = 259
ENABLE_VIRTUAL_TERMINAL_PROCESSING = 0x0004
STD_OUTPUT_HANDLE = -11


class FILETIME(ctypes.Structure):
    _fields_ = [
        ("dwLowDateTime", wintypes.DWORD),
        ("dwHighDateTime", wintypes.DWORD),
    ]


def _filetime_to_int(ft: FILETIME) -> int:
    return (int(ft.dwHighDateTime) << 32) | int(ft.dwLowDateTime)


def enable_ansi_colors() -> bool:
    """Enable ANSI escape sequences in Windows Console / PowerShell."""
    if os.name != "nt":
        return True
    try:
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.GetStdHandle(STD_OUTPUT_HANDLE)
        if handle in (0, -1):
            return False
        mode = wintypes.DWORD()
        if not kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            return False
        if not (mode.value & ENABLE_VIRTUAL_TERMINAL_PROCESSING):
            kernel32.SetConsoleMode(handle, mode.value | ENABLE_VIRTUAL_TERMINAL_PROCESSING)
        return True
    except Exception:
        return False


def get_process_create_time(pid: int) -> Optional[str]:
    """Return exact process creation timestamp string if PID is alive, else None.

    On Windows, uses OpenProcess + GetExitCodeProcess + GetProcessTimes so
    PID reuse after reboot/crash cannot fool liveness checks.
    """
    if not pid or pid <= 0:
        return None
    if os.name != "nt":
        try:
            os.kill(pid, 0)
            return f"posix-{pid}"
        except OSError:
            return None

    kernel32 = ctypes.windll.kernel32
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not handle:
        return None
    try:
        exit_code = wintypes.DWORD()
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
            return None
        if exit_code.value != STILL_ACTIVE:
            return None

        creation = FILETIME()
        exit_ft = FILETIME()
        kernel_ft = FILETIME()
        user_ft = FILETIME()
        if not kernel32.GetProcessTimes(
            handle,
            ctypes.byref(creation),
            ctypes.byref(exit_ft),
            ctypes.byref(kernel_ft),
            ctypes.byref(user_ft),
        ):
            return None
        return str(_filetime_to_int(creation))
    finally:
        kernel32.CloseHandle(handle)


def is_same_process_alive(pid: Optional[int], expected_create_time: Optional[str]) -> bool:
    """Return True only if the exact process (PID + creation time) is still running."""
    if not pid:
        return False
    actual = get_process_create_time(pid)
    if actual is None:
        return False
    if expected_create_time is None:
        return True
    return actual == expected_create_time


def current_process_fingerprint() -> tuple[int, Optional[str]]:
    pid = os.getpid()
    return pid, get_process_create_time(pid)


def configure_utf8_stdio() -> None:
    """Ensure stdout/stderr handle Chinese output cleanly on Windows."""
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass
