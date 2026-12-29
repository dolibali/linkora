"""Offline return-to-caller and permission probes. No desktop actions."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import threading
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

from core import bridge, store
from core import completion
from adapters.claude.common import messaging as guest
from adapters.claude.sandboxes.manager import ClaudeManager
from adapters.codex.desktop import Codex
from mcp.tools import dispatch, instructions, invoke, tools


class CompletionTests(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(store, "STATE", Path(tmp)))
        self.caller = str(uuid4())
        self.args = dict(request_id="return01", sid=str(uuid4()), message="test", notify=True)
        self.target = "claude_manager"
        self.launch = self.enterContext(patch.object(completion, "launch"))
        self.codex = Codex()
        self.enterContext(patch.object(Codex, "__enter__", return_value=self.codex))
        for name in ("check_thread", "turns", "exchange"):
            self.enterContext(patch.object(self.codex, name))
        self.codex.turns.return_value = {"data": []}
        self.enterContext(patch.object(ClaudeManager, "prepare", return_value=[1, 2, 3]))
        self.send = self.enterContext(patch.object(ClaudeManager, "exchange",
                                                   return_value={"status": "pending"}))

    def send_async(self):
        return dispatch(self.target, self.target, "send_message", self.args, origin={"threadId": self.caller})

    def state(self):
        with closing(bridge.database()) as db:
            return db.execute("SELECT state FROM notifications WHERE id='return01'").fetchone()[0]

    def test_notification_is_opt_in_even_with_valid_metadata(self):
        for idx, (agent, meta) in enumerate(((self.target, {"threadId": self.caller}),
                                             ("codex", {"claudecode/sessionId": self.caller}))):
            self.assertIn("notify=true", instructions(agent))
            self.assertIn("wait=120", instructions(agent))
            catalog = {t["name"]: t for t in tools(agent)}
            for name in ("send_message", "create_session"):
                field = catalog[name]["inputSchema"]["properties"]["notify"]
                self.assertFalse(field["default"])
                self.assertIn("idle", field["description"])
            for explicit in (False, True):
                args = dict(self.args, request_id=f"optout{idx}{int(explicit)}", sid=str(uuid4()))
                if explicit:
                    args["notify"] = False
                else:
                    args.pop("notify")
                with patch.object(Codex, "prepare", return_value="before"), patch.object(completion, "check_origin") as check:
                    self.codex.exchange.return_value = {"status": "pending"}
                    result = dispatch(agent, agent, "send_message", args, origin=meta)
                    self.assertEqual(result["status"], "pending")
                    self.assertNotIn("notification", result)
                    check.assert_not_called()
        self.launch.assert_not_called()

    def test_inline_wait_both_ways_never_launches_a_watcher(self):
        with patch.object(Codex, "prepare", return_value="before"):
            for idx, (agent, exchange) in enumerate(((self.target, self.send), ("codex", self.codex.exchange))):
                with self.subTest(agent=agent):
                    args = dict(self.args, request_id=f"inline{idx}", wait=120)
                    args.pop("notify")
                    exchange.side_effect = [{"status":"running"}, {"status":"done", "text":"answer"}]
                    first = invoke(agent, "send_message", args)
                    self.assertIn("get_result(wait=120)", first["action"])
                    reply = invoke(agent, "get_result", dict(request_id=first["request_id"], wait=120))
                    self.assertEqual(reply["text"], "answer")
                    self.assertNotIn("action", reply)
                    sent, read = exchange.call_args_list
                    self.assertTrue(sent.args[3].endswith(args["message"]))
                    self.assertEqual((sent.args[4], read.args[3], read.args[4]), (120, None, 120))
        self.launch.assert_not_called()

    def test_unbound_new_session_with_watcher_does_not_suggest_resubmission(self):
        args = dict(request_id="return01", message="one", notify=True)
        pending = dict(request_id="return01", status="unknown", reason="awaiting_new_session",
                       delivery="unknown", action="Check get_result later. Do not resend.")
        with patch("core.session.create_session", return_value=pending) as start:
            data = dispatch(self.target, self.target, "create_session", args, origin={"threadId":self.caller})
        self.assertIn("End your turn", data["action"])
        self.assertIn("Do not resend", data["action"])
        self.assertEqual(data["notification"], "watching")
        start.assert_called_once()
        self.launch.assert_called_once_with("return01")

    def test_notice_advice_respects_dispatch_state_and_final_errors(self):
        for notice in ("sending", "expired", "failed", "unconfirmed", "queued", "delivered"):
            result = dict(status="running", notification=notice)
            with patch("core.bridge.request", return_value=result):
                data = invoke(self.target, "get_result", {"request_id":"return01"})
            self.assertNotIn("End your turn", data["action"])
            self.assertIn("No polling" if notice == "sending" else "get_result(wait=120)", data["action"])
        stop = dict(status="running", notification="watching", retryable=False, action="Stop.")
        with patch("core.bridge.request", return_value=stop):
            self.assertEqual(invoke(self.target, "get_result", {"request_id":"return01"})["action"], "Stop.")

    def test_immediate_pending_reads_back_off_and_stop_after_consumption(self):
        self.send_async()

        def poll(*args):
            if read.call_count == 3:
                with closing(store.database()) as db:
                    db.execute("UPDATE notifications SET state='consumed' WHERE id='return01'")
            return {"status": "running"}

        with patch.object(completion, "background_read", side_effect=poll) as read, \
                patch("core.completion.time.monotonic", return_value=0), patch("core.completion.time.sleep") as sleep:
            completion.worker("return01")
            self.assertEqual([c.args[0] for c in sleep.call_args_list], [1, 2])
        self.codex.exchange.assert_not_called()

    def test_require_caller_metadata_before_send(self):
        for origin in (None, {}, {"threadId": self.caller, "claudecode/sessionId": self.caller}):
            with self.assertRaisesRegex(ValueError, "notify_requires_unique_caller"):
                dispatch(self.target, self.target, "send_message", self.args, origin=origin)
        with self.assertRaisesRegex(ValueError, "invalid_tool_or_arguments"):
            invoke(self.target, "send_message", dict(self.args, origin={"threadId": self.caller}))
        with self.assertRaisesRegex(ValueError, "notify_requires_unique_caller"):
            dispatch(("codex", self.target), "codex", "send_message", dict(self.args, target="codex"), origin={"threadId": self.caller})
        for target in ("codex", "claude_manager"):
            self.assertEqual([t["name"] for t in tools(target) if "notify" in t["inputSchema"]["properties"]],
                             ["create_session", "send_message"])
        self.send.assert_not_called()
        self.launch.assert_not_called()

    def test_only_original_thread_wakes_once_and_no_reply_is_forwarded(self):
        first = self.send_async()
        self.assertEqual(first["notification"], "watching")
        self.assertIn("No polling", first["action"])
        self.assertIn("End your turn", first["action"])
        self.assertEqual(self.send.call_args.args[-1], 0)
        self.send.return_value = {"status":"done", "text":"sensitive reply"}
        self.codex.turns.side_effect = [{"data":[{"id":"prev", "status":"inProgress"}]},
                                        {"data":[{"id":"prev", "status":"completed"}]}]
        self.codex.exchange.return_value = {"status":"running", "turn":"new"}
        with patch("core.completion.time.sleep") as sleep:
            completion.worker("return01")
            completion.worker("return01")
            sleep.assert_called_once()
        self.assertEqual(self.state(), "delivered")
        self.assertTrue(self.send_async()["replayed"])
        self.launch.assert_called_once_with("return01")
        self.codex.exchange.assert_called_once()
        sid, marker, cursor, text, _ = self.codex.exchange.call_args.args
        self.assertEqual((sid, marker, cursor), (self.caller, "Claude 已完成 return01。", "prev"))
        self.assertEqual(text, marker)
        self.assertEqual([c.args[3] for c in self.send.call_args_list], ["test", None, None])
        self.assertEqual(invoke(self.target, "get_result", {"request_id":"return01"})["notification"], "delivered")

    def read(self, **opts):
        return dispatch(self.target, self.target, "get_result", dict(request_id="return01", **opts),
                        origin={"threadId": self.caller})

    def test_only_the_originating_final_read_consumes_the_notice(self):
        self.send_async()
        self.assertEqual(self.read(wait=0)["notification"], "watching")
        self.send.side_effect = lambda *a: {"status":"done", "text":"answer"}
        for meta in ({}, {"threadId":str(uuid4())}, {"threadId":self.caller, "claudecode/sessionId":self.caller}):
            data = dispatch(self.target, self.target, "get_result", {"request_id":"return01"}, origin=meta)
            self.assertEqual(data["notification"], "watching")
        self.assertEqual(self.send_async()["notification"], "watching")
        page = self.read(limit=2)
        self.assertEqual((page["notification"], page["text"], page["next_offset"]), ("consumed","an",2))
        self.assertEqual(self.read(offset=2)["text"], "swer")
        completion.worker("return01")
        self.codex.turns.assert_not_called()
        self.codex.exchange.assert_not_called()

    def test_inflight_result_beats_concurrent_completion(self):
        self.send_async()
        self.send.side_effect = lambda *a: {"status":"done", "text":"answer"}
        reading, waiting, release = threading.Event(), threading.Event(), threading.Event()
        def read(*args, **kw):
            reading.set()
            self.assertTrue(release.wait(3))
            return bridge.request(*args, **kw)
        def pause(delay):
            waiting.set()
            release.wait(3)
        with patch.object(completion, "request", side_effect=read), patch("core.completion.time.sleep", side_effect=pause), \
                ThreadPoolExecutor(2) as pool:
            foreground = pool.submit(self.read, wait=120)
            self.assertTrue(reading.wait(3))
            background = pool.submit(completion.worker, "return01")
            self.assertTrue(waiting.wait(3))
            release.set()
            self.assertEqual(foreground.result(timeout=3)["notification"], "consumed")
            background.result(timeout=3)
        self.codex.exchange.assert_not_called()
        with closing(store.database()) as db:
            self.assertFalse(db.execute("SELECT 1 FROM notification_reads").fetchone())

    def test_failed_read_releases_guard_and_stale_reader_expires(self):
        self.send_async()
        with self.assertRaisesRegex(ValueError, "session_mismatch"):
            self.read(sid=str(uuid4()))
        with closing(store.database()) as db:
            self.assertFalse(db.execute("SELECT 1 FROM notification_reads").fetchone())
            db.execute("INSERT INTO notification_reads(id,expires) VALUES('return01',0)")
        self.send.return_value = {"status":"done", "text":"ok"}
        self.codex.exchange.return_value = {"turn":"new"}
        completion.worker("return01")
        self.assertEqual(self.read()["notification"], "delivered")
        self.codex.exchange.assert_called_once()

    def test_unfinished_codex_turn_allows_read_while_waiting(self):
        self.send_async()
        self.send.return_value = {"status":"done", "text":"ok"}
        self.codex.turns.return_value = {"data":[{"id":"prev","status":"interrupted","completedAt":None}]}
        with patch("core.completion.time.sleep", side_effect=lambda _: self.read()) as pause:
            completion.worker("return01")
            pause.assert_called_once()
        self.assertEqual(self.state(), "consumed")
        self.codex.exchange.assert_not_called()
        self.codex.turns.return_value["data"][0]["completedAt"] = 123
        self.assertTrue(self.codex.notification_ready(self.caller, 1))

    def test_two_workers_only_one_can_claim(self):
        self.send_async()
        self.send.return_value = {"status":"done", "text":"ok"}
        bridge.request(self.target, request_id="return01")
        self.codex.exchange.return_value = {"turn":"new"}
        barrier = threading.Barrier(2)
        def ready(*args):
            barrier.wait(3)
            return True
        with patch.object(self.codex, "notification_ready", side_effect=ready), \
                patch.object(self.codex, "notify", return_value="delivered") as notify, ThreadPoolExecutor(2) as pool:
            list(pool.map(completion.worker, ["return01"] * 2))
            notify.assert_called_once_with(self.caller, "Claude 已完成 return01。")
        self.assertEqual(self.state(), "delivered")

    def test_reverse_long_read_uses_original_claude_tool_id(self):
        meta = {"claudecode/toolUseId":"toolu_123456"}
        self.codex.exchange.side_effect = [{"status":"pending"}, {"status":"done","text":"ok"}]
        with patch.object(Codex, "prepare", return_value="prev"), \
                patch.object(ClaudeManager,"notification_origin",return_value=self.caller) as resolve, \
                patch.object(ClaudeManager,"notify") as notify:
            dispatch("codex","codex","send_message",self.args,origin=meta)
            result = dispatch("codex","codex","get_result",{"request_id":"return01"},origin=meta)
            resolve.assert_called_with(meta, "get_result", "return01")
            self.assertEqual(result["notification"], "consumed")
            completion.worker("return01")
            notify.assert_not_called()

    def test_unverifiable_origin_never_swallows_a_notice_or_loses_the_read(self):
        self.send_async()
        self.send.return_value = {"status":"failed", "reason":"turn_interrupted", "delivery":"received"}
        meta = {"claudecode/toolUseId":"toolu_123456"}
        with patch.object(ClaudeManager, "notification_origin", side_effect=ValueError("ambiguous")):
            data = dispatch(self.target,self.target,"get_result",{"request_id":"return01"},origin=meta)
        self.assertEqual((data["status"], self.state()), ("failed", "watching"))
        self.assertEqual(self.read()["notification"], "consumed")
        completion.worker("return01")
        self.codex.exchange.assert_not_called()

    def test_reverse_busy_preflight_can_be_consumed_without_delivery(self):
        meta = {"claudecode/sessionId":self.caller}
        self.codex.exchange.side_effect = [{"status":"pending"}, {"status":"done","text":"ok"},
                                           {"status":"done","text":"ok"}]
        def ready(*args):
            dispatch("codex","codex","get_result",{"request_id":"return01"},origin=meta)
            return True
        with patch.object(Codex,"prepare",return_value="prev"), \
                patch.object(ClaudeManager,"notification_origin",return_value=self.caller), \
                patch.object(ClaudeManager,"notification_ready",side_effect=ready), \
                patch.object(ClaudeManager,"notify") as notify, patch("core.completion.time.sleep"):
            dispatch("codex","codex","send_message",self.args,origin=meta)
            completion.worker("return01")
            self.assertEqual(self.state(), "consumed")
            notify.assert_not_called()

    def test_reverse_wakes_once_if_busy_between_check_and_send(self):
        self.codex.exchange.side_effect = [{"status":"pending"}, {"status":"done","text":"ok"},
                                           {"status":"done","text":"ok"}]
        with patch.object(Codex,"prepare",return_value="prev"), \
                patch.object(ClaudeManager,"notification_origin",return_value=self.caller), \
                patch.object(ClaudeManager,"notification_ready",return_value=True), \
                patch.object(ClaudeManager,"notify",side_effect=["busy_before_send","delivered"]) as notify:
            dispatch("codex","codex","send_message",self.args,origin={"claudecode/sessionId":self.caller})
            completion.worker("return01")
            completion.worker("return01")
            self.assertEqual((self.state(), notify.call_count), ("delivered", 2))

    def test_sandbox_restart_only_retries_reads_and_notifies_once(self):
        from core.errors import LaunchIssue
        self.send_async()
        self.send.side_effect = [LaunchIssue("sandbox", "sandbox_not_running", "offline"),
                                 {"status": "failed", "reason": "turn_interrupted", "delivery": "received"}]
        with patch("core.bridge.time.sleep") as sleep, patch.object(completion, "receipt", return_value="delivered") as wake:
            completion.worker("return01")
            completion.worker("return01")
            sleep.assert_called_once_with(2)
            wake.assert_called_once_with(self.codex, self.caller, "return01", self.target, "failed")
        self.assertEqual(self.state(), "delivered")
        self.assertEqual(invoke(self.target, "get_result", {"request_id": "return01"})["reason"], "turn_interrupted")
        self.assertEqual([c.args[3] for c in self.send.call_args_list], ["test", None, None])

    def test_exhausted_read_can_restore_only_the_unsent_watch(self):
        self.send_async()
        self.send.side_effect = RuntimeError("manager_timeout")
        with patch("core.bridge.time.sleep"), patch.object(completion, "receipt") as wake:
            completion.worker("return01")
            wake.assert_not_called()
        self.assertEqual(self.state(), "failed")
        self.send.side_effect = None
        self.send.return_value = {"status":"running"}
        for _ in range(2):
            data = invoke(self.target, "get_result", {"request_id":"return01", "wait":0})
            self.assertEqual(data["notification"], "watching")
        self.assertEqual(self.launch.call_count, 2)
        self.send.return_value = {"status":"done", "text":"final"}
        with patch.object(completion, "receipt", return_value="delivered") as wake:
            completion.worker("return01")
            completion.worker("return01")
            wake.assert_called_once_with(self.codex, self.caller, "return01", self.target, "done")
        self.assertEqual([c.args[3] for c in self.send.call_args_list if c.args[3]], ["test"])

    def test_watch_ignores_stale_failure_after_recovery(self):
        self.send_async()
        def read(*args):
            if self.send.call_count == 1:
                self.send.return_value = {"status":"running"}
                bridge.request(self.target, request_id="return01", wait=0)
                return {"status":"failed"}
            self.send.return_value = {"status":"done", "text":"final"}
            return bridge.request(self.target, request_id="return01", wait=0)
        with patch.object(completion, "background_read", side_effect=read), \
                patch.object(completion, "receipt", return_value="delivered") as wake:
            completion.worker("return01")
            wake.assert_called_once_with(self.codex, self.caller, "return01", self.target, "done")

    def test_ambiguous_read_never_retries_or_wakes(self):
        self.send_async()
        self.send.side_effect = ValueError("transcript_changed")
        with patch("core.bridge.time.sleep") as sleep, patch.object(completion, "receipt") as wake:
            completion.worker("return01")
            sleep.assert_not_called()
            wake.assert_not_called()
        self.assertEqual(self.state(), "unconfirmed")

    def test_queue_uncertainty_never_requeues(self):
        self.send_async()
        self.send.return_value = {"status":"done", "text":"ok"}
        self.codex.turns.return_value = {"data":[]}
        self.codex.exchange.side_effect = TimeoutError()
        completion.worker("return01")
        completion.worker("return01")
        self.codex.exchange.assert_called_once()
        self.assertEqual(self.state(), "unconfirmed")

    def test_result_ready_inline_does_not_start_worker(self):
        self.send.return_value = {"status":"done", "text":"ok"}
        self.assertEqual(self.send_async()["text"],"ok")
        self.launch.assert_not_called()

    def test_abandoned_task_does_not_wake(self):
        self.send_async()
        store.abandon(self.target,"return01")
        completion.worker("return01")
        self.assertEqual(self.state(), "cancelled")
        self.codex.exchange.assert_not_called()

    def test_worker_error_preserves_first_send(self):
        self.launch.side_effect = OSError()
        result = self.send_async()
        self.assertEqual(result["status"], "pending")
        self.assertEqual(self.state(),"failed")
        self.assertTrue(self.send_async()["replayed"])
        self.launch.assert_called_once()

    def test_create_arms_only_once(self):
        def start(ticket, stack, meta, marker, text, model, effort):
            ticket.arm(sid=self.args["sid"])
            return {"status":"pending","sid":self.args["sid"]}
        args = {k:v for k,v in self.args.items() if k != "sid"}
        with patch.object(ClaudeManager, "start",side_effect=start) as create:
            for _ in range(2):
                dispatch(self.target, self.target, "create_session", args, origin={"threadId": self.caller})
            create.assert_called_once()
        self.launch.assert_called_once_with("return01")

    def test_probe_is_explicit_and_reports_caller_permission_independently(self):
        with patch.object(Codex, "probe",return_value="running"), patch(
                "adapters.gui.permissions",return_value={"accessibility":"denied"}) as ax:
            invoke("codex","list_agents",{})
            ax.assert_not_called()
            row = invoke("codex","list_agents",{"probe":True})["agents"][0]
            self.assertEqual((row["state"], row["accessibility"]), ("running","denied"))

    def test_reverse_routes_to_original_claude_not_selected_thread(self):
        self.codex.turns.return_value = {"data":[]}
        self.codex.exchange.side_effect = [{"status":"pending"},
                                           {"status":"done","turn":"turn","text":"secret response"}]
        args = dict(self.args, sid=str(uuid4()))
        with patch.object(Codex, "prepare", return_value="before"), \
                patch.object(ClaudeManager,"notification_origin",return_value=self.caller) as resolve, \
                patch.object(ClaudeManager, "notification_ready", return_value=True), \
                patch.object(ClaudeManager,"notify",return_value="delivered") as notify:
            meta = {"claudecode/toolUseId":"toolu_123456"}
            result = dispatch("codex","codex","send_message",args,origin=meta)
            self.assertEqual(result["notification"], "watching")
            resolve.assert_called_once_with(meta,"send_message","return01")
            completion.worker("return01")
            completion.worker("return01")
            self.assertEqual(self.state(),"delivered")
            notify.assert_called_once()
            self.assertEqual(notify.call_args.args[:2], (self.caller,"Codex 已完成 return01。"))
            self.assertNotIn("secret", notify.call_args.args[-1])

    def test_reverse_without_verified_sender_does_not_send(self):
        with patch.object(ClaudeManager, "notification_origin",side_effect=ValueError("ambiguous")):
            with self.assertRaisesRegex(ValueError,"ambiguous"):
                dispatch("codex","codex","send_message",self.args,origin={"claudecode/toolUseId":"toolu_test"})
        self.codex.exchange.assert_not_called()
        self.launch.assert_not_called()

    def test_first_turn_failure_notifies_once(self):
        self.send_async()
        with closing(bridge.database()) as db:
            db.execute("UPDATE tickets SET state='failed'")
            db.execute("UPDATE notifications SET origin=?", (self.caller,))  # legacy UUID
        self.codex.turns.return_value = {"data":[]}
        self.codex.exchange.return_value = {"status":"pending"}
        completion.worker("return01")
        self.assertEqual(self.state(), "queued")
        self.assertEqual("Claude 执行失败 return01。", self.codex.exchange.call_args.args[3])
        self.codex.exchange.assert_called_once()

    def test_reverse_unknown_dispatch_cannot_be_redirected(self):
        self.send_async()
        with closing(bridge.database()) as db:
            db.execute("UPDATE notifications SET origin=?", ("claude_manager:"+self.caller,))
        completion.worker("return01")
        self.assertEqual(self.state(), "unconfirmed")
        self.codex.exchange.assert_not_called()

    def test_open_tool_id_is_exact_and_consumed_calls_are_rejected(self):
        import json
        f = store.STATE / "test.jsonl"
        key = "toolu_Test132"
        def block(kind, **fields):
            return json.dumps({"sessionId":self.caller, "entrypoint":"claude-desktop", "type":kind,
                               "message":{"content":[fields]}})+"\n"
        call = block("assistant", type="tool_use", name="mcp__linkora__send_message",
                     id=key,input=self.args)
        f.write_text("x"*90000+"\n"+call)
        def matches(sid=self.caller, tool="send_message", rid="return01"):
            return guest.owns_call(f,sid,key,tool,rid)
        self.assertTrue(matches())
        self.assertFalse(matches(str(uuid4())))
        self.assertFalse(matches(tool="create_session"))
        self.assertFalse(matches(rid="other01"))
        f.write_text(call + block("user", type="tool_result", tool_use_id=key))
        self.assertFalse(matches())
        f.write_text(block("assistant", type="tool_use", name="mcp__linkora__get_result",
                           id=key,input={"request_id":"return01"}))
        self.assertTrue(matches(tool="get_result"))
        self.assertFalse(matches())

    def test_only_unique_open_call_can_resolve_a_busy_sender(self):
        row = dict(sessionId=self.caller, status="busy", messagingSocketPath="peer", peerProtocol=1)
        other = dict(row, sessionId=str(uuid4()))
        req = dict(tool="send_message", request_id="return01", tool_id="toolu_Test132")
        with patch.object(guest, "resolve", return_value=[row, other]), \
                patch.object(guest, "transcript", side_effect=lambda sid: sid), \
                patch.object(guest, "owns_call", return_value=True) as match, patch.object(guest.time, "sleep"):
            with self.assertRaisesRegex(ValueError, "unique_claude"):
                guest.origin(req)
            match.side_effect = [False, False, False, True]
            self.assertEqual(guest.origin(req), {"sid":other["sessionId"]})
            match.side_effect = None
            match.return_value = False
            with self.assertRaisesRegex(ValueError, "unique_claude"):
                guest.origin(req)

    def test_busy_claude_waits_for_the_same_process_before_sending(self):
        import json
        busy = dict(sessionId=self.caller, pid=404, procStart=123, messagingSocketPath="peer",
                    entrypoint="claude-desktop", status="busy")
        req = dict(sid=self.caller, wait=120)
        folder = store.STATE / "sessions"
        folder.mkdir()
        state = folder / "404.json"
        with patch.object(guest, "HOME", store.STATE), patch.object(guest, "resolve", return_value=[busy]), \
                patch.object(guest.time, "sleep"), patch.object(guest,"transcript",return_value=state), \
                patch.object(guest, "watch", return_value={"status":"delivered"}) as deliver:
            state.write_text(json.dumps(dict(busy,status="idle",procStart=999)))
            with self.assertRaisesRegex(ValueError, "session_changed"):
                guest.notify(req)
            deliver.assert_not_called()
            state.write_text(json.dumps(dict(busy,status="idle")))
            self.assertEqual(guest.notify(req), {"status":"delivered"})
            deliver.assert_called_once()

    def test_busy_codex_queue_does_not_switch_desktop(self):
        client = Codex()
        with patch("adapters.codex.desktop.open_app") as wake, patch.object(client, "turns", return_value={
                "data": [{"id":"existing", "status":"inProgress"}]}):
            client.exchange(self.caller, "[test]", "existing", None, 0)
            wake.assert_not_called()
