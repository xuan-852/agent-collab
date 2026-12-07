"""Configuration and guardrail defaults for the multi-agent collab hub."""
from __future__ import annotations

import os
import shutil
import tomllib
from dataclasses import dataclass, field
from pathlib import Path


DEFAULT_ROOT = Path(os.environ.get("AGENT_COLLAB_ROOT", Path.home() / ".agent-collab"))
DEFAULT_OPENCODE_CONFIG = Path.home() / ".config" / "opencode" / "opencode.json"
DEFAULT_MAIL_ENV = Path.home() / ".config" / "mcp-agent-mail" / "config.env"
DEFAULT_DOT_EVENTS_ENV = Path.home() / ".config" / "agent-collab" / "dot-events.env"


@dataclass(frozen=True)
class GuardrailDefaults:
    """Bounded safety and anti-runaway defaults."""

    max_turns: int = 8
    turn_timeout_seconds: int = 300
    stagnation_limit: int = 2
    summarize_every_n_messages: int = 2
    summarize_idle_seconds: int = 90
    max_context_messages: int = 12


def _discover_codex_exe() -> str | None:
    codex_cfg = Path.home() / ".codex" / "config.toml"
    if codex_cfg.exists():
        try:
            data = tomllib.loads(codex_cfg.read_text(encoding="utf-8"))
            env_map = data.get("mcp_servers", {}).get("node_repl", {}).get("env", {})
            bundled = env_map.get("CODEX_CLI_PATH")
            if bundled and Path(bundled).exists():
                return str(bundled)
        except Exception:
            pass
    return shutil.which("codex") or shutil.which("codex.cmd") or shutil.which("codex.ps1")


@dataclass
class CollabConfig:
    """Paths, endpoints, and adapter defaults for the collaboration hub."""

    root_dir: Path = DEFAULT_ROOT
    host: str = "127.0.0.1"
    port: int = 8780
    agent_mail_url: str = "http://127.0.0.1:8765/mcp/"
    agent_mail_env_path: Path = DEFAULT_MAIL_ENV
    dot_events_env_path: Path = DEFAULT_DOT_EVENTS_ENV
    opencode_config_path: Path = DEFAULT_OPENCODE_CONFIG
    summarizer_provider: str = os.environ.get("AGENT_COLLAB_SUMMARIZER_PROVIDER", "openai")
    summarizer_model: str = os.environ.get("AGENT_COLLAB_SUMMARIZER_MODEL", "deepseek-v4.1-flash")
    guardrails: GuardrailDefaults = field(default_factory=GuardrailDefaults)
    agy_exe: str | None = None
    codex_exe: str | None = None

    def __post_init__(self) -> None:
        self.root_dir = Path(self.root_dir)
        self.agent_mail_env_path = Path(self.agent_mail_env_path)
        self.dot_events_env_path = Path(self.dot_events_env_path)
        self.opencode_config_path = Path(self.opencode_config_path)
        if self.agy_exe is None:
            candidate = self.bin_dir / "agy.exe"
            self.agy_exe = str(candidate) if candidate.exists() else shutil.which("agy")
        if self.codex_exe is None:
            self.codex_exe = _discover_codex_exe()

    @property
    def bin_dir(self) -> Path:
        return self.root_dir / "bin"

    @property
    def rooms_dir(self) -> Path:
        return self.root_dir / "rooms"

    @property
    def worktrees_dir(self) -> Path:
        return self.root_dir / "worktrees"

    @property
    def logs_dir(self) -> Path:
        return self.root_dir / "logs"

    @property
    def mailbox_dir(self) -> Path:
        return self.root_dir / "mailbox"

    @property
    def dot_events_dir(self) -> Path:
        return self.dot_events_env_path.parent

    def ensure_dirs(self) -> None:
        for path in (
            self.root_dir,
            self.bin_dir,
            self.rooms_dir,
            self.worktrees_dir,
            self.logs_dir,
            self.mailbox_dir,
        ):
            path.mkdir(parents=True, exist_ok=True)


def load_bearer_token(env_path: Path) -> str | None:
    """Read HTTP_BEARER_TOKEN into memory only; never log or serialize it."""
    env_token = os.environ.get("HTTP_BEARER_TOKEN", "").strip()
    if env_token:
        return env_token
    if not env_path.exists():
        return None
    for raw_line in env_path.read_text(encoding="utf-8-sig").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        if key.strip() == "HTTP_BEARER_TOKEN":
            cleaned = value.strip().strip('"').strip("'")
            return cleaned or None
    return None
