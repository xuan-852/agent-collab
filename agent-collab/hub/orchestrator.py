"""Peer-to-peer group chat orchestrator, turn queue, guardrails, and summarizer loop."""
from __future__ import annotations

import asyncio
import contextlib
import tomllib
import uuid
from pathlib import Path
from typing import Any, Awaitable, Callable

from .adapters import AdapterError, AdapterRegistry, AntigravityAdapter, CodexAdapter
from .config import CollabConfig, load_bearer_token
from .mail_bridge import AgentMailClient, AgentMailError
from .peer_exchange import PeerExchangeRuntime, now as exchange_now
from .protocol import (
    StagnationTracker,
    build_execution_prompt,
    build_turn_prompt,
    message_fingerprint,
    parse_handoff,
    strip_handoff_block,
)
from .room_store import PeerConfig, RoomRecord, RoomStore, slugify_room_id
from .summarizer import DeepSeekFlashSummarizer, RoomSummary
from .worktree_mgr import (
    WorktreeError,
    apply_workspace_changes_to_repo,
    capture_workspace_tree_snapshot,
    get_tree_delta,
    get_workspace_diff,
    provision_room_workspace,
    remove_agent_worktree,
    resolve_git_context,
    rollback_tree_delta,
    run_verify_command,
)


BroadcastFn = Callable[[dict[str, Any]], Awaitable[None]]


