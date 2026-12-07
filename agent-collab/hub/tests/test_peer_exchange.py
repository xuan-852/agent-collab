"""Mechanism tests: mid-work questions, ownership, recovery and real child cleanup."""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from hub.adapters import AdapterError, AdapterRegistry, AdapterResult, _execute, CodexAdapter
from hub.adapters import CpuGate
from hub.config import CollabConfig
from hub.orchestrator import CollabOrchestrator
from hub.peer_exchange import ExchangeError, ExchangeStore
from hub.room_store import RoomStore
from aiohttp.test_utils import AioHTTPTestCase
from hub.server import create_app
from test_adapters_and_orchestrator import FakeMail, FakeSummarizer, ScriptedAdapter


class ExchangeStorageTests(unittest.TestCase):
    def test_cpu_gate_requires_two_high_samples_and_resets_after_low(self):
        gate=CpuGate((0,0,0))
        self.assertFalse(gate.observe((10,100,0)))
        self.assertFalse(gate.observe((100,200,0)))
        self.assertFalse(gate.observe((110,300,0)))
        self.assertTrue(gate.observe((120,400,0)))
    def test_message_sequences_remain_unique_under_threads(self):
        from concurrent.futures import ThreadPoolExecutor
        with tempfile.TemporaryDirectory() as tmp:
            s=RoomStore(Path(tmp))
            def append(i):return s.append_message('r',sender='BlueLake',role='peer',intent='question',body=str(i))['seq']
            with ThreadPoolExecutor(max_workers=8) as pool:
                ids=list(pool.map(append,range(40)))
            self.assertEqual(sorted(ids),list(range(1,41)))
            self.assertEqual(len(s.load_messages('r')),40)
    def test_duplicate_conflict_budget_and_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            s = ExchangeStore(Path(tmp) / "state.sqlite3")
            q = dict(request_id="q1", recipient="GreenCastle", question="哪种交互更清楚？", evidence=["README.md@abc"])
            first, created = s.create("room", "BlueLake", q, 1)
            self.assertTrue(created)
            self.assertFalse(s.create("room", "BlueLake", q, 1)[1])
            with self.assertRaises(ExchangeError):
                s.create("room", "BlueLake", {**q, "question": "another question"}, 1)
            with self.assertRaises(ExchangeError):
                s.create("room", "BlueLake", {**q, "request_id": "q2"}, 1)
            self.assertTrue(s.transition("room", "q1", "running"))
            rid = s.start_run("room", "GreenCastle", "consultation", "readonly", {})
            s.recover()
            self.assertEqual(s.get("room", "q1")["status"], "interrupted")
            self.assertEqual(s.runs("room")[0]["status"], "interrupted")
            self.assertFalse(s.transition("room", "q1", "replied", reply="late result"))
            self.assertEqual(s.runs("room")[0]["id"], rid)

    def test_delivery_retry_is_bounded_and_restart_safe(self):
        with tempfile.TemporaryDirectory() as tmp:
            s = ExchangeStore(Path(tmp) / "state.sqlite3")
            s.enqueue_mail("r", 1, {"idempotency_key": "r-1"})
            self.assertTrue(s.claim_mail("r", 1))
            self.assertFalse(s.claim_mail("r", 1))
            s.recover()  # Crash after dispatch: same remote idempotency key is retried.
            self.assertTrue(s.claim_mail("r", 1))
            s.mail_result("r", 1, error="offline")
            self.assertTrue(s.claim_mail("r", 1))
            s.mail_result("r", 1, error="offline")
            self.assertFalse(s.claim_mail("r", 1))
            self.assertEqual(s.mail_status("r")[0]["attempts"], 3)

    def test_path_guard_and_single_hub_owner(self):
        with tempfile.TemporaryDirectory() as tmp:
            a, b = RoomStore(Path(tmp)), RoomStore(Path(tmp))
            with self.assertRaises(ValueError):
                a.room_dir("../outside")
            a.acquire_owner()
            try:
                with self.assertRaises(RuntimeError):
                    b.acquire_owner()
            finally:
                a.release_owner()
            b.acquire_owner(); b.release_owner()

    def test_partial_codex_output_is_not_a_completed_turn(self):
        raw = '\n'.join([json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "partial"}}),
                         json.dumps({"type": "turn.failed", "error": {"message": "transport failed"}})])
        self.assertEqual(CodexAdapter.parse_jsonl(raw)[3], "transport failed")


