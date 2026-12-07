"""Desktop translucent always-on-top HUD synced with the local collab hub."""
from __future__ import annotations

import argparse
import ctypes
import json
import queue
import threading
import time
import tkinter as tk
from tkinter import ttk
import webbrowser
from pathlib import Path
from typing import Any
from .config import DEFAULT_ROOT
from urllib.error import URLError
from urllib.request import Request, urlopen


STATE_COLORS = {
    "running": "#3fb950",
    "waiting_human": "#f0b429",
    "paused": "#f0b429",
    "converged": "#58a6ff",
    "budget_exhausted": "#f85149",
    "stagnated": "#f85149",
    "error": "#f85149",
    "idle": "#8ea0b8",
    "stopped": "#8ea0b8",
}


def _http_json(url: str, method: str = "GET", payload: dict[str, Any] | None = None) -> dict[str, Any]:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    req = Request(url, data=data, method=method, headers={"Content-Type": "application/json"})
    with urlopen(req, timeout=4) as resp:
        return json.load(resp)


class TranslucentHUD:
    """Always-on-top translucent desktop overlay synced with the Web console."""

    def __init__(self, base_url: str, prefs_path: Path) -> None:
        self.base_url = base_url.rstrip("/")
        self.prefs_path = Path(prefs_path)
        self.prefs = self._load_prefs()

        self.root = tk.Tk()
        self.root.title("Agent Collab HUD")
        self.root.overrideredirect(True)
        self.root.attributes("-topmost", True)
        self.alpha = float(self.prefs.get("alpha", 0.88))
        self.root.attributes("-alpha", self.alpha)
        self.root.configure(bg="#0d1420")

        self.expanded = bool(self.prefs.get("expanded", False))
        self.click_through = False
        self.current_room_id: str | None = self.prefs.get("room_id")
        self.rooms_cache: list[dict[str, Any]] = []
        self.detail_cache: dict[str, Any] | None = None
        self.events: "queue.Queue[tuple[str, Any]]" = queue.Queue()
        self._drag_origin = (0, 0)

        self._build_ui()
        self._restore_geometry()
        self._start_sync_worker()
        self._start_hotkey_listener()
        self.root.after(150, self._drain_events)

    def _load_prefs(self) -> dict[str, Any]:
        if self.prefs_path.exists():
            try:
                return json.loads(self.prefs_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                return {}
        return {}

    def _save_prefs(self) -> None:
        self.prefs_path.parent.mkdir(parents=True, exist_ok=True)
        self.prefs.update(
            {
                "x": self.root.winfo_x(),
                "y": self.root.winfo_y(),
                "alpha": self.alpha,
                "expanded": self.expanded,
                "room_id": self.current_room_id,
            }
        )
        self.prefs_path.write_text(json.dumps(self.prefs, ensure_ascii=False, indent=2), encoding="utf-8")

    def _restore_geometry(self) -> None:
        sw = self.root.winfo_screenwidth()
        sh = self.root.winfo_screenheight()
        w = 480 if self.expanded else 460
        h = 440 if self.expanded else 86
        x = int(self.prefs.get("x", max(20, sw - w - 28)))
        y = int(self.prefs.get("y", max(20, sh - h - 72)))
        self.root.geometry(f"{w}x{h}+{x}+{y}")

    def _build_ui(self) -> None:
        outer = tk.Frame(self.root, bg="#0d1420", highlightbackground="#2c3e5e", highlightthickness=1)
        outer.pack(fill="both", expand=True)

        header = tk.Frame(outer, bg="#131d2e", cursor="fleur")
        header.pack(fill="x", padx=1, pady=(1, 0))
        header.bind("<ButtonPress-1>", self._start_drag)
        header.bind("<B1-Motion>", self._on_drag)

        self.dot_label = tk.Label(header, text="●", fg="#8ea0b8", bg="#131d2e", font=("Segoe UI", 11))
        self.dot_label.pack(side="left", padx=(8, 4), pady=4)
        self.dot_label.bind("<ButtonPress-1>", self._start_drag)
        self.dot_label.bind("<B1-Motion>", self._on_drag)

        self.title_var = tk.StringVar(value="连接中…")
        self.title_lbl = tk.Label(
            header,
            textvariable=self.title_var,
            fg="#f1f5f9",
            bg="#131d2e",
            font=("Microsoft YaHei UI", 9, "bold"),
            anchor="w",
        )
        self.title_lbl.pack(side="left", fill="x", expand=True)
        self.title_lbl.bind("<ButtonPress-1>", self._start_drag)
        self.title_lbl.bind("<B1-Motion>", self._on_drag)

        btn_style = dict(bg="#1d2b42", fg="#e2e8f0", bd=0, padx=6, pady=2, font=("Microsoft YaHei UI", 8), cursor="hand2")
        self.toggle_run_btn = tk.Button(header, text="▶/⏸", command=self._toggle_start_pause, **btn_style)
        self.toggle_run_btn.pack(side="left", padx=2)
        self.expand_btn = tk.Button(header, text="展开" if not self.expanded else "收起", command=self._toggle_expand, **btn_style)
        self.expand_btn.pack(side="left", padx=2)
        tk.Button(header, text="网页", command=lambda: webbrowser.open(self.base_url), **btn_style).pack(side="left", padx=2)
        self.pass_btn = tk.Button(header, text="穿透", command=self._toggle_click_through, **btn_style)
        self.pass_btn.pack(side="left", padx=2)
        tk.Button(header, text="✕", command=self._on_close, bg="#3b1d24", fg="#fca5a5", bd=0, padx=6, pady=2, font=("Segoe UI", 8)).pack(side="left", padx=(2, 6))

        self.headline_var = tk.StringVar(value="等待房间数据或本地 Hub 启动…")
        self.headline_lbl = tk.Label(
            outer,
            textvariable=self.headline_var,
            fg="#cbd5e1",
            bg="#0d1420",
            font=("Microsoft YaHei UI", 9),
            anchor="w",
            justify="left",
            wraplength=440,
        )
        self.headline_lbl.pack(fill="x", padx=10, pady=(4, 4))

        self.sub_var = tk.StringVar(value="总结模型: deepseek-v4.1-flash")
        self.sub_lbl = tk.Label(
            outer,
            textvariable=self.sub_var,
            fg="#7dd3fc",
            bg="#0d1420",
            font=("Microsoft YaHei UI", 8),
            anchor="w",
        )
        self.sub_lbl.pack(fill="x", padx=10, pady=(0, 4))

        self.detail_frame = tk.Frame(outer, bg="#0d1420")
        if self.expanded:
            self.detail_frame.pack(fill="both", expand=True, padx=8, pady=(2, 8))

        top_ctrl = tk.Frame(self.detail_frame, bg="#0d1420")
        top_ctrl.pack(fill="x", pady=(0, 4))
        tk.Label(top_ctrl, text="房间:", fg="#94a3b8", bg="#0d1420", font=("Microsoft YaHei UI", 8)).pack(side="left")
        self.room_combo = ttk.Combobox(top_ctrl, state="readonly", width=28)
        self.room_combo.pack(side="left", padx=4)
        self.room_combo.bind("<<ComboboxSelected>>", self._on_room_selected)
        tk.Label(top_ctrl, text="透明度:", fg="#94a3b8", bg="#0d1420", font=("Microsoft YaHei UI", 8)).pack(side="left", padx=(8, 2))
        self.alpha_scale = tk.Scale(
            top_ctrl,
            from_=0.45,
            to=1.0,
            resolution=0.05,
            orient="horizontal",
            length=80,
            showvalue=False,
            bg="#0d1420",
            fg="#e2e8f0",
            highlightthickness=0,
            troughcolor="#1e293b",
            command=self._on_alpha,
        )
        self.alpha_scale.set(self.alpha)
        self.alpha_scale.pack(side="left")

        self.body_text = tk.Text(
            self.detail_frame,
            bg="#090e17",
            fg="#e2e8f0",
            bd=0,
            highlightbackground="#24324a",
            highlightthickness=1,
            font=("Microsoft YaHei UI", 9),
            wrap="word",
            height=15,
        )
        self.body_text.pack(fill="both", expand=True, pady=(0, 6))
        self.body_text.configure(state="disabled")

        input_row = tk.Frame(self.detail_frame, bg="#0d1420")
        input_row.pack(fill="x")
        self.interject_entry = tk.Entry(
            input_row,
            bg="#090e17",
            fg="#f8fafc",
            insertbackground="#f8fafc",
            bd=1,
            relief="solid",
            font=("Microsoft YaHei UI", 9),
        )
        self.interject_entry.pack(side="left", fill="x", expand=True, ipady=4, padx=(0, 6))
        self.interject_entry.bind("<Return>", lambda _e: self._send_interject())
        tk.Button(
            input_row,
            text="插话发送",
            command=self._send_interject,
            bg="#1d4ed8",
            fg="#ffffff",
            bd=0,
            padx=10,
            pady=4,
            font=("Microsoft YaHei UI", 8),
        ).pack(side="left")

    def _start_drag(self, event: tk.Event) -> None:
        self._drag_origin = (event.x_root - self.root.winfo_x(), event.y_root - self.root.winfo_y())

    def _on_drag(self, event: tk.Event) -> None:
        nx = event.x_root - self._drag_origin[0]
        ny = event.y_root - self._drag_origin[1]
        self.root.geometry(f"+{nx}+{ny}")
        self._save_prefs()

    def _on_alpha(self, val: str) -> None:
        self.alpha = float(val)
        self.root.attributes("-alpha", self.alpha)
        self._save_prefs()

    def _toggle_expand(self) -> None:
        self.expanded = not self.expanded
        self.expand_btn.configure(text="收起" if self.expanded else "展开")
        x, y = self.root.winfo_x(), self.root.winfo_y()
        if self.expanded:
            self.detail_frame.pack(fill="both", expand=True, padx=8, pady=(2, 8))
            self.root.geometry(f"480x440+{x}+{y}")
        else:
            self.detail_frame.pack_forget()
            self.root.geometry(f"460x86+{x}+{y}")
        self._save_prefs()

    def _apply_win32_click_through(self, enabled: bool) -> None:
        try:
            hwnd = ctypes.windll.user32.GetParent(self.root.winfo_id())
            if not hwnd:
                hwnd = self.root.winfo_id()
            gwl_exstyle = -20
            ws_ex_layered = 0x00080000
            ws_ex_transparent = 0x00000020
            style = ctypes.windll.user32.GetWindowLongW(hwnd, gwl_exstyle)
            if enabled:
                style = style | ws_ex_layered | ws_ex_transparent
            else:
                style = (style | ws_ex_layered) & ~ws_ex_transparent
            ctypes.windll.user32.SetWindowLongW(hwnd, gwl_exstyle, style)
        except Exception:
            pass

    def _toggle_click_through(self) -> None:
        self.click_through = not self.click_through
        self._apply_win32_click_through(self.click_through)
        self.pass_btn.configure(text="穿透中" if self.click_through else "穿透")
        if self.click_through:
            self.sub_var.set("已开启鼠标穿透 · 按 Ctrl+Alt+H 恢复操作")

    def _start_hotkey_listener(self) -> None:
        def worker() -> None:
            try:
                user32 = ctypes.windll.user32
                mod_alt_ctrl = 0x0001 | 0x0002
                vk_h = 0x48
                if not user32.RegisterHotKey(None, 1, mod_alt_ctrl, vk_h):
                    return
                msg = ctypes.wintypes.MSG()
                while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) != 0:
                    if msg.message == 0x0312:
                        self.events.put(("toggle_click_through", None))
                    user32.TranslateMessage(ctypes.byref(msg))
                    user32.DispatchMessageW(ctypes.byref(msg))
            except Exception:
                return

        import ctypes.wintypes  # local import on Windows

        threading.Thread(target=worker, daemon=True).start()

    def _start_sync_worker(self) -> None:
        self._wake_event = threading.Event()

        def fetch_once() -> None:
            try:
                rooms_data = _http_json(f"{self.base_url}/api/rooms")
                rooms = rooms_data.get("rooms", [])
                target_id = self.current_room_id
                if not target_id and rooms:
                    target_id = rooms[0]["room_id"]
                detail = None
                if target_id:
                    try:
                        detail = _http_json(f"{self.base_url}/api/rooms/{target_id}")
                    except Exception:
                        detail = None
                self.events.put(("state", (rooms, target_id, detail)))
            except (URLError, OSError, ValueError):
                self.events.put(("offline", None))

        def poll_loop() -> None:
            while True:
                fetch_once()
                self._wake_event.wait(timeout=2.5)
                self._wake_event.clear()

        def ws_loop() -> None:
            import asyncio
            import aiohttp

            ws_url = self.base_url.replace("http://", "ws://", 1).replace("https://", "wss://", 1) + "/ws"

            async def runner() -> None:
                while True:
                    try:
                        async with aiohttp.ClientSession() as session:
                            async with session.ws_connect(ws_url, heartbeat=20.0) as ws:
                                self._wake_event.set()
                                async for msg in ws:
                                    if msg.type == aiohttp.WSMsgType.TEXT:
                                        self._wake_event.set()
                    except Exception:
                        await asyncio.sleep(2.0)

            asyncio.run(runner())

        threading.Thread(target=poll_loop, daemon=True).start()
        threading.Thread(target=ws_loop, daemon=True).start()

    def _drain_events(self) -> None:
        try:
            while True:
                kind, payload = self.events.get_nowait()
                if kind == "toggle_click_through":
                    self._toggle_click_through()
                elif kind == "offline":
                    self.dot_label.configure(fg="#f85149")
                    self.title_var.set("Hub 未连接 (127.0.0.1:8780)")
                elif kind == "state":
                    rooms, target_id, detail = payload
                    self.rooms_cache = rooms
                    if target_id and target_id != self.current_room_id:
                        self.current_room_id = target_id
                    self.detail_cache = detail
                    self._render_state()
        except queue.Empty:
            pass
        self.root.after(200, self._drain_events)

    def _render_state(self) -> None:
        labels = [f"{r['title']} ({r['room_id']})" for r in self.rooms_cache]
        self.room_combo["values"] = labels
        if self.current_room_id:
            for idx, r in enumerate(self.rooms_cache):
                if r["room_id"] == self.current_room_id:
                    self.room_combo.current(idx)
                    break

        if not self.detail_cache:
            self.dot_label.configure(fg="#8ea0b8")
            self.title_var.set("尚无群聊房间 · 点“网页”创建")
            self.headline_var.set("打开网页观战台创建房间后，这里会实时置顶同步。")
            return

        room = self.detail_cache["room"]
        summary = self.detail_cache.get("summary") or {}
        messages = self.detail_cache.get("messages") or []
        unsummarized = self.detail_cache.get("unsummarized_count", 0)
        state = room.get("state", "idle")
        self.dot_label.configure(fg=STATE_COLORS.get(state, "#8ea0b8"))
        active = room.get("active_speaker")
        speaker_txt = f" · {active} 发言中" if active else ""
        self.title_var.set(f"{room['title']} [{room['turns_used']}/{room['max_turns']}]{speaker_txt}")
        self.headline_var.set(f"[{summary.get('status_badge', state)}] {summary.get('headline', '等待讨论')}")
        if not self.click_through:
            self.sub_var.set(f"模式:{room['mode']} · 状态:{state} · 新消息待归纳:{unsummarized}")

        lines = [summary.get("markdown") or "暂无总结", "", "── 最近消息 ──"]
        for m in messages[-3:]:
            snippet = str(m.get("body", "")).strip().replace("\n", " ")[:110]
            lines.append(f"[#{m['seq']} {m['sender']} ({m['intent']})]: {snippet}")
        self.body_text.configure(state="normal")
        self.body_text.delete("1.0", "end")
        self.body_text.insert("1.0", "\n".join(lines))
        self.body_text.configure(state="disabled")

    def _on_room_selected(self, _event: Any) -> None:
        idx = self.room_combo.current()
        if 0 <= idx < len(self.rooms_cache):
            self.current_room_id = self.rooms_cache[idx]["room_id"]
            self._save_prefs()

    def _toggle_start_pause(self) -> None:
        if not self.current_room_id or not self.detail_cache:
            return
        state = self.detail_cache["room"].get("state", "idle")
        action = "pause" if state == "running" else "start"
        threading.Thread(
            target=lambda: _http_json(f"{self.base_url}/api/rooms/{self.current_room_id}/{action}", method="POST", payload={}),
            daemon=True,
        ).start()

    def _send_interject(self) -> None:
        if not self.current_room_id:
            return
        text = self.interject_entry.get().strip()
        if not text:
            return
        self.interject_entry.delete(0, "end")
        threading.Thread(
            target=lambda: _http_json(
                f"{self.base_url}/api/rooms/{self.current_room_id}/interject",
                method="POST",
                payload={"text": text, "target": "auto"},
            ),
            daemon=True,
        ).start()

    def _on_close(self) -> None:
        self._save_prefs()
        self.root.destroy()

    def run(self) -> None:
        self.root.mainloop()


