"""End-to-end tests for Local Task Node MVP guarantees."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from tasknode import board, cli, db, reconciler, runner, winproc


class LocalTaskNodeTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self._old_home = os.environ.get("TASKNODE_HOME")
        os.environ["TASKNODE_HOME"] = str(self.home)
        db.init_db()

    def tearDown(self) -> None:
        if self._old_home is None:
            os.environ.pop("TASKNODE_HOME", None)
        else:
            os.environ["TASKNODE_HOME"] = self._old_home
        self._tmp.cleanup()

    def test_full_harmless_lifecycle_and_review_idempotency(self) -> None:
        workdir = self.home / "work"
        workdir.mkdir()
        cmd = f'"{sys.executable}" -c "print(\'hello-artifact\')"'
        db.add_ticket("T-01", "无害测试单", cmd, str(workdir), owner="dot")

        res = runner.claim_and_run_once("T-01")
        self.assertIsNotNone(res)
        assert res is not None
        self.assertEqual(res["final_state"], "COMPLETED")
        self.assertEqual(res["exit_code"], 0)
        manifest = json.loads(Path(res["manifest_path"]).read_text(encoding="utf-8"))
        self.assertEqual(manifest["ticket_id"], "T-01")
        self.assertGreater(manifest["artifacts"]["stdout_log"]["bytes"], 0)
        self.assertTrue(Path(manifest["artifacts"]["stdout_log"]["path"]).read_text(encoding="utf-8").strip().endswith("hello-artifact"))

        # Gemini review sent + duplicate anchor blocked
        ok1, _ = db.record_review("T-01", "sent", "[dot][T-01][rev-1]")
        ok2, msg2 = db.record_review("T-01", "sent", "[dot][T-01][rev-1]")
        self.assertTrue(ok1)
        self.assertFalse(ok2)
        self.assertIn("幂等拦截", msg2)

        # Gemini review received -> AWAITING_DECISION -> close
        ok3, _ = db.record_review("T-01", "received", "[dot][T-01][rev-1]", summary="通过，无漏测")
        self.assertTrue(ok3)
        detail = db.get_ticket_detail("T-01")
        assert detail is not None
        self.assertEqual(detail["ticket"]["state"], "AWAITING_DECISION")

        new_state = db.record_decision("T-01", "close", note="验收通过")
        self.assertEqual(new_state, "CLOSED")

        md_path = board.write_status_markdown()
        self.assertTrue(md_path.exists())
        self.assertIn("T-01", md_path.read_text(encoding="utf-8"))

    def test_anti_double_run_concurrent_claim(self) -> None:
        workdir = self.home / "work2"
        workdir.mkdir()
        db.add_ticket("T-RACE", "并发防双跑测试", "echo ok", str(workdir))

        def try_claim(_: int):
            return db.claim_ticket("T-RACE", runner_pid=os.getpid())

        with ThreadPoolExecutor(max_workers=8) as ex:
            results = list(ex.map(try_claim, range(8)))

        winners = [r for r in results if r is not None]
        self.assertEqual(len(winners), 1, "Must allow strictly ONE claim winner")

        # Subsequent claim while RUNNING must also be blocked
        self.assertIsNone(db.claim_ticket("T-RACE"))

    def test_crash_and_pid_reuse_reconciliation(self) -> None:
        workdir = self.home / "work3"
        workdir.mkdir()
        db.add_ticket("T-CRASH", "进程指纹崩溃对账", "echo never", str(workdir))
        claimed = db.claim_ticket("T-CRASH", runner_pid=os.getpid())
        assert claimed is not None
        _, run = claimed

        # Spawn a real child process, record its real (pid, create_time)
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        try:
            ct = winproc.get_process_create_time(proc.pid)
            self.assertIsNotNone(ct)
            db.mark_run_started("T-CRASH", run["run_id"], proc.pid, ct, "", "")

            # While alive, reconciler must NOT mark it dead
            rec1 = reconciler.reconcile_all()
            self.assertEqual(rec1, [])

            # Simulate force kill / crash
            proc.kill()
            proc.wait(timeout=5)

            rec2 = reconciler.reconcile_all()
            self.assertEqual(len(rec2), 1)
            self.assertEqual(rec2[0]["ticket_id"], "T-CRASH")

            detail = db.get_ticket_detail("T-CRASH")
            assert detail is not None
            self.assertEqual(detail["ticket"]["state"], "EXITED_UNEXPECTED")
            self.assertIsNone(detail["ticket"]["active_run_id"])
            # Must NOT auto-claim again until explicitly reworked
            self.assertIsNone(db.claim_ticket("T-CRASH"))
        finally:
            if proc.poll() is None:
                proc.kill()

    def test_cli_demo_smoke(self) -> None:
        rc = cli.main(["demo", "--id", "DEMO-SMOKE"])
        self.assertEqual(rc, 0)
        rc2 = cli.main(["show", "DEMO-SMOKE"])
        self.assertEqual(rc2, 0)
        rc3 = cli.main(["status", "--json"])
        self.assertEqual(rc3, 0)


if __name__ == "__main__":
    unittest.main()