class MidWorkQuestionTests(unittest.IsolatedAsyncioTestCase):
    async def test_cancelled_mail_flush_is_joined_before_state_is_closed(self):
        entered, finish = threading.Event(), threading.Event()
        class SlowMail(FakeMail):
            def send_message(self, **kwargs):
                entered.set()
                finish.wait(3)
                return super().send_message(**kwargs)
        with tempfile.TemporaryDirectory() as tmp:
            orch=CollabOrchestrator(CollabConfig(root_dir=Path(tmp)),adapters=AdapterRegistry({}),mail_client=SlowMail(),summarizer=FakeSummarizer())
            d=await orch.create_room(title='flush',topic='test',project_path=tmp,initial_prompt='',start_now=False)
            room=orch.store.load_room(d['room']['room_id'])
            task=asyncio.create_task(orch._send_mail(room,sender_name='BlueLake',recipients=['GreenCastle'],subject='flush',body_md='test',seq=1))
            for _ in range(100):
                if entered.is_set():break
                await asyncio.sleep(.01)
            try:
                self.assertTrue(entered.is_set())
                task.cancel();await asyncio.sleep(.02)
                self.assertFalse(task.done())
            finally:
                finish.set()
            with self.assertRaises(asyncio.CancelledError):await task
            await orch.shutdown()
            self.assertEqual(orch.exchanges.mail_status(room.room_id)[0]['status'],'sent')

    async def test_incoming_mail_wakes_peer_without_echo_or_old_message_replay(self):
        from hub.peer_exchange import now
        with tempfile.TemporaryDirectory() as tmp:
            colleague=ScriptedAdapter(['答复：请先保留用户的原意。\n<<<HANDOFF {"intent":"conclude","next_speaker":[]} >>>'],'agy')
            orch=CollabOrchestrator(CollabConfig(root_dir=Path(tmp)),adapters=AdapterRegistry({'antigravity':colleague}),mail_client=FakeMail(),summarizer=FakeSummarizer())
            d=await orch.create_room(title='mail wake',topic='test',project_path=tmp,initial_prompt='',start_now=False,peer_exchange_enabled=True)
            room=orch.store.load_room(d['room']['room_id']);rid=room.room_id
            messages=[dict(id=1,thread_id=room.thread_id,created_ts='2020-01-01T00:00:00Z',**{'from':'BlueLake'},body_md='old'),
                      dict(id=2,thread_id=room.thread_id,created_ts=now(),**{'from':'BlueLake'},body_md='请核对界面是否清楚'),
                      dict(id=3,thread_id=room.thread_id,created_ts=now(),**{'from':'GreenCastle'},body_md=f'copy <!-- collab-origin:{rid}:seq:1 -->')]
            await orch.import_peer_mail(rid,messages)
            await asyncio.gather(*list(orch._exchange_tasks.values()))
            await orch.import_peer_mail(rid,messages)
            self.assertEqual(len(colleague.calls),1)
            self.assertEqual(colleague.calls[0]['mode'],'readonly')
            record=orch.exchanges.get(rid,'mail-2')
            self.assertEqual(record['status'],'replied');self.assertNotIn('HANDOFF',record['reply'])
            self.assertEqual(orch.store.load_room(rid).state,'idle')
            self.assertFalse(orch.get_room_detail(rid)['runtime_status']['execution_authorized'])
            room=orch.store.load_room(rid);room.phase='review_ready';room.state='ready_to_merge';room.work_order={'goal':'already approved','baseline_ref':'keep'};orch.store.save_room(room)
            await orch.import_peer_mail(rid,[dict(id=4,thread_id=room.thread_id,created_ts=now(),**{'from':'BlueLake'},body_md='待验收阶段仍可只读咨询吗？')])
            await asyncio.gather(*list(orch._exchange_tasks.values()))
            self.assertEqual(len(colleague.calls),2)
            self.assertEqual(orch.store.load_room(rid).state,'ready_to_merge')
            self.assertEqual(colleague.calls[-1]['mode'],'readonly')
            await orch.shutdown()

    async def test_builder_conclusion_requires_a_different_reviewer(self):
        with tempfile.TemporaryDirectory() as tmp:
            builder=ScriptedAdapter(['自测完成。\n<<<HANDOFF {"intent":"conclude","next_speaker":[]} >>>'],'codex')
            reviewer=ScriptedAdapter(['我已独立核对，交用户审看。\n<<<HANDOFF {"intent":"conclude","next_speaker":[]} >>>'],'agy')
            orch=CollabOrchestrator(CollabConfig(root_dir=Path(tmp)),adapters=AdapterRegistry({'codex':builder,'antigravity':reviewer}),mail_client=FakeMail(),summarizer=FakeSummarizer())
            d=await orch.create_room(title='roles',topic='test',project_path=tmp,initial_prompt='',start_now=False)
            rid=d['room']['room_id']
            with self.assertRaises(AdapterError):await orch.accept_direct_changes(rid)
            await orch.approve_execute(rid,goal='只做此测试的模拟工作',builder='BlueLake',reviewer='GreenCastle')
            await orch._tasks[rid]
            self.assertEqual(len(reviewer.calls),1)
            self.assertEqual(reviewer.calls[0]['mode'],'readonly')
            self.assertEqual(orch.store.load_room(rid).state,'ready_to_merge')
            await orch.shutdown()

    async def test_stop_signals_worker_before_returning(self):
        with tempfile.TemporaryDirectory() as tmp:
            entered=threading.Event();exited=threading.Event()
            class Waiting:
                def run_turn(self,*,cancel_event=None,**kwargs):
                    entered.set()
                    while not cancel_event.is_set():time.sleep(.01)
                    exited.set();raise AdapterError('cancelled',code='cancelled')
            orch=CollabOrchestrator(CollabConfig(root_dir=Path(tmp)),adapters=AdapterRegistry({'codex':Waiting()}),mail_client=FakeMail(),summarizer=FakeSummarizer())
            d=await orch.create_room(title='stop',topic='test',project_path=tmp,initial_prompt='run')
            for _ in range(100):
                if entered.is_set():break
                await asyncio.sleep(.01)
            self.assertTrue(entered.is_set())
            await orch.stop_room(d['room']['room_id'])
            self.assertTrue(exited.is_set())
            self.assertEqual(orch.store.load_room(d['room']['room_id']).state,'stopped')
            self.assertEqual(orch.exchanges.runs(d['room']['room_id'])[0]['status'],'cancelled')
            await orch.shutdown()

    async def test_both_nodes_can_ask_without_human_relay_or_losing_their_work(self):
        for first_name in ("BlueLake", "GreenCastle"):
            with self.subTest(first=first_name), tempfile.TemporaryDirectory() as tmp:
                loop = asyncio.get_running_loop()
                replies, modes, environments = [], [], []
                other = "GreenCastle" if first_name == "BlueLake" else "BlueLake"
                orch = None

                class Worker:
                    def run_turn(self, *, extra_env=None, **kwargs):
                        env = extra_env
                        environments.append(dict(env))
                        token, room = env['COLLAB_PEER_TOKEN'], env['COLLAB_PEER_ROOM']
                        data = dict(request_id="midwork", recipient=other, question="请检查是否误解用户", context="已经写好后端，仍保留前端分歧", evidence=["hub/server.py"])
                        a = asyncio.run_coroutine_threadsafe(orch.submit_peer_question(token, room, data), loop).result(3)
                        b = asyncio.run_coroutine_threadsafe(orch.submit_peer_question(token, room, data), loop).result(3)
                        assert a['id'] == b['id']
                        async def poll():
                            for _ in range(100):
                                rec = orch.get_peer_question(token, room, "midwork")
                                if rec['status'] == 'replied': return rec
                                await asyncio.sleep(.01)
                            raise TimeoutError('no peer answer')
                        replies.append(asyncio.run_coroutine_threadsafe(poll(), loop).result(3))
                        return AdapterResult('已收到同事不同意见，保留原工作。\n<<<HANDOFF {"intent":"conclude","next_speaker":[]} >>>', 'worker-session', .1)

                class Colleague:
                    def run_turn(self, *, extra_env=None, **kwargs):
                        modes.append((kwargs['mode'], kwargs['session_id'], extra_env))
                        return AdapterResult('建议将真实授权状态置于摘要前，并保留不同意见。', 'independent-consult', .1)

                workers = {first_name: Worker(), other: Colleague()}
                orch = CollabOrchestrator(CollabConfig(root_dir=Path(tmp)),
                    adapters=AdapterRegistry({'codex': workers['BlueLake'], 'antigravity': workers['GreenCastle']}),
                    mail_client=FakeMail(), summarizer=FakeSummarizer())
                d = await orch.create_room(title='midwork', topic='test', project_path=tmp, initial_prompt='自主工作并向同事咨询',
                                          peer_exchange_enabled=True, first_speaker=first_name)
                room = d['room']['room_id']
                await asyncio.wait_for(orch._tasks[room], 5)
                self.assertEqual(orch.store.load_room(room).state, 'converged')
                self.assertEqual(len(replies), 1)
                self.assertEqual(modes, [('readonly', None, {})])
                self.assertEqual(len(orch.exchanges.list(room)), 1)
                self.assertEqual(len(orch.exchanges.runs(room)), 2)
                with self.assertRaises(PermissionError):
                    orch.peer_identity(environments[0]['COLLAB_PEER_TOKEN'])
                public = json.dumps(orch.get_room_detail(room), ensure_ascii=False)
                self.assertNotIn(environments[0]['COLLAB_PEER_TOKEN'], public)
                self.assertFalse(orch.get_room_detail(room)['runtime_status']['execution_authorized'])
                await orch.shutdown()

    async def test_pause_disable_and_scope_do_not_grant_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            orch = CollabOrchestrator(CollabConfig(root_dir=Path(tmp)), adapters=AdapterRegistry({}), mail_client=FakeMail(), summarizer=FakeSummarizer())
            d = await orch.create_room(title='scope', topic='test', project_path=tmp, initial_prompt='', start_now=False)
            rid = d['room']['room_id']
            orch._capabilities['test-token'] = {'room': rid, 'peer': 'BlueLake', 'run_id': 'test-run'}
            with self.assertRaises(ExchangeError):
                await orch.submit_peer_question('test-token', rid, dict(recipient='GreenCastle', question='q'))
            await orch.update_settings(rid, peer_exchange_enabled=True)
            r = orch.store.load_room(rid); r.state='running'; orch.store.save_room(r)
            for data in [dict(recipient='BlueLake', question='q'), dict(recipient='Unknown', question='q'), dict(recipient='GreenCastle', question='q', mode='worktree')]:
                with self.assertRaises(ExchangeError):
                    await orch.submit_peer_question('test-token', rid, data)
            with self.assertRaises(PermissionError):
                await orch.submit_peer_question('test-token', 'another-room', dict(recipient='GreenCastle', question='q'))
            self.assertEqual(orch.store.load_room(rid).mode, 'readonly')
            await orch.shutdown()

    async def test_restart_pauses_instead_of_replaying_builder(self):
        with tempfile.TemporaryDirectory() as tmp:
            orch = CollabOrchestrator(CollabConfig(root_dir=Path(tmp)), adapters=AdapterRegistry({}), mail_client=FakeMail(), summarizer=FakeSummarizer())
            d = await orch.create_room(title='recovery', topic='test', project_path=tmp, initial_prompt='', start_now=False)
            rid = d['room']['room_id'];r=orch.store.load_room(rid);r.state='running';r.phase='execute';r.active_speaker='BlueLake';r.work_order={'goal':'approved','baseline_ref':'preserve-me'};orch.store.save_room(r)
            await orch.start_background_watchers()
            r=orch.store.load_room(rid)
            self.assertEqual(r.state, 'paused');self.assertEqual(r.pending_queue, ['BlueLake'])
            self.assertEqual(r.work_order['baseline_ref'], 'preserve-me')
            self.assertEqual(orch._tasks, {})
            self.assertTrue(orch.get_room_detail(rid)['runtime_status']['execution_authorized'])
            await orch.shutdown()