def _ensure_stdio_for_pythonw(log_path: Path) -> None:
    import sys

    if sys.stdout is None or sys.stderr is None:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        fh = log_path.open("a", encoding="utf-8", buffering=1)
        if sys.stdout is None:
            sys.stdout = fh  # type: ignore[assignment]
        if sys.stderr is None:
            sys.stderr = fh  # type: ignore[assignment]


def acquire_single_instance_mutex(name: str = "Local\\AgentCollabHUD") -> int | None:
    """Acquire a Windows named mutex; return handle or None if another HUD is running."""
    kernel32 = ctypes.windll.kernel32
    handle = kernel32.CreateMutexW(None, False, name)
    if not handle:
        return 0
    if kernel32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
        kernel32.CloseHandle(handle)
        return None
    return int(handle)


def main() -> None:
    parser = argparse.ArgumentParser(description="Agent Collab Desktop Translucent HUD")
    parser.add_argument("--url", default="http://127.0.0.1:8780", help="Hub base URL")
    parser.add_argument("--prefs", default=str(DEFAULT_ROOT / "rooms" / "_hud_prefs.json"), help="Preferences JSON path")
    parser.add_argument("--log", default=str(DEFAULT_ROOT / "logs" / "hud.log"), help="Log path when running under pythonw")
    parser.add_argument("--allow-duplicate", action="store_true", help="Skip single-instance mutex check")
    args = parser.parse_args()
    _ensure_stdio_for_pythonw(Path(args.log))
    mutex_handle = None
    if not args.allow_duplicate:
        mutex_handle = acquire_single_instance_mutex()
        if mutex_handle is None:
            return
    try:
        TranslucentHUD(args.url, Path(args.prefs)).run()
    finally:
        if mutex_handle:
            ctypes.windll.kernel32.CloseHandle(mutex_handle)


if __name__ == "__main__":
    main()
