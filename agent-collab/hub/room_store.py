"""Persistent E: drive storage for group chat rooms, message feeds, and summaries."""
from __future__ import annotations

import json
import re
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .summarizer import RoomSummary


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


def slugify_room_id(title: str) -> str:
    ascii_part = re.sub(r"[^a-zA-Z0-9]+", "-", title).strip("-").lower()
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    prefix = ascii_part[:24] if ascii_part else "room"
    return f"{prefix}-{stamp}"


@dataclass
class PeerConfig:
    name: str
    adapter: str  # "codex" | "antigravity"
    program: str
    model: str = ""
    session_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "adapter": self.adapter,
            "program": self.program,
            "model": self.model,
            "session_id": self.session_id,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "PeerConfig":
        return cls(
            name=str(data["name"]),
            adapter=str(data["adapter"]),
            program=str(data.get("program", data["adapter"])),
            model=str(data.get("model", "")),
            session_id=data.get("session_id"),
        )


@dataclass
class RoomRecord:
    room_id: str
    title: str
    topic: str
    thread_id: str
    project_path: str
    initial_prompt: str
    mode: str = "readonly"  # "readonly" | "worktree"
    phase: str = "discuss"  # "discuss" | "execute" | "review_ready"
    state: str = "idle"  # idle | running | paused | waiting_human | converged | ready_to_merge | budget_exhausted | stagnated | error | stopped
    max_turns: int = 8
    peer_exchange_enabled: bool = False
    peer_question_budget: int = 6
    peer_mail_since: str | None = None
    turns_used: int = 0
    active_speaker: str | None = None
    pending_queue: list[str] = field(default_factory=list)
    peers: list[PeerConfig] = field(default_factory=list)
    builder: str = "GreenCastle"
    reviewer: str = "BlueLake"
    work_order: dict[str, Any] | None = None
    human_agent_name: str = "SilverHarbor"
    worktrees: dict[str, str] = field(default_factory=dict)
    stagnation_fingerprints: list[str] = field(default_factory=list)
    stagnation_count: int = 0
    last_error: str | None = None
    stop_reason: str | None = None
    created_at: str = field(default_factory=_utc_now_iso)
    updated_at: str = field(default_factory=_utc_now_iso)

    def peer_names(self) -> list[str]:
        return [p.name for p in self.peers]

    def get_peer(self, name: str) -> PeerConfig | None:
        for p in self.peers:
            if p.name == name:
                return p
        return None

    def to_dict(self) -> dict[str, Any]:
        return {
            "room_id": self.room_id,
            "title": self.title,
            "topic": self.topic,
            "thread_id": self.thread_id,
            "project_path": self.project_path,
            "initial_prompt": self.initial_prompt,
            "mode": self.mode,
            "phase": self.phase,
            "state": self.state,
            "max_turns": self.max_turns,
            "peer_exchange_enabled": self.peer_exchange_enabled,
            "peer_question_budget": self.peer_question_budget,
            "peer_mail_since": self.peer_mail_since,
            "turns_used": self.turns_used,
            "active_speaker": self.active_speaker,
            "pending_queue": list(self.pending_queue),
            "peers": [p.to_dict() for p in self.peers],
            "builder": self.builder,
            "reviewer": self.reviewer,
            "work_order": dict(self.work_order) if self.work_order else None,
            "human_agent_name": self.human_agent_name,
            "worktrees": dict(self.worktrees),
            "stagnation_fingerprints": list(self.stagnation_fingerprints),
            "stagnation_count": self.stagnation_count,
            "last_error": self.last_error,
            "stop_reason": self.stop_reason,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "RoomRecord":
        return cls(
            room_id=str(data["room_id"]),
            title=str(data["title"]),
            topic=str(data["topic"]),
            thread_id=str(data["thread_id"]),
            project_path=str(data["project_path"]),
            initial_prompt=str(data.get("initial_prompt", "")),
            mode=str(data.get("mode", "readonly")),
            phase=str(data.get("phase", "discuss")),
            state=str(data.get("state", "idle")),
            max_turns=int(data.get("max_turns", 8)),
            peer_exchange_enabled=bool(data.get("peer_exchange_enabled", False)),
            peer_question_budget=int(data.get("peer_question_budget", 6)),
            peer_mail_since=data.get("peer_mail_since"),
            turns_used=int(data.get("turns_used", 0)),
            active_speaker=data.get("active_speaker"),
            pending_queue=list(data.get("pending_queue") or []),
            peers=[PeerConfig.from_dict(p) for p in (data.get("peers") or [])],
            builder=str(data.get("builder", "GreenCastle")),
            reviewer=str(data.get("reviewer", "BlueLake")),
            work_order=dict(data["work_order"]) if isinstance(data.get("work_order"), dict) else None,
            human_agent_name=str(data.get("human_agent_name", "SilverHarbor")),
            worktrees=dict(data.get("worktrees") or {}),
            stagnation_fingerprints=list(data.get("stagnation_fingerprints") or []),
            stagnation_count=int(data.get("stagnation_count") or 0),
            last_error=data.get("last_error"),
            stop_reason=data.get("stop_reason"),
            created_at=str(data.get("created_at") or _utc_now_iso()),
            updated_at=str(data.get("updated_at") or _utc_now_iso()),
        )


class RoomStore:
    """Manage persisted room files under the configured data directory."""

    def __init__(self, rooms_dir: Path) -> None:
        self.rooms_dir = Path(rooms_dir)
        self.rooms_dir.mkdir(parents=True, exist_ok=True)
        self._owner_file = None
        self._message_lock = threading.RLock()

    def acquire_owner(self) -> None:
        """One live Hub may mutate/recover this state root, even on different ports."""
        import os
        if self._owner_file is not None:
            return
        fh = (self.rooms_dir / ".hub-owner.lock").open("a+b")
        try:
            if os.name == "nt":
                import msvcrt
                if fh.seek(0, 2) == 0:
                    fh.write(b"0"); fh.flush()
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            fh.close()
            raise RuntimeError("Another Hub owns this rooms directory; refusing to recover live work") from None
        self._owner_file = fh

    def release_owner(self) -> None:
        if self._owner_file:
            self._owner_file.close()
            self._owner_file = None

    def room_dir(self, room_id: str) -> Path:
        if not isinstance(room_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,160}", room_id):
            raise ValueError("invalid room_id")
        return self.rooms_dir / room_id

    def save_room(self, room: RoomRecord) -> None:
        room.updated_at = _utc_now_iso()
        path = self.room_dir(room.room_id) / "room.json"
        _atomic_write_text(path, json.dumps(room.to_dict(), ensure_ascii=False, indent=2))

    def load_room(self, room_id: str) -> RoomRecord:
        path = self.room_dir(room_id) / "room.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        return RoomRecord.from_dict(data)

    def list_rooms(self) -> list[RoomRecord]:
        rooms: list[RoomRecord] = []
        if not self.rooms_dir.exists():
            return rooms
        for item in self.rooms_dir.iterdir():
            room_file = item / "room.json"
            if item.is_dir() and room_file.exists():
                try:
                    rooms.append(self.load_room(item.name))
                except (OSError, ValueError, KeyError):
                    continue
        rooms.sort(key=lambda r: r.updated_at, reverse=True)
        return rooms

    def load_messages(self, room_id: str) -> list[dict[str, Any]]:
        path = self.room_dir(room_id) / "messages.jsonl"
        if not path.exists():
            return []
        messages: list[dict[str, Any]] = []
        for line in path.read_text(encoding="utf-8").splitlines():
            s = line.strip()
            if not s:
                continue
            messages.append(json.loads(s))
        return messages

    def append_message(self, room_id: str, **kwargs) -> dict[str, Any]:
        with self._message_lock:
            return self._append_message(room_id, **kwargs)

    def _append_message(
        self,
        room_id: str,
        *,
        sender: str,
        role: str,
        intent: str,
        body: str,
        next_speaker: list[str] | None = None,
        claim_summary: str | None = None,
        new_evidence: bool = False,
        mail_id: int | None = None,
        session_id: str | None = None,
        duration_seconds: float | None = None,
        log_path: str | None = None,
    ) -> dict[str, Any]:
        existing = self.load_messages(room_id)
        seq = (int(existing[-1]["seq"]) + 1) if existing else 1
        entry = {
            "seq": seq,
            "created_at": _utc_now_iso(),
            "sender": sender,
            "role": role,
            "intent": intent,
            "next_speaker": list(next_speaker or []),
            "claim_summary": claim_summary or "",
            "new_evidence": bool(new_evidence),
            "body": body,
            "mail_id": mail_id,
            "session_id": session_id,
            "duration_seconds": duration_seconds,
            "log_path": log_path,
        }
        path = self.room_dir(room_id) / "messages.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
        return entry

    def load_summary(self, room_id: str) -> RoomSummary:
        path = self.room_dir(room_id) / "summary.json"
        if not path.exists():
            return RoomSummary()
        return RoomSummary.from_dict(json.loads(path.read_text(encoding="utf-8")))

    def save_summary(self, room_id: str, summary: RoomSummary) -> None:
        rdir = self.room_dir(room_id)
        _atomic_write_text(
            rdir / "summary.json",
            json.dumps(summary.to_dict(), ensure_ascii=False, indent=2),
        )
        _atomic_write_text(rdir / "summary.md", summary.to_markdown() + "\n")