class CollabOrchestrator(PeerExchangeRuntime):
    """Coordinates equal peer nodes over a shared group room and E: persistence."""

    def __init__(
        self,
        config: CollabConfig,
        *,
        adapters: AdapterRegistry | None = None,
        mail_client: AgentMailClient | None = None,
        summarizer: DeepSeekFlashSummarizer | None = None,
        broadcaster: BroadcastFn | None = None,
    ) -> None:
        self.config = config
        self.config.ensure_dirs()
        self.store = RoomStore(self.config.rooms_dir)

        if adapters is None:
            adapters = AdapterRegistry(
                {
                    "codex": CodexAdapter(self.config.codex_exe),
                    "antigravity": AntigravityAdapter(self.config.agy_exe),
                }
            )
        self.adapters = adapters

        if mail_client is None:
            token = load_bearer_token(self.config.agent_mail_env_path)
            mail_client = AgentMailClient(self.config.agent_mail_url, bearer_token=token)
        self.mail = mail_client

        if summarizer is None:
            summarizer = DeepSeekFlashSummarizer(
                self.config.opencode_config_path,
                provider=self.config.summarizer_provider,
                model=self.config.summarizer_model,
            )
        self.summarizer = summarizer
        self._broadcaster = broadcaster
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._idle_task: asyncio.Task[None] | None = None
        self._summary_locks: dict[str, asyncio.Lock] = {}
        self._init_peer_exchange()
        self._recovered = False
        self._mail_tokens: dict[tuple[str, str], str] = {}

    def set_broadcaster(self, fn: BroadcastFn) -> None:
        self._broadcaster = fn

    async def start_background_watchers(self) -> None:
        if not self._recovered:
            self.store.acquire_owner()
            self.exchanges.recover()
            for room in self.store.list_rooms():
                if room.state == "running":
                    if room.active_speaker and room.active_speaker not in room.pending_queue:
                        room.pending_queue.insert(0, room.active_speaker)
                    room.active_speaker = None
                    room.state = "paused"
                    room.stop_reason = "Hub 已重启；旧回合可能留有部分产物，未自动重跑。请核查后继续。"
                    self.store.save_room(room)
            self._recovered = True
        if self._idle_task is None or self._idle_task.done():
            self._idle_task = asyncio.create_task(self._idle_summary_loop())
        if self._mail_watch_task is None or self._mail_watch_task.done():
            self._mail_watch_task = asyncio.create_task(self._watch_peer_mail())

    async def shutdown(self) -> None:
        if self._mail_watch_task and not self._mail_watch_task.done():
            self._mail_watch_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._mail_watch_task
        for _, event in self._node_cancellations.values():
            event.set()
        for room in self.store.list_rooms():
            await self.stop_peer_questions(room.room_id)
        if self._idle_task and not self._idle_task.done():
            self._idle_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._idle_task
        for task in list(self._tasks.values()):
            if not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
        if self._mail_futures:
            await asyncio.gather(*list(self._mail_futures), return_exceptions=True)
        self.store.release_owner()

    async def _emit(self, event_type: str, room_id: str, extra: dict[str, Any] | None = None) -> None:
        if self._broadcaster is None:
            return
        payload = {"type": event_type, "room_id": room_id}
        if extra:
            payload.update(extra)
        with contextlib.suppress(Exception):
            await self._broadcaster(payload)

    def _summary_lock(self, room_id: str) -> asyncio.Lock:
        if room_id not in self._summary_locks:
            self._summary_locks[room_id] = asyncio.Lock()
        return self._summary_locks[room_id]

    def list_rooms(self) -> list[dict[str, Any]]:
        return [r.to_dict() for r in self.store.list_rooms()]

    def get_room_detail(self, room_id: str) -> dict[str, Any]:
        room = self.store.load_room(room_id)
        messages = self.store.load_messages(room_id)
        summary = self.store.load_summary(room_id)
        latest_seq = int(messages[-1]["seq"]) if messages else 0
        unsummarized = max(0, latest_seq - int(summary.covered_message_seq or 0))
        return {
            "room": room.to_dict(),
            "messages": messages,
            "summary": summary.to_dict(),
            "unsummarized_count": unsummarized,
            "runtime_status": self.runtime_status(room),
            "summary_is_advisory": True,
        }

    def _sync_mail_setup(self, room: RoomRecord) -> None:
        try:
            self.mail.ensure_project(room.project_path)
            for peer in room.peers:
                registration = self.mail.register_agent(
                    project_key=room.project_path,
                    program=peer.program,
                    model=peer.model or peer.adapter,
                    name=peer.name,
                    task_description=f"Peer node in room {room.title} (#{room.topic})",
                )
                if registration.get("registration_token"):
                    self._mail_tokens[(room.project_path, peer.name)] = registration["registration_token"]
            registration = self.mail.register_agent(
                project_key=room.project_path,
                program="human-operator",
                model="human",
                name=room.human_agent_name,
                task_description="Human observer / interjection identity for collab rooms",
            )
            if registration.get("registration_token"):
                self._mail_tokens[(room.project_path, room.human_agent_name)] = registration["registration_token"]
        except AgentMailError:
            pass

    def _mirror_to_mail(
        self,
        room: RoomRecord,
        *,
        sender_name: str,
        recipients: list[str],
        subject: str,
        body_md: str,
        seq: int,
    ) -> int | None:
        if not recipients:
            return None
        payload = dict(project_key=room.project_path, sender_name=sender_name, to=recipients,
                       subject=subject[:78], body_md=body_md + f"\n\n<!-- collab-origin:{room.room_id}:seq:{seq} -->", thread_id=room.thread_id,
                       topic=room.topic, idempotency_key=f"{room.room_id}-seq-{seq}")
        self.exchanges.enqueue_mail(room.room_id, seq, payload)
        if not self.exchanges.claim_mail(room.room_id, seq):
            return None
        try:
            res = self.mail.send_message(
                **payload, sender_token=self._mail_tokens.get((room.project_path, sender_name)),
            )
            deliveries = res.get("deliveries") if isinstance(res, dict) else None
            if deliveries and isinstance(deliveries, list):
                payload = deliveries[0].get("payload") or {}
                mid = payload.get("id")
                self.exchanges.mail_result(room.room_id, seq, message_id=mid)
                return int(mid) if mid is not None else None
        except AgentMailError as exc:
            self.exchanges.mail_result(room.room_id, seq, error=str(exc))
            return None
        self.exchanges.mail_result(room.room_id, seq, error="No delivery id returned")
        return None

    async def _send_mail(self, room, **kwargs):
        """A cancelled coroutine must not orphan a thread still committing delivery state."""
        task = asyncio.create_task(asyncio.to_thread(self._mirror_to_mail, room, **kwargs))
        self._mail_futures.add(task)
        task.add_done_callback(self._mail_futures.discard)
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            with contextlib.suppress(Exception):
                await asyncio.shield(task)
            raise

    def inspect_workspace(self, path_str: str) -> dict[str, Any]:
        raw = (path_str or "").strip()
        if not raw:
            return {"exists": False, "is_dir": False, "resolved_path": "", "is_git": False, "git_root": None, "scope_rel": None}
        target = Path(raw).expanduser()
        if not target.exists() or not target.is_dir():
            return {"exists": target.exists(), "is_dir": False, "resolved_path": str(target), "is_git": False, "git_root": None, "scope_rel": None}
        resolved = target.resolve()
        git_root, scope_rel = resolve_git_context(resolved)
        return {
            "exists": True,
            "is_dir": True,
            "resolved_path": str(resolved),
            "is_git": git_root is not None,
            "git_root": str(git_root) if git_root else None,
            "scope_rel": scope_rel,
        }

    def list_known_workspaces(self) -> list[dict[str, Any]]:
        candidates: list[str] = []
        for room in self.store.list_rooms():
            if room.project_path:
                candidates.append(room.project_path)
        codex_cfg = Path.home() / ".codex" / "config.toml"
        if codex_cfg.exists():
            try:
                data = tomllib.loads(codex_cfg.read_text(encoding="utf-8"))
                for proj_path in (data.get("projects") or {}).keys():
                    candidates.append(str(proj_path))
            except Exception:
                pass
        seen: set[str] = set()
        results: list[dict[str, Any]] = []
        for c in candidates:
            info = self.inspect_workspace(c)
            if not info["is_dir"]:
                continue
            key = info["resolved_path"].lower()
            if key in seen:
                continue
            seen.add(key)
            results.append(info)
        return results

    async def create_room(
        self,
        *,
        title: str,
        topic: str,
        project_path: str,
        initial_prompt: str,
        mode: str = "readonly",
        max_turns: int | None = None,
        first_speaker: str = "BlueLake",
        start_now: bool = True,
        peer_exchange_enabled: bool = False,
    ) -> dict[str, Any]:
        raw_path = (project_path or "").strip()
        if not raw_path:
            raise AdapterError("请指定工作区目录")
        if type(peer_exchange_enabled) is not bool:
            raise AdapterError("peer_exchange_enabled must be boolean")
        ws_info = self.inspect_workspace(raw_path)
        if not ws_info["is_dir"]:
            raise AdapterError(f"工作区目录不存在或不是有效文件夹: {raw_path}")

        room_id = slugify_room_id(title)
        clean_topic = "".join(ch if ch.isalnum() or ch in "._-" else "-" for ch in topic.strip()) or "collab-room"
        if not clean_topic[0].isalnum():
            clean_topic = "r-" + clean_topic

        peers = [
            PeerConfig(name="BlueLake", adapter="codex", program="codex", model="codex-cli"),
            PeerConfig(name="GreenCastle", adapter="antigravity", program="antigravity", model="agy"),
        ]
        room = RoomRecord(
            room_id=room_id,
            title=title.strip() or "多节点群聊",
            topic=clean_topic[:60],
            thread_id=f"ROOM-{room_id}",
            project_path=ws_info["resolved_path"],
            initial_prompt=initial_prompt.strip(),
            mode="readonly",
            phase="discuss",
            state="idle",
            max_turns=max(1, int(max_turns or self.config.guardrails.max_turns)),
            peer_exchange_enabled=bool(peer_exchange_enabled),
            peer_mail_since=exchange_now() if peer_exchange_enabled else None,
            peers=peers,
        )
        self.store.save_room(room)
        self.store.save_summary(room.room_id, RoomSummary(model=self.config.summarizer_model))

        await asyncio.to_thread(self._sync_mail_setup, room)
        if room.initial_prompt:
            target = first_speaker if room.get_peer(first_speaker) else peers[0].name
            msg = self.store.append_message(
                room.room_id,
                sender=room.human_agent_name,
                role="human",
                intent="propose",
                body=room.initial_prompt,
                next_speaker=[target],
                claim_summary=room.initial_prompt[:80],
            )
            await self._send_mail(room,
                sender_name=room.human_agent_name,
                recipients=room.peer_names(),
                subject=f"[{room.title}] 议题发起",
                body_md=room.initial_prompt,
                seq=msg["seq"],
            )
            room.pending_queue = [target]
            self.store.save_room(room)

        await self._emit("room_created", room.room_id)
        if start_now and room.initial_prompt:
            await self.start_room(room.room_id)
        return self.get_room_detail(room.room_id)

    async def update_settings(
        self,
        room_id: str,
        *,
        mode: str | None = None,
        max_turns: int | None = None,
        peer_exchange_enabled: bool | None = None,
        peer_question_budget: int | None = None,
    ) -> dict[str, Any]:
        room = self.store.load_room(room_id)
        if peer_exchange_enabled is not None:
            if type(peer_exchange_enabled) is not bool:
                raise AdapterError("peer_exchange_enabled must be boolean")
            if peer_exchange_enabled and not room.peer_exchange_enabled:
                room.peer_mail_since = exchange_now()
            room.peer_exchange_enabled = peer_exchange_enabled
        if peer_question_budget is not None:
            if type(peer_question_budget) is not int or not 1 <= peer_question_budget <= 20:
                raise AdapterError("peer_question_budget must be 1..20")
            room.peer_question_budget = peer_question_budget
        if max_turns is not None:
            room.max_turns = max(room.turns_used + 1 if room.state == "budget_exhausted" else 1, int(max_turns))
            if room.state == "budget_exhausted" and room.turns_used < room.max_turns:
                room.state = "paused"
                room.stop_reason = None
        self.store.save_room(room)
        if peer_exchange_enabled is False:
            await self.stop_peer_questions(room_id)
        await self._emit("room_updated", room_id)
        return self.get_room_detail(room_id)

    async def start_room(self, room_id: str) -> dict[str, Any]:
        room = self.store.load_room(room_id)
        if not any(project == room.project_path for project, _ in self._mail_tokens):
            await asyncio.to_thread(self._sync_mail_setup, room)
        if room.turns_used >= room.max_turns:
            room.state = "budget_exhausted"
            room.stop_reason = f"已达到轮次上限 {room.max_turns}，如需继续请先调高上限"
            self.store.save_room(room)
            await self._emit("room_updated", room_id)
            return self.get_room_detail(room_id)

        if not room.pending_queue:
            msgs = self.store.load_messages(room_id)
            last_non_sys = next((m for m in reversed(msgs) if m.get("role") != "system"), None)
            queued = [
                str(p)
                for p in ((last_non_sys or {}).get("next_speaker") or [])
                if room.get_peer(str(p))
            ]
            if queued:
                room.pending_queue = queued
            elif (
                room.phase == "execute"
                and room.work_order
                and room.work_order.get("last_verify_result") is None
                and room.get_peer(room.builder)
            ):
                room.pending_queue = [room.builder]
            else:
                last_peer = next((m["sender"] for m in reversed(msgs) if room.get_peer(str(m.get("sender")))), None)
                others = [p for p in room.peer_names() if p != last_peer]
                room.pending_queue = [others[0] if others else room.peers[0].name]

        room.state = "running"
        room.stop_reason = None
        room.last_error = None
        room.stagnation_count = 0
        self.store.save_room(room)
        await self._emit("room_updated", room_id)

        existing = self._tasks.get(room_id)
        if existing is None or existing.done():
            self._tasks[room_id] = asyncio.create_task(self._run_room_loop(room_id))
        return self.get_room_detail(room_id)

    async def pause_room(self, room_id: str) -> dict[str, Any]:
        room = self.store.load_room(room_id)
        room.state = "paused"
        room.stop_reason = "暂停派发；当前回合完成后停止。如需中止当前进程，请使用停止。"
        self.store.save_room(room)
        await self._emit("room_updated", room_id)
        return self.get_room_detail(room_id)

    async def stop_room(self, room_id: str) -> dict[str, Any]:
        for owned_room, event in self._node_cancellations.values():
            if owned_room == room_id:
                event.set()
        room = self.store.load_room(room_id)
        room.state = "stopped"
        room.pending_queue = []
        room.active_speaker = None
        room.stop_reason = "人类手动停止"
        self.store.save_room(room)
        task = self._tasks.get(room_id)
        if task and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        await self.stop_peer_questions(room_id)
        await self.maybe_summarize(room_id, force=True)
        await self._emit("room_updated", room_id)
        return self.get_room_detail(room_id)

    async def interject(self, room_id: str, *, text: str, target: str = "auto") -> dict[str, Any]:
        room = self.store.load_room(room_id)
        clean_text = text.strip()
        if not clean_text:
            return self.get_room_detail(room_id)

        wake_targets: list[str]
        if target == "note":
            wake_targets = []
        elif room.get_peer(target):
            wake_targets = [target]
        else:
            wake_targets = room.peer_names()

        msg = self.store.append_message(
            room_id,
            sender=room.human_agent_name,
            role="human",
            intent="propose" if wake_targets else "handoff",
            body=clean_text,
            next_speaker=wake_targets,
            claim_summary=clean_text[:80],
        )
        await self._send_mail(room,
            sender_name=room.human_agent_name,
            recipients=room.peer_names(),
            subject=f"[{room.title}] 人类插话 #{msg['seq']}",
            body_md=clean_text,
            seq=msg["seq"],
        )

        if wake_targets:
            for peer_name in wake_targets:
                if peer_name not in room.pending_queue:
                    room.pending_queue.append(peer_name)
            room.stagnation_count = 0
            room.stop_reason = None
            if room.state in {"waiting_human", "paused", "stagnated", "idle", "converged"}:
                if room.turns_used < room.max_turns:
                    room.state = "running"
        self.store.save_room(room)
        await self._emit("message_appended", room_id)
        if wake_targets and room.state == "running":
            await self.start_room(room_id)
        else:
            await self.maybe_summarize(room_id, force=False)
        return self.get_room_detail(room_id)

    async def _run_room_loop(self, room_id: str) -> None:
        try:
            while True:
                room = self.store.load_room(room_id)
                if room.state != "running":
                    break
                if room.turns_used >= room.max_turns:
                    room.state = "budget_exhausted"
                    room.active_speaker = None
                    room.stop_reason = f"达到最大轮数上限 ({room.max_turns})"
                    self.store.save_room(room)
                    await self.maybe_summarize(room_id, force=True)
                    await self._emit("room_updated", room_id)
                    break
                if not room.pending_queue:
                    room.state = "waiting_human"
                    room.active_speaker = None
                    room.stop_reason = "当前队列为空，等待下一棒指令"
                    self.store.save_room(room)
                    await self.maybe_summarize(room_id, force=True)
                    await self._emit("room_updated", room_id)
                    break

                speaker_name = room.pending_queue.pop(0)
                peer = room.get_peer(speaker_name)
                if peer is None:
                    self.store.save_room(room)
                    continue

                room.active_speaker = peer.name
                self.store.save_room(room)
                await self._emit("turn_started", room_id, {"speaker": peer.name})

                messages = self.store.load_messages(room_id)
                summary = self.store.load_summary(room_id)
                is_exec = room.phase == "execute" and isinstance(room.work_order, dict)
                if is_exec:
                    assert room.work_order is not None
                    is_builder = peer.name == room.builder
                    turn_mode = "worktree" if is_builder else "readonly"
                    workdir = Path(str(room.work_order.get("workspace_dir") or room.project_path))
                    baseline_ref = str(room.work_order.get("baseline_ref") or "")
                    wmode = str(room.work_order.get("workspace_mode") or "direct_repo")
                    git_root_str = str(room.work_order.get("git_root") or "")
                    scope_rel = room.work_order.get("scope_rel")
                    if baseline_ref and git_root_str:
                        if wmode == "direct_repo":
                            snap_idx = self.store.room_dir(room_id) / "current.index"
                            diff_info = await asyncio.to_thread(
                                get_tree_delta,
                                repo_root=Path(git_root_str),
                                baseline_tree=baseline_ref,
                                temp_index_file=snap_idx,
                                scope_rel=scope_rel,
                            )
                        else:
                            wt_root = Path(str(room.work_order.get("worktree_root") or workdir))
                            diff_info = await asyncio.to_thread(
                                get_workspace_diff,
                                workspace_dir=wt_root,
                                baseline_ref=baseline_ref,
                                scope_rel=scope_rel,
                            )
                    else:
                        diff_info = None
                    prompt = build_execution_prompt(
                        room_title=room.title,
                        topic=room.topic,
                        recipient=peer.name,
                        role_in_exec="builder" if is_builder else "reviewer",
                        builder=room.builder,
                        reviewer=room.reviewer,
                        workspace_dir=str(workdir),
                        repo_root=room.project_path,
                        turn_number=room.turns_used + 1,
                        max_turns=room.max_turns,
                        work_order=room.work_order,
                        diff_info=diff_info,
                        recent_messages=messages[-self.config.guardrails.max_context_messages :],
                    )
                else:
                    turn_mode = room.mode
                    workdir = Path(
                        room.worktrees.get(peer.name, room.project_path)
                        if room.mode == "worktree"
                        else room.project_path
                    )
                    prompt = build_turn_prompt(
                        room_title=room.title,
                        topic=room.topic,
                        recipient=peer.name,
                        peers=room.peer_names(),
                        mode=room.mode,
                        workdir=str(workdir),
                        repo_root=room.project_path,
                        turn_number=room.turns_used + 1,
                        max_turns=room.max_turns,
                        summary_headline=summary.headline,
                        summary_markdown=summary.to_markdown() if summary.updated_at else None,
                        recent_messages=messages[-self.config.guardrails.max_context_messages :],
                    )
                log_file = self.config.logs_dir / room_id / f"turn_{room.turns_used + 1:02d}_{peer.name}.log"
                adapter = self.adapters.get(peer.adapter)

                try:
                    result = await self._run_node(
                        room, peer, kind="turn",
                        prompt=prompt,
                        workdir=workdir,
                        mode=turn_mode,
                        session_id=peer.session_id,
                        log_file=log_file,
                    )
                except AdapterError as exc:
                    room = self.store.load_room(room_id)
                    room.active_speaker = None
                    if exc.code == "cancelled":
                        if room.state == "running":
                            room.state = "paused"
                            room.stop_reason = "节点回合已取消；未自动重放，已有产物保留。"
                        self.store.save_room(room)
                        break
                    room.state = "error"
                    room.last_error = str(exc)
                    room.stop_reason = str(exc)
                    room.pending_queue = [peer.name, *[p for p in room.pending_queue if p != peer.name]]
                    room.turns_used += 1  # A failed invocation consumes the same bounded budget.
                    self.store.append_message(
                        room_id,
                        sender="System",
                        role="system",
                        intent="park_for_human",
                        body=f"节点 `{peer.name}` 执行异常 [{exc.code}]，已暂停；可能有部分产物，请核对后继续。原施工授权未因此撤销：{exc}",
                    )
                    self.store.save_room(room)
                    await self.maybe_summarize(room_id, force=True)
                    await self._emit("room_updated", room_id)
                    break

                # Reload room in case human clicked Pause/Stop or Interject mid-turn.
                room = self.store.load_room(room_id)
                refreshed_peer = room.get_peer(peer.name)
                if refreshed_peer and result.session_id:
                    refreshed_peer.session_id = result.session_id
                room.active_speaker = None
                room.turns_used += 1
                self.store.save_room(room)

                other_peers = [p for p in room.peer_names() if p != peer.name]
                fallback_next = (
                    room.reviewer if (is_exec and peer.name == room.builder) else
                    (room.builder if is_exec else (other_peers[0] if other_peers else None))
                )
                directive = parse_handoff(
                    result.text,
                    known_peers=room.peer_names(),
                    sender=peer.name,
                    fallback_peer=fallback_next,
                )
                clean_body = strip_handoff_block(result.text)
                msg = self.store.append_message(
                    room_id,
                    sender=peer.name,
                    role="peer",
                    intent=directive.intent,
                    body=clean_body,
                    next_speaker=directive.next_speaker,
                    claim_summary=directive.claim_summary,
                    new_evidence=directive.new_evidence,
                    session_id=result.session_id,
                    duration_seconds=result.duration_seconds,
                    log_path=result.log_path,
                )
                await self._send_mail(room,
                    sender_name=peer.name,
                    recipients=other_peers or [room.human_agent_name],
                    subject=f"[{room.title}] #{msg['seq']} {directive.intent}",
                    body_md=clean_body,
                    seq=msg["seq"],
                )
                room = self.store.load_room(room_id)  # Preserve human interjections during mail I/O.

                # Objective verification right after Builder finishes a turn in execute phase.
                if is_exec and peer.name == room.builder and directive.intent != "question" and isinstance(room.work_order, dict):
                    vcmd = str(room.work_order.get("verify_cmd") or "").strip()
                    if vcmd:
                        verify_task = asyncio.create_task(asyncio.to_thread(
                            run_verify_command,
                            workspace_dir=workdir,
                            command=vcmd,
                        ))
                        try:
                            v_res = await asyncio.shield(verify_task)
                        except asyncio.CancelledError:
                            await asyncio.shield(verify_task)  # Do not orphan tests when stopping a room.
                            raise
                        room = self.store.load_room(room_id)
                        room.work_order["last_verify_result"] = v_res
                        status_txt = "PASS" if v_res["passed"] else f"FAIL (rc={v_res['returncode']})"
                        v_msg = f"机械验收结果：**{status_txt}** · `{vcmd}` ({v_res['duration_seconds']}s)"
                        self.store.append_message(
                            room_id,
                            sender="System",
                            role="system",
                            intent="evidence",
                            body=v_msg,
                            claim_summary=v_msg,
                            new_evidence=True,
                        )

                tracker = StagnationTracker(
                    limit=self.config.guardrails.stagnation_limit,
                    recent_fingerprints=list(room.stagnation_fingerprints),
                    consecutive_no_evidence_or_missing=room.stagnation_count,
                )
                stagnated, stag_reason = tracker.record(directive, clean_body)
                room.stagnation_fingerprints = tracker.recent_fingerprints[-6:]
                room.stagnation_count = tracker.consecutive_no_evidence_or_missing

                if room.state != "running":
                    self.store.save_room(room)
                    await self.maybe_summarize(room_id, force=True)
                    await self._emit("message_appended", room_id)
                    break

                # A worker cannot self-approve; a question is allowed in either role.
                if directive.intent == "conclude":
                    verified = not (room.work_order or {}).get("verify_cmd") or bool(((room.work_order or {}).get("last_verify_result") or {}).get("passed"))
                    if is_exec and (peer.name != room.reviewer or not verified):
                        room.pending_queue = [room.reviewer if peer.name == room.builder else room.builder]
                        room.stop_reason = "待另一节点评审" if peer.name == room.builder else "机械验收未通过，退回施工"
                    elif is_exec:
                        room.phase = "review_ready"
                        room.state = "ready_to_merge"
                        room.stop_reason = directive.claim_summary or "评审已通过，待人类验收并合回主仓库"
                    else:
                        room.state = "converged"
                        room.stop_reason = directive.claim_summary or "双方节点已达成收敛结论"
                    if room.state != "running":
                        room.pending_queue = []
                elif directive.intent == "park_for_human" or directive.stops_loop:
                    room.state = "waiting_human"
                    room.pending_queue = []
                    room.stop_reason = directive.needs_human_reason or directive.claim_summary or "需要人类拍板"
                elif stagnated:
                    room.state = "stagnated"
                    room.pending_queue = []
                    room.stop_reason = stag_reason
                elif room.turns_used >= room.max_turns:
                    room.state = "budget_exhausted"
                    room.pending_queue = []
                    room.stop_reason = f"已达到最大轮数上限 ({room.max_turns})"
                else:
                    for nxt in directive.next_speaker:
                        if room.get_peer(nxt) and nxt not in room.pending_queue:
                            room.pending_queue.append(nxt)

                self.store.save_room(room)
                force_sum = room.state != "running"
                await self.maybe_summarize(room_id, force=force_sum)
                await self._emit("message_appended", room_id)
        except asyncio.CancelledError:
            room = self.store.load_room(room_id)
            room.active_speaker = None
            if room.state == "running":
                room.state = "paused"
            self.store.save_room(room)
            raise
        except Exception as exc:
            room = self.store.load_room(room_id)
            room.active_speaker = None
            room.state = "error"
            room.last_error = f"hub_error: {type(exc).__name__}: {exc}"
            room.stop_reason = room.last_error
            self.store.save_room(room)
            await self._emit("room_updated", room_id)

    async def maybe_summarize(self, room_id: str, *, force: bool = False) -> RoomSummary:
        lock = self._summary_lock(room_id)
        async with lock:
            room = self.store.load_room(room_id)
            messages = self.store.load_messages(room_id)
            current = self.store.load_summary(room_id)
            if not messages:
                return current
            latest_seq = int(messages[-1]["seq"])
            unsummarized = latest_seq - int(current.covered_message_seq or 0)
            if unsummarized <= 0 and not force:
                return current
            if not force and unsummarized < self.config.guardrails.summarize_every_n_messages:
                return current

            try:
                updated = await asyncio.to_thread(
                    self.summarizer.summarize,
                    room_title=room.title,
                    topic=room.topic,
                    room_state=room.state,
                    previous_summary=current,
                    messages=messages,
                )
            except Exception as exc:
                current.error = str(exc)
                self.store.save_summary(room_id, current)
                await self._emit("summary_updated", room_id)
                return current

            self.store.save_summary(room_id, updated)
            await self._emit("summary_updated", room_id)
            return updated

    async def approve_execute(
        self,
        room_id: str,
        *,
        goal: str,
        verify_cmd: str = "",
        allowed_paths: str = "",
        builder: str = "GreenCastle",
        reviewer: str = "BlueLake",
        workspace_mode: str = "direct_repo",
        sync_uncommitted: bool = True,
        extra_turns: int = 6,
    ) -> dict[str, Any]:
        active = self._tasks.get(room_id)
        if active and not active.done():
            await self.stop_room(room_id)  # Reap the old CLI before changing its permissions/workspace.
        room = self.store.load_room(room_id)
        if not room.get_peer(builder) or not room.get_peer(reviewer) or builder == reviewer:
            raise AdapterError("Builder 与 Reviewer 必须是群内两个不同的节点")

        target_dir = Path(room.project_path).resolve()
        if not target_dir.is_dir():
            raise AdapterError(f"工作区目录不存在: {target_dir}")
        git_root, scope_rel = resolve_git_context(target_dir)

        worktree_root: Path | None = None
        if workspace_mode == "direct_repo":
            for other in self.store.list_rooms():
                if (
                    other.room_id != room_id
                    and other.state == "running"
                    and other.phase == "execute"
                    and isinstance(other.work_order, dict)
                    and other.work_order.get("workspace_mode") == "direct_repo"
                    and (Path(other.project_path).resolve().is_relative_to(target_dir)
                         or target_dir.is_relative_to(Path(other.project_path).resolve()))
                ):
                    raise AdapterError(f"房间 `{other.title}` 正在该主工作区施工中，请先等待其结束或暂停")
            workspace_dir = target_dir
            if git_root is not None:
                baseline_idx = self.store.room_dir(room_id) / "baseline.index"
                baseline_ref = await asyncio.to_thread(
                    capture_workspace_tree_snapshot,
                    repo_root=git_root,
                    index_file=baseline_idx,
                    scope_rel=scope_rel,
                )
            else:
                baseline_ref = ""
        else:
            workspace_mode = "shared_worktree"
            if git_root is None:
                raise AdapterError("当前工作区不是 Git 仓库，无法创建隔离 Worktree；请使用“原工作区直接修改”。")
            try:
                worktree_root, baseline_ref = await asyncio.to_thread(
                    provision_room_workspace,
                    repo_root=git_root,
                    worktrees_root=self.config.worktrees_dir,
                    room_id=room_id,
                    sync_uncommitted=sync_uncommitted,
                )
            except WorktreeError as exc:
                raise AdapterError(str(exc)) from None
            workspace_dir = (worktree_root / scope_rel) if scope_rel else worktree_root

        for peer in room.peers:
            peer.session_id = None
            room.worktrees[peer.name] = str(workspace_dir)

        room.phase = "execute"
        room.mode = "worktree"
        room.builder = builder
        room.reviewer = reviewer
        room.max_turns = max(room.max_turns, room.turns_used + max(2, int(extra_turns)))
        room.work_order = {
            "goal": goal.strip(),
            "verify_cmd": verify_cmd.strip(),
            "allowed_paths": allowed_paths.strip(),
            "workspace_mode": workspace_mode,
            "workspace_dir": str(workspace_dir),
            "worktree_root": str(worktree_root) if worktree_root else "",
            "git_root": str(git_root) if git_root else "",
            "scope_rel": scope_rel,
            "baseline_ref": baseline_ref,
            "last_verify_result": None,
        }
        room.pending_queue = [builder]
        room.stagnation_count = 0
        room.stop_reason = None

        mode_label = (
            ("原工作区直改（已拍无侵扰基线快照）" if git_root else "原工作区直改（非 Git 目录）")
            if workspace_mode == "direct_repo"
            else "E 盘共享隔离 Worktree"
        )
        order_msg = (
            f"已批准转入施工验收阶段（{mode_label}）：\n"
            f"- Builder（修改）：`{builder}`\n"
            f"- Reviewer（只读评审）：`{reviewer}`\n"
            f"- 施工目录：`{workspace_dir}`\n"
            f"- 验收命令：`{verify_cmd.strip() or '无'}`\n"
            f"- 施工目标：{goal.strip()}"
        )
        msg = self.store.append_message(
            room_id,
            sender=room.human_agent_name,
            role="human",
            intent="propose",
            body=order_msg,
            next_speaker=[builder],
            claim_summary=f"批准 {builder} 施工、{reviewer} 评审",
        )
        await self._send_mail(room,
            sender_name=room.human_agent_name,
            recipients=room.peer_names(),
            subject=f"[{room.title}] 批准转执行 #{msg['seq']}",
            body_md=order_msg,
            seq=msg["seq"],
        )
        self.store.save_room(room)
        return await self.start_room(room_id)

    async def get_changes(self, room_id: str) -> dict[str, Any]:
        room = self.store.load_room(room_id)
        wo = room.work_order or {}
        baseline = str(wo.get("baseline_ref") or "")
        wmode = str(wo.get("workspace_mode") or "direct_repo")
        git_root_str = str(wo.get("git_root") or "")
        scope_rel = wo.get("scope_rel")
        if baseline and git_root_str:
            if wmode == "direct_repo":
                snap_idx = self.store.room_dir(room_id) / "current.index"
                diff_info = await asyncio.to_thread(
                    get_tree_delta,
                    repo_root=Path(git_root_str),
                    baseline_tree=baseline,
                    temp_index_file=snap_idx,
                    scope_rel=scope_rel,
                )
            else:
                wt_root = Path(str(wo.get("worktree_root") or wo.get("workspace_dir") or ""))
                diff_info = await asyncio.to_thread(
                    get_workspace_diff,
                    workspace_dir=wt_root,
                    baseline_ref=baseline,
                    scope_rel=scope_rel,
                )
        else:
            diff_info = {"files": [], "stat": "", "diff": "", "truncated": False}
        return {
            "phase": room.phase,
            "builder": room.builder,
            "reviewer": room.reviewer,
            "work_order": wo,
            "changes": diff_info,
        }

    async def run_manual_verify(self, room_id: str, verify_cmd: str | None = None) -> dict[str, Any]:
        room = self.store.load_room(room_id)
        wo = dict(room.work_order or {})
        cmd = (verify_cmd if verify_cmd is not None else str(wo.get("verify_cmd") or "")).strip()
        wdir = Path(str(wo.get("workspace_dir") or room.project_path))
        res = await asyncio.to_thread(run_verify_command, workspace_dir=wdir, command=cmd)
        wo["verify_cmd"] = cmd
        wo["last_verify_result"] = res
        room.work_order = wo
        self.store.save_room(room)
        await self._emit("room_updated", room_id)
        return await self.get_changes(room_id)

    async def accept_direct_changes(self, room_id: str) -> dict[str, Any]:
        room = self.store.load_room(room_id)
        if room.state != "ready_to_merge":
            raise AdapterError("须先由另一节点评审并完成验收，才能确认保留改动")
        wo = room.work_order or {}
        if wo.get("workspace_mode") != "direct_repo":
            return await self.apply_changes(room_id)
        info = await self.get_changes(room_id)
        room.phase = "discuss"
        room.mode = "readonly"
        room.state = "converged"
        room.stop_reason = "已在原工作区确认验收并保留改动"
        for peer in room.peers:
            peer.session_id = None
        self.store.append_message(
            room_id,
            sender="System",
            role="system",
            intent="conclude",
            body=f"人类已确认保留本轮原工作区改动：\n```text\n{info['changes'].get('stat') or '无新增 Git 改动记录'}\n```",
        )
        self.store.save_room(room)
        await self._emit("room_updated", room_id)
        return {"accepted": True, "files": info["changes"].get("files", [])}

    async def rollback_direct_changes(self, room_id: str) -> dict[str, Any]:
        task = self._tasks.get(room_id)
        if task and not task.done():
            await self.stop_room(room_id)
        room = self.store.load_room(room_id)
        wo = room.work_order or {}
        if wo.get("workspace_mode") != "direct_repo":
            return await self.discard_changes(room_id)
        baseline = str(wo.get("baseline_ref") or "")
        git_root_str = str(wo.get("git_root") or "")
        if not baseline or not git_root_str:
            raise AdapterError("当前工作区无 Git 基线快照，无法自动回滚")
        snap_idx = self.store.room_dir(room_id) / "current.index"
        try:
            res = await asyncio.to_thread(
                rollback_tree_delta,
                repo_root=Path(git_root_str),
                baseline_tree=baseline,
                temp_index_file=snap_idx,
                scope_rel=wo.get("scope_rel"),
            )
        except WorktreeError as exc:
            raise AdapterError(str(exc)) from None
        room.phase = "discuss"
        room.mode = "readonly"
        room.state = "paused"
        room.stop_reason = "已撤销本轮施工改动（保留施工前原有草稿）"
        for peer in room.peers:
            peer.session_id = None
        if res.get("reverted"):
            self.store.append_message(
                room_id,
                sender="System",
                role="system",
                intent="handoff",
                body=f"已精确回滚本轮施工改动（未触及施工前原有草稿）：\n```text\n{res.get('stat', '')}\n```",
            )
        self.store.save_room(room)
        await self._emit("room_updated", room_id)
        return res

    async def apply_changes(self, room_id: str) -> dict[str, Any]:
        room = self.store.load_room(room_id)
        if room.state != "ready_to_merge":
            raise AdapterError("须先由另一节点评审并完成验收，才能合回改动")
        wo = room.work_order or {}
        if wo.get("workspace_mode") == "direct_repo":
            return await self.accept_direct_changes(room_id)
        wt_root = Path(str(wo.get("worktree_root") or wo.get("workspace_dir") or ""))
        git_root = Path(str(wo.get("git_root") or room.project_path))
        baseline = str(wo.get("baseline_ref") or "")
        scope_rel = wo.get("scope_rel")
        if not wt_root.exists() or not baseline:
            raise AdapterError("未找到有效的隔离工作区或基线提交")
        try:
            res = await asyncio.to_thread(
                apply_workspace_changes_to_repo,
                workspace_dir=wt_root,
                baseline_ref=baseline,
                repo_root=git_root,
                scope_rel=scope_rel,
            )
        except WorktreeError as exc:
            raise AdapterError(str(exc)) from None

        if res.get("applied"):
            await asyncio.to_thread(
                remove_agent_worktree,
                repo_root=git_root,
                worktree_dir=wt_root,
                branch_name=f"collab/{room_id}/exec",
            )
            self.store.append_message(
                room_id,
                sender="System",
                role="system",
                intent="conclude",
                body=f"已将隔离工作区改动合回主仓库 `{git_root}`，并清理临时分支与 worktree：\n```text\n{res.get('stat', '')}\n```",
            )
            room.phase = "discuss"
            room.mode = "readonly"
            room.worktrees = {}
            room.state = "converged"
            room.stop_reason = "已验收并合回主仓库"
            self.store.save_room(room)
            await self._emit("room_updated", room_id)
        return res

    async def discard_changes(self, room_id: str) -> dict[str, Any]:
        task = self._tasks.get(room_id)
        if task and not task.done():
            await self.stop_room(room_id)
        room = self.store.load_room(room_id)
        wo = room.work_order or {}
        wt_root = Path(str(wo.get("worktree_root") or wo.get("workspace_dir") or ""))
        git_root = Path(str(wo.get("git_root") or room.project_path))
        if wo.get("workspace_mode") == "shared_worktree" and wt_root.exists():
            await asyncio.to_thread(
                remove_agent_worktree,
                repo_root=git_root,
                worktree_dir=wt_root,
                branch_name=f"collab/{room_id}/exec",
            )
        room.phase = "discuss"
        room.mode = "readonly"
        room.work_order = None
        room.worktrees = {}
        room.pending_queue = []
        if room.state in {"ready_to_merge", "running"}:
            room.state = "paused"
        room.stop_reason = "已丢弃本次隔离实验工作区，回到只读讨论态"
        for peer in room.peers:
            peer.session_id = None
        self.store.append_message(
            room_id,
            sender="System",
            role="system",
            intent="handoff",
            body="已清理隔离实验工作区，房间恢复为只读讨论模式。",
        )
        self.store.save_room(room)
        await self._emit("room_updated", room_id)
        return self.get_room_detail(room_id)

    def format_work_order_markdown(self, room_id: str) -> str:
        room = self.store.load_room(room_id)
        summary = self.store.load_summary(room_id)
        wo = room.work_order or {}
        goal = wo.get("goal") or "\n".join(f"- {x}" for x in summary.next_actions) or room.initial_prompt
        lines = [
            f"# 施工工单：{room.title}",
            f"- 仓库：`{room.project_path}`",
            f"- 默认分工：Builder=`{room.builder}`（改代码/跑测试），Reviewer=`{room.reviewer}`（审 Diff）",
            f"- 真实任务状态：{room.phase} / {room.state}；施工授权：{'已有' if room.work_order else '未授予'}",
            f"- 模型讨论摘要（可能滞后）：{summary.headline}",
            "",
            "## 已对齐共识",
            *([f"- {x}" for x in summary.consensus] or ["- 暂无"]),
            "",
            "## 施工目标与要求",
            str(goal),
        ]
        if summary.divergences:
            lines.extend(["", "## 仍需注意的分歧/边界", *[f"- {x}" for x in summary.divergences]])
        if wo.get("verify_cmd"):
            lines.extend(["", f"## 验收命令\n`{wo['verify_cmd']}`"])
        return "\n".join(lines)

    async def _idle_summary_loop(self) -> None:
        from datetime import datetime, timezone

        while True:
            await asyncio.sleep(15)
            for item in self.exchanges.pending_mail():
                if not self.exchanges.claim_mail(item["room"], item["seq"]):
                    continue
                try:
                    args = __import__("json").loads(item["payload"])
                    if (args["project_key"], args["sender_name"]) not in self._mail_tokens:
                        await asyncio.to_thread(self._sync_mail_setup, self.store.load_room(item["room"]))
                    args["sender_token"] = self._mail_tokens.get((args["project_key"], args["sender_name"]))
                    result = await asyncio.to_thread(self.mail.send_message, **args)
                    mid = ((result.get("deliveries") or [{}])[0].get("payload") or {}).get("id")
                    self.exchanges.mail_result(item["room"], item["seq"], message_id=mid,
                                               error=None if mid is not None else "No delivery id returned")
                except AgentMailError as exc:
                    self.exchanges.mail_result(item["room"], item["seq"], error=str(exc))
            for room in self.store.list_rooms():
                try:
                    messages = self.store.load_messages(room.room_id)
                    if not messages:
                        continue
                    summary = self.store.load_summary(room.room_id)
                    latest_seq = int(messages[-1]["seq"])
                    if latest_seq <= int(summary.covered_message_seq or 0):
                        continue
                    last_ts = messages[-1].get("created_at")
                    if not last_ts:
                        continue
                    age = (datetime.now(timezone.utc) - datetime.fromisoformat(last_ts)).total_seconds()
                    if age >= self.config.guardrails.summarize_idle_seconds:
                        await self.maybe_summarize(room.room_id, force=True)
                except Exception:
                    continue
