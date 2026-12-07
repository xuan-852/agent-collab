"""Lightweight integration with local workflow bridges.

- Gemini Web Bridge (default http://127.0.0.1:17890)
- MCP Agent Mail (default 127.0.0.1:8765)

All probes use short timeouts and never raise, so the local task ledger stays rock-solid
even when external bridges or browser extensions are offline.
"""

from __future__ import annotations

import json
import os
import socket
from typing import Any
from urllib import error as urlerror
from urllib import request as urlrequest

GEMINI_BRIDGE_PORT = int(os.environ.get("GEMINI_BRIDGE_PORT", "17890"))
AGENT_MAIL_PORT = int(os.environ.get("AGENT_MAIL_PORT", "8765"))


def probe_gemini_bridge(timeout: float = 0.8) -> dict[str, Any]:
    url = f"http://127.0.0.1:{GEMINI_BRIDGE_PORT}/health"
    try:
        with urlrequest.urlopen(url, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
            ext_ok = bool(data.get("extensionConnected"))
            return {
                "server_up": True,
                "extension_connected": ext_ok,
                "clients": int(data.get("clients", 0)),
                "uptime_sec": int(data.get("uptimeSec", 0)),
                "label": "在线(扩展已连)" if ext_ok else "服务在线(扩展未连!)",
                "severity": "ok" if ext_ok else "warn",
            }
    except Exception:
        return {
            "server_up": False,
            "extension_connected": False,
            "clients": 0,
            "uptime_sec": 0,
            "label": "未启动",
            "severity": "err",
        }


def probe_agent_mail(timeout: float = 0.5) -> dict[str, Any]:
    try:
        with socket.create_connection(("127.0.0.1", AGENT_MAIL_PORT), timeout=timeout):
            return {"server_up": True, "label": "在线", "severity": "ok"}
    except OSError:
        return {"server_up": False, "label": "未启动", "severity": "err"}


def probe_all_bridges() -> dict[str, Any]:
    return {
        "gemini_bridge": probe_gemini_bridge(),
        "agent_mail": probe_agent_mail(),
    }


def pull_latest_gemini_reply(tab_url: str = "", timeout_seconds: int = 20) -> dict[str, Any]:
    """Call Gemini Web Bridge POST /api/latest to recover a reply without resending."""
    url = f"http://127.0.0.1:{GEMINI_BRIDGE_PORT}/api/latest"
    payload = json.dumps({"tab_url": tab_url, "timeout_seconds": timeout_seconds}).encode("utf-8")
    req = urlrequest.Request(
        url,
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urlrequest.urlopen(req, timeout=timeout_seconds + 5) as resp:
            return json.loads(resp.read().decode("utf-8", errors="replace"))
    except urlerror.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Gemini Bridge HTTP {exc.code}: {body}") from exc
    except Exception as exc:
        raise RuntimeError(f"无法连接 Gemini Web Bridge (127.0.0.1:{GEMINI_BRIDGE_PORT}): {exc}") from exc
