"""Integration and adapter tests for the peer-to-peer group chat hub."""
from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

from aiohttp.test_utils import AioHTTPTestCase

HUB_PARENT = Path(__file__).resolve().parents[2]
if str(HUB_PARENT) not in sys.path:
    sys.path.insert(0, str(HUB_PARENT))

from hub.adapters import AdapterError, AdapterRegistry, AdapterResult, AntigravityAdapter, CodexAdapter  # noqa: E402
from hub.config import CollabConfig, GuardrailDefaults  # noqa: E402
from hub.orchestrator import CollabOrchestrator  # noqa: E402
from hub.protocol import build_execution_prompt, build_turn_prompt  # noqa: E402
from hub.server import create_app  # noqa: E402
from hub.summarizer import RoomSummary  # noqa: E402


class FakeMail:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    def ensure_project(self, human_key: str) -> dict[str, Any]:
        return {"human_key": human_key}

    def register_agent(self, **kwargs: Any) -> dict[str, Any]:
        return kwargs

    def send_message(self, **kwargs: Any) -> dict[str, Any]:
        self.sent.append(kwargs)
        return {"deliveries": [{"payload": {"id": len(self.sent)}}]}


class FakeSummarizer:
    def __init__(self) -> None:
        self.calls = 0

    def summarize(self, **kwargs: Any) -> RoomSummary:
        self.calls += 1
        msgs = kwargs["messages"]
        latest = int(msgs[-1]["seq"])
        return RoomSummary(
            headline=f"已归纳到第 {latest} 条 ({kwargs['room_state']})",
            status_badge="已收敛" if kwargs["room_state"] == "converged" else "讨论中",
            consensus=["已记录双方要点"],
            divergences=[],
            next_actions=[],
            human_decisions=[],
            covered_message_seq=latest,
            updated_at="2026-11-16T10:00:00Z",
            model="deepseek-v4.1-flash",
        )


class ScriptedAdapter:
    def __init__(self, script: list[str], prefix: str) -> None:
        self.script = list(script)
        self.prefix = prefix
        self.calls: list[dict[str, Any]] = []

    def run_turn(
        self,
        *,
        prompt: str,
        workdir: Path,
        mode: str,
        session_id: str | None,
        timeout_seconds: int,
        log_file: Path,
    ) -> AdapterResult:
        idx = len(self.calls) + 1
        self.calls.append({"workdir": str(workdir), "mode": mode, "session_id": session_id})
        text = self.script.pop(0) if self.script else '收尾。\n<<<HANDOFF {"intent": "conclude", "next_speaker": []} >>>'
        return AdapterResult(
            text=text,
            session_id=session_id or f"{self.prefix}-sess-{idx}",
            duration_seconds=0.2,
            log_path=str(log_file),
        )