class OwnedProcessTests(unittest.TestCase):
    def test_cancellation_reaps_owned_process_tree(self):
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as tmp:
            marker=Path(tmp)/'child-pid.txt'
            script="import subprocess,sys,time,pathlib; p=subprocess.Popen([sys.executable,'-c','import time;time.sleep(30)'], creationflags="+('134217728' if os.name=='nt' else '0')+");pathlib.Path(sys.argv[1]).write_text(str(p.pid));time.sleep(30)"
            cancel=threading.Event();errors=[]
            def run():
                with patch('hub.adapters._cpu_times',return_value=None):
                    try:_execute([sys.executable,'-c',script,str(marker)],prompt='',workdir=tmp,timeout=10,cancel_event=cancel)
                    except AdapterError as e:errors.append(e.code)
            t=threading.Thread(target=run);t.start()
            until=time.monotonic()+5
            while not marker.exists() and time.monotonic()<until:time.sleep(.02)
            self.assertTrue(marker.exists());pid=int(marker.read_text());cancel.set();t.join(5)
            self.assertFalse(t.is_alive());self.assertEqual(errors,['cancelled'])
            if os.name=='nt':
                import ctypes
                handle=ctypes.windll.kernel32.OpenProcess(0x1000,False,pid)
                if handle:
                    code=ctypes.c_ulong();ctypes.windll.kernel32.GetExitCodeProcess(handle,ctypes.byref(code));ctypes.windll.kernel32.CloseHandle(handle)
                    self.assertNotEqual(code.value,259)


