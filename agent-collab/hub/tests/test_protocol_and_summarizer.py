"""Unit tests for protocol parsing, stagnation guards, room store, and summarizer."""
from __future__ import annotations

import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

HUB_PARENT = Path(__file__).resolve().parents[2]
if str(HUB_PARENT) not in sys.path:
    sys.path.insert(0, str(HUB_PARENT))

from hub.mail_bridge import AgentMailClient  # noqa: E402
from hub.protocol import (  # noqa: E402
    StagnationTracker,
    parse_handoff,
    strip_handoff_block,
)
from hub.room_store import PeerConfig, RoomRecord, RoomStore  # noqa: E402
from hub.summarizer import DeepSeekFlashSummarizer, RoomSummary  # noqa: E402


class ProtocolTests(unittest.TestCase):
    def test_parse_handoff_extracts_footer_and_strips_display_body(self) -> None:
        raw = (
            "我核查了 preview/README.md，确认双缓冲问题已经修复。\n\n"
            "<<<HANDOFF\n"
            '{"intent": "evidence", "next_speaker": ["@BlueLake"], '
            '"claim_summary": "preview/README.md 已记录双缓冲修正", "new_evidence": true}\n'
            ">>>"
        )
        directive = parse_handoff(
            raw,
            known_peers=["GreenCastle", "BlueLake"],
            sender="GreenCastle",
            fallback_peer="BlueLake",
        )
        self.assertTrue(directive.raw_found)
        self.assertEqual(directive.intent, "evidence")
        self.assertEqual(directive.next_speaker, ["BlueLake"])
        self.assertTrue(directive.new_evidence)
        self.assertFalse(directive.stops_loop)
        self.assertEqual(
            strip_handoff_block(raw),
            "我核查了 preview/README.md，确认双缓冲问题已经修复。",
        )

    def test_parse_handoff_all_expands_to_other_peers(self) -> None:
        raw = '先给出初步方案。\n<<<HANDOFF {"intent": "propose", "next_speaker": "all", "claim_summary": "拆分成总线与适配器"} >>>'
        directive = parse_handoff(
            raw,
            known_peers=["GreenCastle", "BlueLake", "RedHarbor"],
            sender="GreenCastle",
        )
        self.assertEqual(directive.next_speaker, ["BlueLake", "RedHarbor"])
        self.assertFalse(directive.stops_loop)

    def test_conclude_and_park_stop_loop(self) -> None:
        for intent in ("conclude", "park_for_human"):
            raw = f'结论已出。\n<<<HANDOFF {{"intent": "{intent}", "next_speaker": ["BlueLake"]}} >>>'
            directive = parse_handoff(
                raw,
                known_peers=["GreenCastle", "BlueLake"],
                sender="GreenCastle",
            )
            self.assertTrue(directive.stops_loop)

    def test_stagnation_triggers_after_repeated_non_evidence_turns(self) -> None:
        tracker = StagnationTracker(limit=2)
        d1 = parse_handoff(
            '同意你的看法。\n<<<HANDOFF {"intent": "handoff", "next_speaker": ["BlueLake"], "claim_summary": "同意方案", "new_evidence": false} >>>',
            known_peers=["GreenCastle", "BlueLake"],
            sender="GreenCastle",
        )
        d2 = parse_handoff(
            '我也同意。\n<<<HANDOFF {"intent": "handoff", "next_speaker": ["GreenCastle"], "claim_summary": "同意方案", "new_evidence": false} >>>',
            known_peers=["GreenCastle", "BlueLake"],
            sender="BlueLake",
        )
        stalled1, _ = tracker.record(d1, "同意你的看法。")
        stalled2, reason2 = tracker.record(d2, "我也同意。")
        self.assertFalse(stalled1)
        self.assertTrue(stalled2)
        self.assertIsNotNone(reason2)


class RoomStoreAndSummarizerTests(unittest.TestCase):
    def test_room_store_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = RoomStore(Path(tmp))
            room = RoomRecord(
                room_id="demo-1",
                title="动作接口探讨",
                topic="motion-api",
                thread_id="ROOM-demo-1",
                project_path=r"C:\example\project",
                initial_prompt="讨论下一步动作规划验证边界",
                peers=[
                    PeerConfig(name="BlueLake", adapter="codex", program="codex"),
                    PeerConfig(name="GreenCastle", adapter="antigravity", program="antigravity"),
                ],
            )
            store.save_room(room)
            msg = store.append_message(
                "demo-1",
                sender="BlueLake",
                role="peer",
                intent="propose",
                body="先核对测试边界。",
                next_speaker=["GreenCastle"],
            )
            self.assertEqual(msg["seq"], 1)
            loaded = store.load_room("demo-1")
            self.assertEqual(loaded.title, "动作接口探讨")
            self.assertEqual(len(store.load_messages("demo-1")), 1)

    def test_summarizer_reads_opencode_config_without_exposing_secrets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "opencode.json"
            cfg.write_text(
                json.dumps(
                    {
                        "provider": {
                            "openai": {
                                "npm": "@ai-sdk/openai-compatible",
                                "options": {
                                    "baseURL": "http://127.0.0.1:9999/v1",
                                    "apiKey": "secret-should-not-appear",
                                },
                                "models": {"deepseek-v4.1-flash": {}},
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )
            summarizer = DeepSeekFlashSummarizer(cfg)
            fake_resp = json.dumps(
                {
                    "model": "deepseek-v4.1-flash",
                    "choices": [
                        {
                            "message": {
                                "content": json.dumps(
                                    {
                                        "headline": "双方在验证方式上已对齐，等待确认实验范围",
                                        "status_badge": "待拍板",
                                        "consensus": ["使用独立 worktree 验证"],
                                        "divergences": [],
                                        "next_actions": ["等人类确认实验开关"],
                                        "human_decisions": ["是否切到 worktree 档"],
                                    },
                                    ensure_ascii=False,
                                )
                            }
                        }
                    ],
                }
            )
            with patch("hub.summarizer.urlopen", return_value=io.StringIO(fake_resp)):
                summary = summarizer.summarize(
                    room_title="测试房间",
                    topic="test-topic",
                    room_state="running",
                    previous_summary=RoomSummary(),
                    messages=[{"seq": 1, "sender": "BlueLake", "intent": "propose", "body": "建议开启测试"}],
                )
            serialized = json.dumps(summary.to_dict(), ensure_ascii=False)
            self.assertNotIn("secret-should-not-appear", serialized)
            self.assertEqual(summary.status_badge, "待拍板")
            self.assertEqual(summary.covered_message_seq, 1)

    def test_mail_bridge_parses_sse_response(self) -> None:
        client = AgentMailClient("http://127.0.0.1:8765/mcp/", bearer_token="tok")
        sse = 'event: message\ndata: {"jsonrpc":"2.0","id":"1","result":{"structuredContent":{"status":"ok"}}}\n\n'

        class FakeResp:
            headers = {"Content-Type": "text/event-stream"}

            def read(self) -> bytes:
                return sse.encode("utf-8")

            def __enter__(self) -> "FakeResp":
                return self

            def __exit__(self, *args: object) -> None:
                return None

        with patch("hub.mail_bridge.urlopen", return_value=FakeResp()):
            res = client.health_check()
        self.assertEqual(res["status"], "ok")


if __name__ == "__main__":
    unittest.main()