class AdapterParsingTests(unittest.TestCase):
    def test_codex_jsonl_parsing(self) -> None:
        sample = "\n".join(
            [
                json.dumps({"type": "thread.started", "thread_id": "tid-123"}),
                json.dumps({"type": "turn.started"}),
                json.dumps({"type": "item.completed", "item": {"id": "i1", "type": "agent_message", "text": "CODEX_OK"}}),
                json.dumps({"type": "turn.completed", "usage": {"output_tokens": 5}}),
            ]
        )
        tid, text, usage, err = CodexAdapter.parse_jsonl(sample)
        self.assertEqual(tid, "tid-123")
        self.assertEqual(text, "CODEX_OK")
        self.assertEqual(usage, {"output_tokens": 5})
        self.assertIsNone(err)

    def test_agy_json_parsing(self) -> None:
        raw = 'some warning line\n{"conversation_id":"cid-9","status":"SUCCESS","response":"AGY_OK\\n","duration_seconds":1.2}\n'
        parsed = AntigravityAdapter.parse_json_output(raw)
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(parsed["conversation_id"], "cid-9")
        self.assertEqual(parsed["status"], "SUCCESS")

    def test_agy_run_turn_mode_flags_and_denied_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            adapter = AntigravityAdapter("agy.exe")
            log_file = Path(tmp) / "turn.log"
            captured_cmds: list[list[str]] = []

            def fake_run(cmd, **kwargs):
                captured_cmds.append(list(cmd))
                if len(captured_cmds) <= 2:
                    out = json.dumps({"conversation_id": "c-1", "status": "SUCCESS", "response": "OK"})
                    return subprocess.CompletedProcess(cmd, 0, out, "")
                out = json.dumps({
                    "conversation_id": "c-1",
                    "status": "SUCCESS",
                    "response": "",
                    "denied_actions": [{"action": "mcp", "display_name": "McpTool"}],
                })
                return subprocess.CompletedProcess(cmd, 0, out, "mcp permission auto-denied")

            with patch("hub.adapters.subprocess.run", side_effect=fake_run):
                res_exec = adapter.run_turn(
                    prompt="edit file",
                    workdir=Path(tmp),
                    mode="worktree",
                    session_id=None,
                    timeout_seconds=60,
                    log_file=log_file,
                )
                self.assertEqual(res_exec.text, "OK")
                res_plan = adapter.run_turn(
                    prompt="read file",
                    workdir=Path(tmp),
                    mode="readonly",
                    session_id=None,
                    timeout_seconds=60,
                    log_file=log_file,
                )
                self.assertEqual(res_plan.text, "OK")
                with self.assertRaises(AdapterError) as exc_ctx:
                    adapter.run_turn(
                        prompt="denied",
                        workdir=Path(tmp),
                        mode="worktree",
                        session_id="c-1",
                        timeout_seconds=60,
                        log_file=log_file,
                    )

            exec_cmd = captured_cmds[0]
            self.assertIn("accept-edits", exec_cmd)
            self.assertIn("--dangerously-skip-permissions", exec_cmd)
            self.assertNotIn("--disable-slash-commands", exec_cmd)
            self.assertNotIn("auto", exec_cmd)

            plan_cmd = captured_cmds[1]
            self.assertIn("plan", plan_cmd)
            self.assertNotIn("--disable-slash-commands", plan_cmd)

            err_msg = str(exc_ctx.exception)
            self.assertIn("denied=", err_msg)
            self.assertIn("McpTool", err_msg)
            self.assertIn("auto-denied", err_msg)

    def test_prompts_forbid_mcp_sync_tools(self) -> None:
        turn_prompt = build_turn_prompt(
            room_title="T",
            topic="t",
            recipient="GreenCastle",
            peers=["BlueLake", "GreenCastle"],
            mode="readonly",
            workdir="E:/repo",
            repo_root="E:/repo",
            turn_number=1,
            max_turns=8,
            summary_headline=None,
            summary_markdown=None,
            recent_messages=[],
        )
        self.assertIn("mcp-agent-mail", turn_prompt)
        self.assertIn("严禁调用", turn_prompt)

        builder_prompt = build_execution_prompt(
            room_title="T",
            topic="t",
            recipient="GreenCastle",
            role_in_exec="builder",
            builder="GreenCastle",
            reviewer="BlueLake",
            workspace_dir="E:/repo",
            repo_root="E:/repo",
            turn_number=1,
            max_turns=8,
            work_order={"goal": "改代码", "workspace_mode": "direct_repo"},
            diff_info=None,
            recent_messages=[],
        )
        self.assertIn("严禁调用任何 MCP 工具", builder_prompt)
        self.assertIn("无需再询问是否切 worktree", builder_prompt)

        reviewer_prompt = build_execution_prompt(
            room_title="T",
            topic="t",
            recipient="BlueLake",
            role_in_exec="reviewer",
            builder="GreenCastle",
            reviewer="BlueLake",
            workspace_dir="E:/repo",
            repo_root="E:/repo",
            turn_number=2,
            max_turns=8,
            work_order={"goal": "改代码", "workspace_mode": "direct_repo"},
            diff_info=None,
            recent_messages=[],
        )
        self.assertIn("不要调用 `mcp-agent-mail`/`memory` MCP 工具", reviewer_prompt)