class PeerHttpTests(AioHTTPTestCase):
    async def get_application(self):
        self.temp=tempfile.TemporaryDirectory()
        self.peer=ScriptedAdapter(['真实授权信息应与模型摘要分开。'],'agy')
        self.orch=CollabOrchestrator(CollabConfig(root_dir=Path(self.temp.name)),adapters=AdapterRegistry({'antigravity':self.peer}),mail_client=FakeMail(),summarizer=FakeSummarizer())
        return create_app(self.orch)

    async def tearDownAsync(self):
        await super().tearDownAsync()
        self.temp.cleanup()

    async def test_auth_scope_and_idempotence_over_http(self):
        d=await self.orch.create_room(title='http',topic='test',project_path=self.temp.name,initial_prompt='',start_now=False,peer_exchange_enabled=True)
        rid=d['room']['room_id'];r=self.orch.store.load_room(rid);r.state='running';self.orch.store.save_room(r)
        self.orch._capabilities['active-token']={'room':rid,'peer':'BlueLake','run_id':'external-test'}
        url=f'/api/rooms/{rid}/peer-questions';payload={'request_id':'http-q','recipient':'GreenCastle','question':'哪个状态更准确？'}
        response=await self.client.post(url,json=payload);self.assertEqual(response.status,403)
        headers={'Authorization':'Bearer active-token'}
        response=await self.client.post(url,json=payload,headers=headers);self.assertEqual(response.status,200)
        for _ in range(100):
            response=await self.client.get(url+'/http-q',headers=headers);record=await response.json()
            if record['status']=='replied':break
            await asyncio.sleep(.01)
        self.assertEqual(record['status'],'replied')
        response=await self.client.post(url,json=payload,headers=headers);self.assertEqual(response.status,200)
        self.assertEqual(len(self.peer.calls),1)
        response=await self.client.post(url,json={**payload,'question':'changed'},headers=headers);self.assertEqual(response.status,409)
        response=await self.client.post(f'/api/rooms/{rid}/execute',json={'goal':'escalate'},headers=headers);self.assertEqual(response.status,403)
        response=await self.client.get(url+'/http-q',headers={'Authorization':'Bearer expired'});self.assertEqual(response.status,403)


if __name__ == '__main__':unittest.main()
