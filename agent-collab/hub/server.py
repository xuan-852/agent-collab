"""aiohttp Web Spectator Console + REST/WebSocket hub server."""
from __future__ import annotations

import argparse
import asyncio
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

from aiohttp import WSMsgType, web

from .adapters import AdapterError, _hidden_subprocess_kwargs
from .config import CollabConfig
from .orchestrator import CollabOrchestrator
from .peer_exchange import ExchangeError


WEB_INDEX = Path(__file__).resolve().parent / "web" / "index.html"


def create_app(orchestrator: CollabOrchestrator) -> web.Application:
    @web.middleware
    async def peer_scope(request, handler):
        scoped_path = re.fullmatch(r"/api/rooms/[A-Za-z0-9_-]+/peer-questions(?:/[A-Za-z0-9_-]+)?", request.path)
        if request.headers.get("Authorization", "").startswith("Bearer ") and not scoped_path:
            return web.json_response({"code": "peer_capability_scope", "error": "Peer capabilities cannot operate human controls"}, status=403)
        return await handler(request)

    app = web.Application(middlewares=[peer_scope])
    sockets: set[web.WebSocketResponse] = set()

    async def broadcast(payload: dict[str, Any]) -> None:
        dead: list[web.WebSocketResponse] = []
        text = json.dumps(payload, ensure_ascii=False)
        for ws in list(sockets):
            try:
                await ws.send_str(text)
            except Exception:
                dead.append(ws)
        for ws in dead:
            sockets.discard(ws)

    orchestrator.set_broadcaster(broadcast)

    async def on_startup(_app: web.Application) -> None:
        await orchestrator.start_background_watchers()

    async def on_cleanup(_app: web.Application) -> None:
        for ws in list(sockets):
            await ws.close()
        await orchestrator.shutdown()

    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)

    async def index(_request: web.Request) -> web.FileResponse:
        return web.FileResponse(WEB_INDEX)

    async def health(_request):
        return web.json_response({"ok": True, "version": "peer-exchange-v1"})

    async def ws_handler(request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        sockets.add(ws)
        try:
            async for msg in ws:
                if msg.type == WSMsgType.ERROR:
                    break
        finally:
            sockets.discard(ws)
        return ws

    async def list_rooms(_request: web.Request) -> web.Response:
        return web.json_response({"rooms": orchestrator.list_rooms()})

    async def create_room(request: web.Request) -> web.Response:
        data = await request.json()
        try:
            detail = await orchestrator.create_room(
                title=str(data.get("title") or "群聊房间"),
                topic=str(data.get("topic") or "collab-discussion"),
                project_path=str(data.get("project_path") or ""),
                initial_prompt=str(data.get("initial_prompt") or ""),
                mode=str(data.get("mode") or "readonly"),
                max_turns=data.get("max_turns"),
                first_speaker=str(data.get("first_speaker") or "BlueLake"),
                start_now=bool(data.get("start_now", True)),
                peer_exchange_enabled=data.get("peer_exchange_enabled", False),
            )
            return web.json_response(detail, status=201)
        except AdapterError as exc:
            return web.json_response({"error": str(exc)}, status=400)

    async def get_room(request: web.Request) -> web.Response:
        room_id = request.match_info["room_id"]
        try:
            return web.json_response(orchestrator.get_room_detail(room_id))
        except FileNotFoundError:
            return web.json_response({"error": "room not found"}, status=404)

    async def start_room(request: web.Request) -> web.Response:
        try:
            return web.json_response(await orchestrator.start_room(request.match_info["room_id"]))
        except FileNotFoundError:
            return web.json_response({"error": "room not found"}, status=404)

    async def pause_room(request: web.Request) -> web.Response:
        try:
            return web.json_response(await orchestrator.pause_room(request.match_info["room_id"]))
        except FileNotFoundError:
            return web.json_response({"error": "room not found"}, status=404)

    async def stop_room(request: web.Request) -> web.Response:
        try:
            return web.json_response(await orchestrator.stop_room(request.match_info["room_id"]))
        except FileNotFoundError:
            return web.json_response({"error": "room not found"}, status=404)

    async def summarize_room(request: web.Request) -> web.Response:
        room_id = request.match_info["room_id"]
        try:
            await orchestrator.maybe_summarize(room_id, force=True)
            return web.json_response(orchestrator.get_room_detail(room_id))
        except FileNotFoundError:
            return web.json_response({"error": "room not found"}, status=404)

    async def interject(request: web.Request) -> web.Response:
        data = await request.json()
        try:
            detail = await orchestrator.interject(
                request.match_info["room_id"],
                text=str(data.get("text") or ""),
                target=str(data.get("target") or "auto"),
            )
            return web.json_response(detail)
        except FileNotFoundError:
            return web.json_response({"error": "room not found"}, status=404)

    async def update_settings(request: web.Request) -> web.Response:
        data = await request.json()
        try:
            detail = await orchestrator.update_settings(
                request.match_info["room_id"],
                mode=data.get("mode"),
                max_turns=data.get("max_turns"),
                peer_exchange_enabled=data.get("peer_exchange_enabled"),
                peer_question_budget=data.get("peer_question_budget"),
            )
            return web.json_response(detail)
        except FileNotFoundError:
            return web.json_response({"error": "room not found"}, status=404)
        except AdapterError as exc:
            return web.json_response({"error": str(exc)}, status=400)

    async def execute_room(request: web.Request) -> web.Response:
        data = await request.json()
        try:
            detail = await orchestrator.approve_execute(
                request.match_info["room_id"],
                goal=str(data.get("goal") or ""),
                verify_cmd=str(data.get("verify_cmd") or ""),
                allowed_paths=str(data.get("allowed_paths") or ""),
                builder=str(data.get("builder") or "GreenCastle"),
                reviewer=str(data.get("reviewer") or "BlueLake"),
                workspace_mode=str(data.get("workspace_mode") or "direct_repo"),
                sync_uncommitted=bool(data.get("sync_uncommitted", True)),
                extra_turns=int(data.get("extra_turns") or 6),
            )
            return web.json_response(detail)
        except FileNotFoundError:
            return web.json_response({"error": "room not found"}, status=404)
        except AdapterError as exc:
            return web.json_response({"error": str(exc)}, status=400)

    async def peer_question(request: web.Request) -> web.Response:
        # A CLI receives only a short-lived room/peer/run capability, never human control.
        token = request.headers.get("Authorization", "").removeprefix("Bearer ")
        try:
            room_id = request.match_info["room_id"]
            if request.method == "POST":
                record = await orchestrator.submit_peer_question(token, room_id, await request.json())
            else:
                record = orchestrator.get_peer_question(token, room_id, request.match_info["request_id"])
            return web.json_response(record)
        except PermissionError as exc:
            return web.json_response({"code": "capability_denied", "error": str(exc)}, status=403)
        except (KeyError, FileNotFoundError):
            return web.json_response({"code": "not_found"}, status=404)
        except (ExchangeError, ValueError) as exc:
            return web.json_response({"code": "peer_question_rejected", "error": str(exc)}, status=409)

    async def room_changes(request: web.Request) -> web.Response:
        try:
            return web.json_response(await orchestrator.get_changes(request.match_info["room_id"]))
        except FileNotFoundError:
            return web.json_response({"error": "room not found"}, status=404)

    async def verify_room(request: web.Request) -> web.Response:
        try:
            data = await request.json()
        except Exception:
            data = {}
        try:
            cmd = data.get("verify_cmd") if isinstance(data, dict) else None
            return web.json_response(await orchestrator.run_manual_verify(request.match_info["room_id"], verify_cmd=cmd))
        except FileNotFoundError:
            return web.json_response({"error": "room not found"}, status=404)

    async def apply_room(request: web.Request) -> web.Response:
        try:
            return web.json_response(await orchestrator.apply_changes(request.match_info["room_id"]))
        except FileNotFoundError:
            return web.json_response({"error": "room not found"}, status=404)
        except AdapterError as exc:
            return web.json_response({"error": str(exc)}, status=400)

    async def discard_room(request: web.Request) -> web.Response:
        try:
            room = orchestrator.store.load_room(request.match_info["room_id"])
            wo = room.work_order or {}
            if wo.get("workspace_mode") == "direct_repo":
                return web.json_response(await orchestrator.rollback_direct_changes(request.match_info["room_id"]))
            return web.json_response(await orchestrator.discard_changes(request.match_info["room_id"]))
        except FileNotFoundError:
            return web.json_response({"error": "room not found"}, status=404)
        except AdapterError as exc:
            return web.json_response({"error": str(exc)}, status=400)

    async def work_order_text(request: web.Request) -> web.Response:
        try:
            md = orchestrator.format_work_order_markdown(request.match_info["room_id"])
            return web.json_response({"markdown": md})
        except FileNotFoundError:
            return web.json_response({"error": "room not found"}, status=404)

    async def list_workspaces(_request: web.Request) -> web.Response:
        return web.json_response({"workspaces": orchestrator.list_known_workspaces()})

    async def check_workspace(request: web.Request) -> web.Response:
        path = request.query.get("path", "")
        return web.json_response(orchestrator.inspect_workspace(path))

    async def pick_folder(request: web.Request) -> web.Response:
        try:
            data = await request.json()
        except Exception:
            data = {}
        initial = str(data.get("initial_dir") or "").strip() if isinstance(data, dict) else ""
        if initial and not Path(initial).is_dir():
            initial = ""
        code = (
            "import json, sys, tkinter as tk; from tkinter import filedialog; "
            "r = tk.Tk(); r.withdraw(); r.attributes('-topmost', True); "
            "p = filedialog.askdirectory(title='选择工作区目录', initialdir=sys.argv[1] or None, mustexist=True); "
            "r.destroy(); print(json.dumps({'path': p or ''}, ensure_ascii=False))"
        )

        def _run_dialog() -> str:
            proc = subprocess.run(
                [sys.executable, "-c", code, initial],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=120,
                check=False,
                **_hidden_subprocess_kwargs(),
            )
            if proc.returncode != 0 or not proc.stdout.strip():
                return ""
            parsed = json.loads(proc.stdout.strip().splitlines()[-1])
            return str(parsed.get("path") or "")

        chosen = await asyncio.to_thread(_run_dialog)
        info = orchestrator.inspect_workspace(chosen) if chosen else {"exists": False, "is_dir": False, "resolved_path": ""}
        return web.json_response({"path": info.get("resolved_path") or chosen, "workspace": info})

    app.router.add_get("/", index)
    app.router.add_get("/api/health", health)
    app.router.add_get("/ws", ws_handler)
    app.router.add_get("/api/workspaces", list_workspaces)
    app.router.add_get("/api/check_workspace", check_workspace)
    app.router.add_post("/api/pick_folder", pick_folder)
    app.router.add_get("/api/rooms", list_rooms)
    app.router.add_post("/api/rooms", create_room)
    app.router.add_get("/api/rooms/{room_id}", get_room)
    app.router.add_post("/api/rooms/{room_id}/start", start_room)
    app.router.add_post("/api/rooms/{room_id}/pause", pause_room)
    app.router.add_post("/api/rooms/{room_id}/stop", stop_room)
    app.router.add_post("/api/rooms/{room_id}/summarize", summarize_room)
    app.router.add_post("/api/rooms/{room_id}/interject", interject)
    app.router.add_post("/api/rooms/{room_id}/peer-questions", peer_question)
    app.router.add_get("/api/rooms/{room_id}/peer-questions/{request_id}", peer_question)
    app.router.add_patch("/api/rooms/{room_id}/settings", update_settings)
    app.router.add_post("/api/rooms/{room_id}/execute", execute_room)
    app.router.add_get("/api/rooms/{room_id}/changes", room_changes)
    app.router.add_post("/api/rooms/{room_id}/verify", verify_room)
    app.router.add_post("/api/rooms/{room_id}/apply", apply_room)
    app.router.add_post("/api/rooms/{room_id}/discard", discard_room)
    app.router.add_get("/api/rooms/{room_id}/work_order_text", work_order_text)
    return app


def _ensure_stdio_for_pythonw(log_path: Path) -> None:
    import sys

    if sys.stdout is None or sys.stderr is None:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        fh = log_path.open("a", encoding="utf-8", buffering=1)
        if sys.stdout is None:
            sys.stdout = fh  # type: ignore[assignment]
        if sys.stderr is None:
            sys.stderr = fh  # type: ignore[assignment]


def main() -> None:
    parser = argparse.ArgumentParser(description="Agent Collab Hub & Web Console")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8780)
    args = parser.parse_args()
    cfg = CollabConfig(host=args.host, port=args.port)
    _ensure_stdio_for_pythonw(cfg.logs_dir / "hub-server.log")
    orch = CollabOrchestrator(cfg)
    app = create_app(orch)
    web.run_app(app, host=cfg.host, port=cfg.port)


if __name__ == "__main__":
    main()