class OrchestratorFlowTests(unittest.IsolatedAsyncioTestCase):
    async def test_peer_handoff_converges_and_summarizes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = CollabConfig(
                root_dir=Path(tmp),
                guardrails=GuardrailDefaults(max_turns=6, summarize_every_n_messages=2),
            )
            codex_runner = ScriptedAdapter(
                [
                    '我查看了测试文件，建议先补充协议校验。\n<<<HANDOFF {"intent": "propose", "next_speaker": ["GreenCastle"], "claim_summary": "补充协议校验", "new_evidence": true} >>>',
                ],
                "codex",
            )
            agy_runner = ScriptedAdapter(
                [
                    '已核实测试覆写逻辑合理，可以收敛。\n<<<HANDOFF {"intent": "conclude", "next_speaker": [], "claim_summary": "双方确认协议校验方案", "new_evidence": true} >>>',
                ],
                "agy",
            )
            summarizer = FakeSummarizer()
            mail = FakeMail()
            orch = CollabOrchestrator(
                cfg,
                adapters=AdapterRegistry({"codex": codex_runner, "antigravity": agy_runner}),
                mail_client=mail,  # type: ignore[arg-type]
                summarizer=summarizer,  # type: ignore[arg-type]
            )
            detail = await orch.create_room(
                title="P2P 测试",
                topic="p2p-test",
                project_path=tmp,
                initial_prompt="讨论协议校验方案",
                start_now=True,
            )
            room_id = detail["room"]["room_id"]
            task = orch._tasks[room_id]
            await asyncio.wait_for(task, timeout=5)

            final = orch.get_room_detail(room_id)
            self.assertEqual(final["room"]["state"], "converged")
            self.assertEqual(final["room"]["turns_used"], 2)
            self.assertEqual(final["summary"]["status_badge"], "已收敛")
            self.assertGreaterEqual(summarizer.calls, 1)
            self.assertEqual(len(mail.sent), 3)  # human initial + BlueLake + GreenCastle
            await orch.shutdown()

    async def test_park_for_human_and_interject_resumes_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
            (repo / "README.md").write_text("hi\n", encoding="utf-8")
            subprocess.run(["git", "add", "README.md"], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)

            cfg = CollabConfig(root_dir=Path(tmp) / "collab", guardrails=GuardrailDefaults(max_turns=6))
            codex_runner = ScriptedAdapter(
                [
                    '需要人类确认范围。\n<<<HANDOFF {"intent": "park_for_human", "next_speaker": ["human"], "claim_summary": "请求确认范围", "needs_human_reason": "请确认范围"} >>>',
                    '已按人类指令收敛。\n<<<HANDOFF {"intent": "conclude", "next_speaker": [], "claim_summary": "完成确认", "new_evidence": true} >>>',
                ],
                "codex",
            )
            agy_runner = ScriptedAdapter(
                [
                    '收到人类指示，转 BlueLake 收尾。\n<<<HANDOFF {"intent": "handoff", "next_speaker": ["BlueLake"], "claim_summary": "转 BlueLake 收尾", "new_evidence": true} >>>',
                ],
                "agy",
            )
            orch = CollabOrchestrator(
                cfg,
                adapters=AdapterRegistry({"codex": codex_runner, "antigravity": agy_runner}),
                mail_client=FakeMail(),  # type: ignore[arg-type]
                summarizer=FakeSummarizer(),  # type: ignore[arg-type]
            )
            created = await orch.create_room(
                title="Human Interject",
                topic="human-interject",
                project_path=str(repo),
                initial_prompt="检查是否需要人类确认",
                start_now=True,
            )
            rid = created["room"]["room_id"]
            await asyncio.wait_for(orch._tasks[rid], timeout=5)
            self.assertEqual(orch.get_room_detail(rid)["room"]["state"], "waiting_human")

            await orch.interject(rid, text="继续，请 GreenCastle 先回复再交 BlueLake", target="GreenCastle")
            await asyncio.wait_for(orch._tasks[rid], timeout=5)
            final = orch.get_room_detail(rid)["room"]
            self.assertEqual(final["state"], "converged")
            self.assertEqual(agy_runner.calls[-1]["mode"], "readonly")
            self.assertEqual(Path(agy_runner.calls[-1]["workdir"]).resolve(), repo.resolve())
            await orch.shutdown()

    async def test_git_subdirectory_and_non_git_workspace_support(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            sub = repo / "sub" / "pkg"
            sub.mkdir(parents=True)
            subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
            (repo / "outside.txt").write_text("outer-v1\n", encoding="utf-8")
            (sub / "mod.py").write_text("X = 1\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)
            # Dirty edit outside selected subdirectory must stay untouched
            (repo / "outside.txt").write_text("outer-wip\n", encoding="utf-8")

            class SubdirGemini:
                def run_turn(self, *, prompt: str, workdir: Path, mode: str, session_id: str | None, timeout_seconds: int, log_file: Path) -> AdapterResult:
                    self.workdir = str(workdir)
                    (workdir / "mod.py").write_text("X = 7\n", encoding="utf-8")
                    return AdapterResult(
                        text='已修改子目录 mod.py。\n<<<HANDOFF {"intent": "evidence", "next_speaker": ["BlueLake"], "claim_summary": "修改 mod.py", "new_evidence": true} >>>',
                        session_id="agy-sub-1",
                        duration_seconds=0.1,
                        log_path=str(log_file),
                    )

            class SubdirGpt:
                def run_turn(self, *, prompt: str, workdir: Path, mode: str, session_id: str | None, timeout_seconds: int, log_file: Path) -> AdapterResult:
                    self.prompt = prompt
                    return AdapterResult(
                        text='子目录评审通过。\n<<<HANDOFF {"intent": "conclude", "next_speaker": [], "claim_summary": "通过", "new_evidence": true} >>>',
                        session_id="codex-sub-1",
                        duration_seconds=0.1,
                        log_path=str(log_file),
                    )

            gem = SubdirGemini()
            gpt = SubdirGpt()
            cfg = CollabConfig(root_dir=Path(tmp) / "collab")
            orch = CollabOrchestrator(
                cfg,
                adapters=AdapterRegistry({"antigravity": gem, "codex": gpt}),
                mail_client=FakeMail(),  # type: ignore[arg-type]
                summarizer=FakeSummarizer(),  # type: ignore[arg-type]
            )
            info = orch.inspect_workspace(str(sub))
            self.assertTrue(info["is_git"])
            self.assertEqual(info["scope_rel"], "sub/pkg")

            created = await orch.create_room(
                title="Subdir Room",
                topic="subdir",
                project_path=str(sub),
                initial_prompt="只在 sub/pkg 工作",
                start_now=False,
            )
            rid = created["room"]["room_id"]
            await orch.approve_execute(rid, goal="把 mod.py 的 X 改为 7", workspace_mode="direct_repo")
            await asyncio.wait_for(orch._tasks[rid], timeout=6)

            self.assertEqual(Path(gem.workdir).resolve(), sub.resolve())
            self.assertIn("sub/pkg/mod.py", gpt.prompt)
            self.assertNotIn("outside.txt", gpt.prompt)

            reverted = await orch.rollback_direct_changes(rid)
            self.assertTrue(reverted["reverted"])
            self.assertEqual((sub / "mod.py").read_text(encoding="utf-8"), "X = 1\n")
            self.assertEqual((repo / "outside.txt").read_text(encoding="utf-8"), "outer-wip\n")

            # Also verify plain non-Git directory works cleanly
            plain = Path(tmp) / "plain_dir"
            plain.mkdir()
            plain_room = await orch.create_room(
                title="Plain Dir",
                topic="plain",
                project_path=str(plain),
                initial_prompt="普通目录也能讨论与修改",
                start_now=False,
            )
            await orch.approve_execute(plain_room["room"]["room_id"], goal="直接改普通目录", workspace_mode="direct_repo")
            await asyncio.wait_for(orch._tasks[plain_room["room"]["room_id"]], timeout=6)
            self.assertEqual(orch.get_room_detail(plain_room["room"]["room_id"])["room"]["state"], "ready_to_merge")
            await orch.shutdown()

    async def test_approve_execute_builder_gemini_reviewer_gpt_and_apply_to_repo(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
            (repo / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
            subprocess.run(["git", "add", "app.py"], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)
            # Pre-existing WIP in main repo that must survive cleanly
            (repo / "wip.txt").write_text("existing-wip\n", encoding="utf-8")

            class FileEditingGeminiAdapter:
                def __init__(self) -> None:
                    self.calls: list[dict[str, Any]] = []

                def run_turn(self, *, prompt: str, workdir: Path, mode: str, session_id: str | None, timeout_seconds: int, log_file: Path) -> AdapterResult:
                    self.calls.append({"workdir": str(workdir), "mode": mode, "prompt": prompt})
                    self.assert_wip_synced = (workdir / "wip.txt").exists()
                    (workdir / "app.py").write_text("VALUE = 42\n", encoding="utf-8")
                    return AdapterResult(
                        text='已将 app.py 中的 VALUE 改为 42。\n<<<HANDOFF {"intent": "evidence", "next_speaker": ["BlueLake"], "claim_summary": "修改 VALUE=42 并待评审", "new_evidence": true} >>>',
                        session_id="agy-exec-1",
                        duration_seconds=0.3,
                        log_path=str(log_file),
                    )

            class ReadonlyGptReviewerAdapter:
                def __init__(self) -> None:
                    self.calls: list[dict[str, Any]] = []

                def run_turn(self, *, prompt: str, workdir: Path, mode: str, session_id: str | None, timeout_seconds: int, log_file: Path) -> AdapterResult:
                    self.calls.append({"workdir": str(workdir), "mode": mode, "prompt": prompt})
                    return AdapterResult(
                        text='核对 diff 与机械测试均通过，准予合入。\n<<<HANDOFF {"intent": "conclude", "next_speaker": [], "claim_summary": "Diff 与单测验证均通过", "new_evidence": true} >>>',
                        session_id="codex-rev-1",
                        duration_seconds=0.2,
                        log_path=str(log_file),
                    )

            gem = FileEditingGeminiAdapter()
            gpt = ReadonlyGptReviewerAdapter()
            cfg = CollabConfig(root_dir=Path(tmp) / "collab")
            orch = CollabOrchestrator(
                cfg,
                adapters=AdapterRegistry({"antigravity": gem, "codex": gpt}),
                mail_client=FakeMail(),  # type: ignore[arg-type]
                summarizer=FakeSummarizer(),  # type: ignore[arg-type]
            )
            created = await orch.create_room(
                title="Execute Flow",
                topic="exec-flow",
                project_path=str(repo),
                initial_prompt="讨论修改 VALUE",
                start_now=False,
            )
            rid = created["room"]["room_id"]
            await orch.approve_execute(
                rid,
                goal="把 app.py 的 VALUE 改为 42",
                verify_cmd='python -c "import app; assert app.VALUE == 42"',
                builder="GreenCastle",
                reviewer="BlueLake",
                workspace_mode="shared_worktree",
                sync_uncommitted=True,
                extra_turns=4,
            )
            await asyncio.wait_for(orch._tasks[rid], timeout=8)

            detail = orch.get_room_detail(rid)
            self.assertEqual(detail["room"]["phase"], "review_ready")
            self.assertEqual(detail["room"]["state"], "ready_to_merge")
            self.assertTrue(gem.assert_wip_synced)
            self.assertEqual(gem.calls[0]["mode"], "worktree")
            self.assertEqual(gpt.calls[0]["mode"], "readonly")
            self.assertEqual(gem.calls[0]["workdir"], gpt.calls[0]["workdir"])
            self.assertIn("PASS (rc=0)", gpt.calls[0]["prompt"])
            self.assertIn("+VALUE = 42", gpt.calls[0]["prompt"])
            # Main repo is still untouched until human clicks Apply
            self.assertEqual((repo / "app.py").read_text(encoding="utf-8"), "VALUE = 1\n")

            changes = await orch.get_changes(rid)
            self.assertEqual(changes["changes"]["files"][0]["path"], "app.py")
            applied = await orch.apply_changes(rid)
            self.assertTrue(applied["applied"])
            self.assertEqual((repo / "app.py").read_text(encoding="utf-8"), "VALUE = 42\n")
            self.assertEqual((repo / "wip.txt").read_text(encoding="utf-8"), "existing-wip\n")

            await orch.discard_changes(rid)
            self.assertEqual(orch.get_room_detail(rid)["room"]["phase"], "discuss")
            await orch.shutdown()

    async def test_direct_repo_executes_in_place_tracks_exact_delta_and_rolls_back_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
            (repo / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
            subprocess.run(["git", "add", "app.py"], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)

            # Pre-existing dirty tracked edit AND untracked WIP BEFORE execution starts
            (repo / "app.py").write_text("VALUE = 10\n", encoding="utf-8")
            (repo / "wip.txt").write_text("my-preexisting-wip\n", encoding="utf-8")
            head_before = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
            branches_before = subprocess.run(["git", "-C", str(repo), "branch"], capture_output=True, text=True, check=True).stdout

            class DirectEditingGemini:
                def run_turn(self, *, prompt: str, workdir: Path, mode: str, session_id: str | None, timeout_seconds: int, log_file: Path) -> AdapterResult:
                    self.workdir = str(workdir)
                    (workdir / "app.py").write_text("VALUE = 99\n", encoding="utf-8")
                    (workdir / "added.py").write_text("EXTRA = True\n", encoding="utf-8")
                    return AdapterResult(
                        text='已在原工作区修改。\n<<<HANDOFF {"intent": "evidence", "next_speaker": ["BlueLake"], "claim_summary": "原工作区已改", "new_evidence": true} >>>',
                        session_id="agy-direct-1",
                        duration_seconds=0.2,
                        log_path=str(log_file),
                    )

            class DirectReviewingGpt:
                def run_turn(self, *, prompt: str, workdir: Path, mode: str, session_id: str | None, timeout_seconds: int, log_file: Path) -> AdapterResult:
                    self.prompt = prompt
                    return AdapterResult(
                        text='确认通过。\n<<<HANDOFF {"intent": "conclude", "next_speaker": [], "claim_summary": "Diff 与实测均通过", "new_evidence": true} >>>',
                        session_id="codex-direct-1",
                        duration_seconds=0.2,
                        log_path=str(log_file),
                    )

            gem = DirectEditingGemini()
            gpt = DirectReviewingGpt()
            cfg = CollabConfig(root_dir=Path(tmp) / "collab")
            orch = CollabOrchestrator(
                cfg,
                adapters=AdapterRegistry({"antigravity": gem, "codex": gpt}),
                mail_client=FakeMail(),  # type: ignore[arg-type]
                summarizer=FakeSummarizer(),  # type: ignore[arg-type]
            )
            created = await orch.create_room(
                title="Direct Repo Exec",
                topic="direct-exec",
                project_path=str(repo),
                initial_prompt="直接改原工作区",
                start_now=False,
            )
            rid = created["room"]["room_id"]
            await orch.approve_execute(
                rid,
                goal="修改 VALUE=99 并新增 added.py",
                verify_cmd='python -c "import app, added; assert app.VALUE == 99 and added.EXTRA"',
                workspace_mode="direct_repo",
            )
            await asyncio.wait_for(orch._tasks[rid], timeout=8)

            self.assertEqual(gem.workdir, str(repo))
            # No branches or commits added to main repo
            head_after = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
            branches_after = subprocess.run(["git", "-C", str(repo), "branch"], capture_output=True, text=True, check=True).stdout
            self.assertEqual(head_before, head_after)
            self.assertEqual(branches_before, branches_after)
            # Reviewer saw ONLY the delta since T=0 (VALUE=10 -> 99, not VALUE=1 -> 99, and NOT wip.txt!)
            self.assertIn("-VALUE = 10", gpt.prompt)
            self.assertIn("+VALUE = 99", gpt.prompt)
            self.assertNotIn("my-preexisting-wip", gpt.prompt)

            # Rollback must revert ONLY Gemini's delta and keep pre-existing WIP intact!
            reverted = await orch.rollback_direct_changes(rid)
            self.assertTrue(reverted["reverted"])
            self.assertEqual((repo / "app.py").read_text(encoding="utf-8"), "VALUE = 10\n")
            self.assertFalse((repo / "added.py").exists())
            self.assertEqual((repo / "wip.txt").read_text(encoding="utf-8"), "my-preexisting-wip\n")
            await orch.shutdown()

    async def test_execute_error_requeues_builder_and_start_room_recovers_empty_queue(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
            (repo / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
            subprocess.run(["git", "add", "app.py"], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)

            class FlakyBuilder:
                def __init__(self) -> None:
                    self.calls = 0

                def run_turn(self, *, prompt: str, workdir: Path, mode: str, session_id: str | None, timeout_seconds: int, log_file: Path) -> AdapterResult:
                    self.calls += 1
                    if self.calls == 1:
                        raise AdapterError("Antigravity CLI 未返回有效 response 文本（denied=McpTool）")
                    (workdir / "app.py").write_text("VALUE = 7\n", encoding="utf-8")
                    return AdapterResult(
                        text='已完成修改。\n<<<HANDOFF {"intent": "evidence", "next_speaker": ["BlueLake"], "claim_summary": "VALUE=7", "new_evidence": true} >>>',
                        session_id="agy-retry-1",
                        duration_seconds=0.1,
                        log_path=str(log_file),
                    )

            gem = FlakyBuilder()
            gpt = ScriptedAdapter(
                ['确认修改达标。\n<<<HANDOFF {"intent": "conclude", "next_speaker": [], "claim_summary": "验收通过", "new_evidence": true} >>>'],
                "codex",
            )
            cfg = CollabConfig(root_dir=Path(tmp) / "collab")
            orch = CollabOrchestrator(
                cfg,
                adapters=AdapterRegistry({"antigravity": gem, "codex": gpt}),
                mail_client=FakeMail(),  # type: ignore[arg-type]
                summarizer=FakeSummarizer(),  # type: ignore[arg-type]
            )
            created = await orch.create_room(
                title="Retry Builder",
                topic="retry-builder",
                project_path=str(repo),
                initial_prompt="重试施工",
                start_now=False,
            )
            rid = created["room"]["room_id"]
            await orch.approve_execute(
                rid,
                goal="修改 VALUE=7",
                verify_cmd='python -c "import app; assert app.VALUE == 7"',
                workspace_mode="direct_repo",
            )
            await asyncio.wait_for(orch._tasks[rid], timeout=8)

            errored = orch.get_room_detail(rid)
            self.assertEqual(errored["room"]["state"], "error")
            self.assertEqual(errored["room"]["pending_queue"], ["GreenCastle"])

            # Also simulate legacy persisted room state where pending_queue was emptied on error:
            room_obj = orch.store.load_room(rid)
            room_obj.pending_queue = []
            orch.store.save_room(room_obj)

            await orch.start_room(rid)
            await asyncio.wait_for(orch._tasks[rid], timeout=8)

            done = orch.get_room_detail(rid)
            self.assertEqual(done["room"]["phase"], "review_ready")
            self.assertEqual(done["room"]["state"], "ready_to_merge")
            self.assertEqual(gem.calls, 2)
            self.assertEqual(len(gpt.calls), 1)
            await orch.shutdown()


class WebServerApiTests(AioHTTPTestCase):
    async def get_application(self):
        self._tmp = tempfile.TemporaryDirectory()
        cfg = CollabConfig(root_dir=Path(self._tmp.name))
        self.orch = CollabOrchestrator(
            cfg,
            adapters=AdapterRegistry({"codex": ScriptedAdapter([], "c"), "antigravity": ScriptedAdapter([], "a")}),
            mail_client=FakeMail(),  # type: ignore[arg-type]
            summarizer=FakeSummarizer(),  # type: ignore[arg-type]
        )
        return create_app(self.orch)

    async def tearDownAsync(self) -> None:
        await super().tearDownAsync()
        self._tmp.cleanup()

    async def test_web_ui_and_room_endpoints_and_ws(self) -> None:
        resp = await self.client.get("/")
        self.assertEqual(resp.status, 200)
        html = await resp.text()
        self.assertIn("Agent Collab 观战台", html)

        async with self.client.ws_connect("/ws") as ws:
            created = await self.client.post(
                "/api/rooms",
                json={
                    "title": "API 测试房",
                    "topic": "api-test",
                    "project_path": self._tmp.name,
                    "initial_prompt": "先不启动，只测试创建和插话",
                    "start_now": False,
                },
            )
            self.assertEqual(created.status, 201)
            data = await created.json()
            rid = data["room"]["room_id"]
            ev = await asyncio.wait_for(ws.receive_json(), timeout=2)
            self.assertEqual(ev["room_id"], rid)

            note = await self.client.post(
                f"/api/rooms/{rid}/interject",
                json={"text": "人类补充一条批注", "target": "note"},
            )
            self.assertEqual(note.status, 200)
            sum_resp = await self.client.post(f"/api/rooms/{rid}/summarize", json={})
            self.assertEqual(sum_resp.status, 200)
            sum_data = await sum_resp.json()
            self.assertEqual(sum_data["summary"]["covered_message_seq"], 2)

            wo_md = await self.client.get(f"/api/rooms/{rid}/work_order_text")
            self.assertEqual(wo_md.status, 200)
            wo_json = await wo_md.json()
            self.assertIn("Builder=`GreenCastle`", wo_json["markdown"])

            ch = await self.client.get(f"/api/rooms/{rid}/changes")
            self.assertEqual(ch.status, 200)
            vr = await self.client.post(f"/api/rooms/{rid}/verify", json={"verify_cmd": "python -c \"print(123)\""})
            self.assertEqual(vr.status, 200)
            vr_json = await vr.json()
            self.assertTrue(vr_json["work_order"]["last_verify_result"]["passed"])

            ws_list = await self.client.get("/api/workspaces")
            self.assertEqual(ws_list.status, 200)
            chk_ok = await self.client.get(f"/api/check_workspace?path={self._tmp.name}")
            self.assertEqual(chk_ok.status, 200)
            self.assertTrue((await chk_ok.json())["is_dir"])
            bad_room = await self.client.post(
                "/api/rooms",
                json={"title": "Bad", "project_path": str(Path(self._tmp.name) / "nonexistent_dir"), "start_now": False},
            )
            self.assertEqual(bad_room.status, 400)


class StdioAndMutexTests(unittest.TestCase):
    def test_hidden_subprocess_kwargs_on_windows(self) -> None:
        import subprocess
        import sys
        from hub.adapters import _hidden_subprocess_kwargs

        kw = _hidden_subprocess_kwargs()
        if sys.platform == "win32":
            self.assertEqual(kw["creationflags"], subprocess.CREATE_NO_WINDOW)
            self.assertTrue(kw["startupinfo"].dwFlags & subprocess.STARTF_USESHOWWINDOW)

    def test_single_instance_mutex_blocks_duplicate(self) -> None:
        import ctypes
        from hub.hud import acquire_single_instance_mutex

        name = f"Local\\AgentCollabTest_{id(self)}"
        h1 = acquire_single_instance_mutex(name)
        self.assertIsNotNone(h1)
        try:
            h2 = acquire_single_instance_mutex(name)
            self.assertIsNone(h2)
        finally:
            if h1:
                ctypes.windll.kernel32.CloseHandle(h1)


if __name__ == "__main__":
    unittest.main()
