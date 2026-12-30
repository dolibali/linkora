"""No app, network, user state or live credentials required."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from adapters.claude.common import messaging
from adapters.claude.common.desktop import DesktopAdapter
from adapters.claude.sandboxes.manager import ClaudeManager
from adapters.codex.common import steering
from adapters.codex.desktop import Codex
from core import bridge, completion, outbox, store
from mcp.tools import invoke


class OutboxTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory(dir="/tmp")))
        self.enterContext(patch.object(store, "STATE", root))
        self.db = self.enterContext(closing(store.database()))
        self.sid = str(uuid4())
        self.enterContext(patch("adapters.codex.common.shared.endpoint", return_value=None))
        self.caller = Mock()
        self.enterContext(patch.object(Codex, "__enter__", return_value=self.caller))
        self.launch = self.enterContext(patch.object(completion, "launch"))
        self.prepare = self.enterContext(patch.object(ClaudeManager, "prepare", return_value=[1, 2, 3]))
        self.exchange = self.enterContext(patch.object(ClaudeManager, "exchange", return_value={"status": "pending"}))

    def send(self, rid, **kw):
        return bridge.request("claude_manager", sid=self.sid, request_id=rid, message="body-" + rid, wait=0, **kw)

    def drain(self, rid):
        outbox.run_queued("claude_manager", rid, "body-" + rid, None, None, None)

    def test_fifo_and_independent_receipts(self):
        self.send("task001")
        result = self.send("task002")
        self.assertEqual(result["status"], "queued")
        self.assertTrue(self.send("task002")["replayed"])
        self.assertEqual(self.send("task003")["status"], "queued")
        self.assertEqual(self.launch.call_count, 2)
        self.assertEqual(self.exchange.call_count, 1)
        with self.assertRaisesRegex(ValueError, "conflict"):
            bridge.request("claude_manager", sid=self.sid, request_id="task002", message="changed")
        self.exchange.side_effect = lambda *a: {"status": "pending"} if a[3] else {"status": "done", "text": "result"}
        self.drain("task002")
        self.drain("task003")
        self.drain("task003")
        sent = [call.args[3] for call in self.exchange.call_args_list if call.args[3]]
        self.assertEqual(sent, ["body-task001", "body-task002", "body-task003"])
        self.assertEqual([r["request_id"] for r in store.pending("claude_manager")], ["task003"])
        self.assertNotIn(b"body-task", (store.STATE / "requests.db").read_bytes())

    def test_busy_expiry_abandon_and_limit(self):
        self.prepare.side_effect = ValueError("busy")
        for n in range(8):
            self.send(f"queued{n}")
        with self.assertRaisesRegex(ValueError, "queue_full"):
            self.send("overcap")
        self.assertTrue(store.abandon("claude_manager", "queued1")["released"])
        self.drain("queued1")
        self.db.execute("UPDATE tickets SET created=0")
        self.assertEqual(bridge.request("claude_manager", request_id="queued2", wait=0)["status"], "rejected")
        self.assertFalse(store.pending("claude_manager"))
        self.exchange.assert_not_called()

    def test_recovered_interruption_releases_only_the_new_request(self):
        self.send("parent1")
        self.db.execute("UPDATE tickets SET state='unknown'")
        self.exchange.side_effect = [{"status": "failed", "reason": "turn_interrupted", "delivery": "received"},
                                     {"status": "pending"}, {"status": "done", "text": "new result"}]
        self.assertEqual(self.send("newtask")["status"], "pending")
        self.assertEqual(self.send("parent1")["reason"], "turn_interrupted")
        self.assertEqual(self.send("newtask")["text"], "new result")
        self.assertEqual([c.args[3] for c in self.exchange.call_args_list], ["body-parent1", None, "body-newtask", None])
        self.assertFalse(store.pending("claude_manager"))
        self.launch.assert_not_called()
        amendment = invoke("claude_manager", "send_message",
                           dict(sid=self.sid, message="extra", follow_up_to="parent1", request_id="amend01"))
        self.assertEqual(amendment["delivery"], "not_sent")
        self.assertIn("omit follow_up_to", amendment["action"])

    def test_queue_survives_guest_restart_without_resending_predecessor(self):
        self.send("parent1")
        self.assertEqual(self.send("queued1")["status"], "queued")
        self.exchange.side_effect = [RuntimeError("manager_command_failed"),
                                     {"status": "failed", "reason": "turn_interrupted", "delivery": "received"},
                                     {"status": "pending"}]
        with patch("core.bridge.time.sleep") as sleep:
            self.drain("queued1")
            self.drain("queued1")
            sleep.assert_called_once_with(2)
        self.assertEqual([c.args[3] for c in self.exchange.call_args_list], ["body-parent1", None, None, "body-queued1"])
        self.assertEqual([r["request_id"] for r in store.pending("claude_manager")], ["queued1"])

    def test_unverified_transcript_stops_instead_of_recommending_another_poll(self):
        self.send("parent1")
        self.exchange.side_effect = ValueError("transcript_changed")
        result = bridge.request("claude_manager", request_id="parent1", wait=0)
        self.assertFalse(result["retryable"])
        blocked = self.send("newtask")
        self.assertEqual((blocked["delivery"], blocked["blocked_by"]), ("not_sent", "parent1"))
        self.assertFalse(blocked["retryable"])
        self.assertIn("New task not sent", blocked["action"])
        self.assertNotIn("Delivery is uncertain", blocked["action"])
        self.assertNotIn("get_result", blocked["action"])
        self.assertEqual([c.args[3] for c in self.exchange.call_args_list], ["body-parent1", None, None])
        refused = self.send("amend01", follow_up_to="parent1")
        self.assertEqual((refused["delivery"], refused["retryable"]), ("not_sent", False))
        self.assertNotIn("get_result", refused["action"])
        self.launch.assert_not_called()

    def test_only_one_read_can_unblock_a_legacy_unknown(self):
        self.send("task001")
        self.db.execute("UPDATE tickets SET state='unknown'")
        self.exchange.return_value = {"status":"unknown"}
        blocked = self.send("task002")
        self.assertEqual((blocked["delivery"], blocked["blocked_by"]), ("not_sent", "task001"))
        self.assertIn("get_result", blocked["action"])
        self.assertIsNone(self.exchange.call_args.args[3])
        self.launch.assert_not_called()
        self.exchange.return_value = {"status":"failed", "reason":"interleaved_turn", "delivery":"received"}
        self.prepare.side_effect = ValueError("busy")
        data = invoke("claude_manager", "send_message", dict(sid=self.sid, message="body-task002", request_id="task002"))
        self.assertEqual(data["status"], "queued")
        self.assertIn("Do not repeat", data["action"])
        self.assertIn("wait=120", data["action"])
        self.launch.assert_called_once()
        self.prepare.side_effect = None
        self.exchange.return_value = {"status":"pending"}
        self.drain("task002")
        self.assertEqual(self.prepare.call_args.kwargs["idle_wait"], 30)
        self.assertEqual([c.args[3] for c in self.exchange.call_args_list], ["body-task001", None, None, "body-task002"])

    def test_cancelled_during_idle_wait_cannot_change_settings_or_send(self):
        self.prepare.side_effect = ValueError("busy")
        self.send("queued1", effort="low")
        def cancel(sid, idle_wait):
            store.abandon("claude_manager", "queued1")
            return [1, 2, 3]
        self.prepare.side_effect = cancel
        with patch.object(ClaudeManager, "configure") as configure:
            with self.assertRaisesRegex(ValueError, "queue_cancelled"):
                outbox.run_queued("claude_manager", "queued1", "body-queued1", None, "low", None)
            configure.assert_not_called()
        self.exchange.assert_not_called()

    def test_guest_wait_keeps_the_same_session_and_uses_one_discovery(self):
        folder = store.STATE / "sessions"
        folder.mkdir()
        state = folder / "404.json"
        busy = dict(pid=404, procStart=11, sessionId=self.sid, status="busy", entrypoint="claude-desktop")
        with patch.object(messaging, "HOME", store.STATE), patch.object(messaging.time, "sleep"), \
                patch.object(messaging, "resolve", return_value=[busy]) as resolve, \
                patch.object(messaging, "transcript", return_value=state):
            state.write_text(json.dumps(dict(busy,status="idle")))
            req = dict(sid=self.sid, op="prepare", wait=30)
            self.assertIn("cursor", messaging.main(req))
            resolve.assert_called_once()
            state.write_text(json.dumps(dict(busy,status="idle",sessionId=str(uuid4()))))
            with self.assertRaisesRegex(ValueError, "session_changed"):
                messaging.main(req)
            with self.assertRaisesRegex(ValueError, "busy"):
                messaging.main(dict(req,wait=0))

    def test_codex_wait_reuses_the_connection(self):
        client = Codex()
        client.check_thread = Mock(return_value={"id": self.sid})
        client.turns = Mock(side_effect=[{"data":[{"status":"inProgress"}]}]*2 +
                            [{"data":[{"id":"latest","status":"completed"}]}])
        with patch("adapters.codex.desktop.desktop"), patch("adapters.codex.desktop.ensure_app") as ensure, \
                patch("time.sleep"):
            with self.assertRaisesRegex(ValueError, "busy"):
                client.prepare(self.sid)
            ensure.assert_not_called()
            self.assertEqual(client.prepare(self.sid, idle_wait=30), "latest")
            ensure.assert_called_once()

    def test_new_manual_turn_ends_tracking_without_attributing_its_answer(self):
        path = store.STATE / "transcript"
        path.touch()
        req = dict(op="result", marker="", sid=self.sid, wait=0,
                   cursor=messaging.checkpoint(path)+[{"peer":hashlib.sha256(b"task").hexdigest()}])
        base = dict(type="user", sessionId=self.sid, entrypoint="claude-desktop")
        original = dict(base, uuid="one", turnOrigin="peer", turnPromptId="A", message={"content":"task"})
        prompt = dict(base, uuid="two", turnOrigin="human", turnPromptId="B", message={"content":"new"})
        def read(*events):
            path.write_text("".join(json.dumps(r)+"\n" for r in events))
            return messaging.watch(path, req, None)
        interrupted = read(original, prompt, dict(base, uuid="three", type="assistant",
                           message={"id":"wrong", "stop_reason":"end_turn", "content":"other answer"}),
                           dict(base, uuid="four", type="system", subtype="stop_hook_summary"))
        self.assertEqual((interrupted["status"], interrupted["reason"], interrupted["delivery"]),
                         ("failed", "interleaved_turn", "received"))
        self.assertNotIn("text", interrupted)
        for events in [(prompt,), (original,dict(prompt,isCompactSummary=True)),
                       (original,dict(prompt,turnPromptId="A")), (original,dict(prompt,turnPromptId=None))]:
            with self.assertRaisesRegex(ValueError, "interleaved_turn"):
                read(*events)

    def test_follow_up_shares_only_the_original_callback(self):
        source = "codex:" + str(uuid4())
        completion.watch(source, self.send("parent1"))
        with patch.object(ClaudeManager, "steer", return_value={"status": "pending"}) as steer:
            def update():
                return self.send("amend01", follow_up_to="parent1")
            self.assertEqual(update()["request_id"], "parent1")
            self.assertTrue(update()["replayed"])
            steer.assert_called_once()
        with self.assertRaisesRegex(ValueError, "inherits"):
            invoke("claude_manager", "send_message", dict(sid=self.sid, follow_up_to="parent1",
                                                          message="more", notify=True))
        self.exchange.return_value = {"status": "done", "text": "amended"}
        with patch.object(completion, "receipt", return_value="delivered") as notify:
            completion.worker("parent1")
            completion.worker("parent1")
            notify.assert_called_once()
        self.assertEqual(notify.call_args.args[2], "parent1")
        with self.assertRaisesRegex(ValueError, "turn_not_active"):
            self.send("amend02", follow_up_to="parent1")

    def test_recovered_turn_keeps_queue_and_one_original_callback(self):
        source = "codex:" + str(uuid4())
        completion.watch(source, self.send("parent1"))
        self.db.execute("UPDATE tickets SET state='failed'")
        self.prepare.side_effect = ValueError("busy")
        self.assertEqual(self.send("queued1")["status"], "queued")
        self.prepare.side_effect = None
        self.exchange.return_value = {"status":"running"}
        result = bridge.request("claude_manager", request_id="parent1", wait=0)
        self.assertEqual((result["status"], result["notification"]), ("running", "watching"))
        self.assertEqual(self.db.execute("SELECT state FROM tickets WHERE id='parent1'").fetchone()[0], "running")
        with patch.object(ClaudeManager, "steer", return_value={"status":"pending"}) as steer:
            self.assertEqual(self.send("amend01", follow_up_to="parent1")["request_id"], "parent1")
            self.assertTrue(self.send("amend01", follow_up_to="parent1")["replayed"])
            steer.assert_called_once()
        self.exchange.return_value = {"status":"done", "text":"amended"}
        with patch.object(completion, "receipt", return_value="delivered") as wake:
            completion.worker("parent1")
            completion.worker("parent1")
            wake.assert_called_once_with(self.caller, source.split(":")[1], "parent1", "claude_manager", "done")
        self.drain("queued1")
        self.drain("queued1")
        self.assertEqual([c.args[3] for c in self.exchange.call_args_list if c.args[3]],
                         ["body-parent1", "body-queued1"])

    def test_direct_amendment_recovers_without_reissuing_a_notice(self):
        for index, state in enumerate(("queued", "delivered", "unconfirmed", "sending", "expired")):
            with self.subTest(state=state):
                parent = f"parent{index}"
                completion.watch("codex:" + str(uuid4()), self.send(parent), inline=True)
                self.db.execute("UPDATE tickets SET state='failed' WHERE id=?", (parent,))
                self.db.execute("UPDATE notifications SET state=? WHERE id=?", (state, parent))
                self.exchange.reset_mock()
                self.exchange.return_value = {"status":"running"}
                with patch.object(ClaudeManager, "steer", return_value={"status":"pending"}) as steer:
                    result = self.send(f"amend0{index}", follow_up_to=parent)
                    self.assertEqual(result["notification"], state)
                    steer.assert_called_once()
                self.assertEqual([c.args[3] for c in self.exchange.call_args_list], [None])
                self.exchange.return_value = {"status":"done", "text":"amended"}
                bridge.request("claude_manager", request_id=parent, wait=0)
                with patch.object(completion, "receipt") as wake:
                    completion.worker(parent)
                    wake.assert_not_called()
                self.launch.assert_not_called()
                self.exchange.return_value = {"status":"pending"}

    def test_failed_turn_cannot_displace_another_active_request(self):
        self.send("parent1")
        self.db.execute("UPDATE tickets SET state='failed'")
        self.send("newtask")
        self.exchange.return_value = {"status":"running"}
        data = bridge.request("claude_manager", request_id="parent1", wait=0)
        self.assertNotEqual(data["status"], "running")
        with patch.object(ClaudeManager, "steer") as steer, self.assertRaisesRegex(ValueError, "turn_not_active"):
            self.send("amend01", follow_up_to="parent1")
        steer.assert_not_called()
        self.assertEqual([r["request_id"] for r in store.pending("claude_manager")], ["newtask"])

    def test_head_recovers_failed_parent_without_replaying_task_or_old_notice(self):
        completion.watch("codex:" + str(uuid4()), self.send("parent1"), inline=True)
        self.db.execute("UPDATE tickets SET state='failed'")
        self.db.execute("UPDATE notifications SET state='queued'")
        self.prepare.side_effect = ValueError("busy")
        self.send("skipped")
        self.db.execute("UPDATE tickets SET state='rejected' WHERE id='skipped'")
        self.send("queued1")
        self.send("queued2")
        self.prepare.side_effect = None
        def exchange(sid, marker, cursor, text, wait):
            if text:
                return {"status":"done", "text":"next"}
            if not wait:
                return {"status":"running"}
            self.assertEqual(self.db.execute("SELECT state FROM tickets WHERE id='parent1'").fetchone()[0], "running")
            return {"status":"done", "text":"recovered"}
        self.exchange.side_effect = exchange
        with patch.object(completion, "receipt") as wake:
            self.drain("queued1")
            self.drain("queued2")
            self.drain("queued1")
            completion.worker("parent1")
            wake.assert_not_called()
        self.assertEqual([(c.args[3], c.args[4]) for c in self.exchange.call_args_list],
                         [("body-parent1",0), (None,0), (None,60), ("body-queued1",0), ("body-queued2",0)])
        self.assertEqual(self.db.execute("SELECT state FROM tickets WHERE id='parent1'").fetchone()[0], "done")
        self.assertEqual(self.db.execute("SELECT state FROM notifications").fetchone()[0], "queued")

    def test_queue_rearms_unsent_watch_and_accepts_amendment_during_recovery(self):
        origin = str(uuid4())
        completion.watch("codex:" + origin, self.send("parent1"), inline=True)
        self.send("queued1")
        self.db.execute("UPDATE tickets SET state='failed' WHERE id='parent1'")
        self.db.execute("UPDATE notifications SET state='failed'")
        self.launch.reset_mock()
        self.exchange.side_effect = [{"status":"running"}, {"status":"done", "text":"amended"},
                                     {"status":"pending"}]
        def finish(_):
            self.launch.assert_called_once_with("parent1")
            self.assertEqual(self.send("amend01", follow_up_to="parent1")["request_id"], "parent1")
            completion.worker("parent1")
        with patch("core.outbox.time.sleep", side_effect=finish), \
                patch.object(ClaudeManager, "steer", return_value={"status":"pending"}) as steer, \
                patch.object(completion, "receipt", return_value="delivered") as wake:
            self.drain("queued1")
            completion.worker("parent1")
            steer.assert_called_once()
            wake.assert_called_once_with(self.caller, origin, "parent1", "claude_manager", "done")
        self.assertEqual([c.args[3] for c in self.exchange.call_args_list], ["body-parent1", None, None, "body-queued1"])

    def test_queue_checks_real_failure_only_once_across_busy_retries(self):
        self.send("parent1")
        self.send("queued1")
        self.db.execute("UPDATE tickets SET state='failed' WHERE id='parent1'")
        self.prepare.side_effect = [ValueError("busy"), ValueError("busy"), [1,2,3]]
        self.exchange.side_effect = [{"status":"failed", "reason":"claude_usage_limit"}, {"status":"pending"}]
        with patch("core.outbox.time.sleep"):
            self.drain("queued1")
        self.assertEqual([c.args[3] for c in self.exchange.call_args_list], ["body-parent1", None, "body-queued1"])

    def test_queue_skips_unverifiable_and_superseded_failures(self):
        self.send("parent1")
        self.send("queued1")
        self.db.execute("UPDATE tickets SET state='failed' WHERE id='parent1'")
        row = self.db.execute("SELECT rowid,* FROM tickets WHERE id='queued1'").fetchone()
        cursor = self.db.execute("SELECT cursor FROM tickets WHERE id='parent1'").fetchone()[0]
        def prior():
            return outbox.failed_predecessor(self.db, "claude_manager", row)
        self.assertEqual(prior(), "parent1")
        for invalid in (None, "bad", "[1,2,3]", '[1,2,3,{"peer":"x","terminal":{}}]'):
            self.db.execute("UPDATE tickets SET cursor=? WHERE id='parent1'", (invalid,))
            self.assertIsNone(prior())
        self.db.execute("UPDATE tickets SET cursor=? WHERE id='parent1'", (cursor,))
        self.db.execute("UPDATE tickets SET state='done' WHERE id='queued1'")
        self.prepare.side_effect = ValueError("busy")
        self.send("queued2")
        row = self.db.execute("SELECT rowid,* FROM tickets WHERE id='queued2'").fetchone()
        self.assertIsNone(prior())
        self.db.execute("UPDATE tickets SET state='abandoned',cursor=? WHERE id='queued1'", (cursor,))
        self.assertIsNone(prior())

    def test_queue_keeps_its_slot_if_recovery_wins_during_idle_wait(self):
        self.send("parent1")
        self.assertEqual(self.send("queued1")["status"], "queued")
        self.db.execute("UPDATE tickets SET state='failed' WHERE id='parent1'")
        def prepare(sid, idle_wait):
            if self.prepare.call_count == 2:
                self.exchange.return_value = {"status":"running"}
                self.assertEqual(bridge.request("claude_manager", request_id="parent1", wait=0)["status"], "running")
                self.exchange.return_value = {"status":"done", "text":"finished"}
            return [1, 2, 3]
        self.prepare.side_effect = prepare
        with patch("core.outbox.time.sleep"):
            self.drain("queued1")
        # First the automatic lookup sees no progress. A concurrent read
        # recovers the parent during prepare, before the worker can reserve.
        self.assertEqual([(c.args[3], c.args[4]) for c in self.exchange.call_args_list],
                         [("body-parent1",0), (None,0), (None,0), (None,60), ("body-queued1",0)])

    def test_queue_retries_discovery_only_before_submission(self):
        from core.errors import LaunchIssue
        self.prepare.side_effect = [ValueError("busy"), LaunchIssue("guest", "manager_timeout", "wait"), [1,2,3]]
        self.send("queued1")
        self.exchange.side_effect = LaunchIssue("guest", "manager_timeout", "wait")
        with patch("core.outbox.time.sleep") as sleep:
            self.drain("queued1")
            self.drain("queued1")
            sleep.assert_called_once_with(2)
        self.exchange.assert_called_once()
        self.assertEqual(store.pending("claude_manager")[0]["state"], "unknown")

    def restore_adapter(self, replies):
        adapter = ClaudeManager(Mock(launch_idle=None))
        adapter.call = Mock(side_effect=replies)
        self.enterContext(patch("platforms.macos.process.ROOT", store.STATE))
        self.enterContext(patch("adapters.gui.run_control"))
        self.prepare.side_effect = lambda *a, **kw: DesktopAdapter.prepare(adapter, *a, **kw)
        return adapter.call

    def test_history_recovery_with_steering_queue_and_duplicate_workers(self):
        call = self.restore_adapter([{"inactive":True}, {"checked_at":1.0}, {"opened":"manager_link"},
                                     {"cursor":[1,2,3]}, {"cursor":[4,5,6]}])
        source = "codex:" + str(uuid4())
        completion.watch(source, self.send("parent1"))
        self.assertEqual(self.send("queued1")["status"], "queued")
        with patch.object(ClaudeManager,"steer",return_value={"status":"pending"}) as steer:
            for _ in range(2):
                self.assertEqual(self.send("amend01",follow_up_to="parent1")["request_id"],"parent1")
            steer.assert_called_once()
        self.exchange.return_value = {"status":"done","text":"OK"}
        with patch.object(completion,"receipt",return_value="delivered") as wake:
            for _ in range(2):
                completion.worker("parent1")
                self.drain("queued1")
            wake.assert_called_once_with(self.caller, source.split(":")[1], "parent1","claude_manager","done")
        self.assertEqual([c.args[0] for c in call.call_args_list],
                         ["prepare","recovery_check","resume_link","await_active","prepare"])
        self.assertEqual([c.args[3] for c in self.exchange.call_args_list if c.args[3]],
                         ["body-parent1","body-queued1"])

    def test_queued_link_transport_loss_never_retries_opener(self):
        from core.errors import LaunchIssue
        call = self.restore_adapter([{"inactive":True}, ValueError("busy"), {"inactive":True}, {"checked_at":1.0},
                                     LaunchIssue("guest", "manager_timeout", "wait")])
        self.assertEqual(self.send("queued1")["status"], "queued")
        with patch("core.outbox.time.sleep") as sleep, self.assertRaisesRegex(LaunchIssue,"restore_unconfirmed"):
            self.drain("queued1")
        self.drain("queued1")
        sleep.assert_not_called()
        self.assertEqual([c.args[0] for c in call.call_args_list].count("resume_link"),1)
        self.exchange.assert_not_called()

    def test_rejected_amendment_restores_cursor(self):
        self.send("parent1")
        with patch.object(ClaudeManager, "steer", side_effect=ValueError("turn_not_active")):
            self.assertEqual(self.send("amend01", follow_up_to="parent1")["delivery"], "not_sent")
        self.assertNotIn("follow", self.db.execute("SELECT cursor FROM tickets WHERE id='parent1'").fetchone()[0])

    def test_concurrent_or_uncertain_amendment_never_resends(self):
        self.send("parent1")
        def interrupted(*args):
            with self.assertRaisesRegex(ValueError, "follow_up_busy"):
                self.send("amend02", follow_up_to="parent1")
            raise TimeoutError()
        with patch.object(ClaudeManager, "steer", side_effect=interrupted) as steer:
            self.assertEqual(self.send("amend01", follow_up_to="parent1")["status"], "unknown")
            self.assertTrue(self.send("amend01", follow_up_to="parent1")["replayed"])
            steer.assert_called_once()
        self.assertIn("follow", self.db.execute("SELECT cursor FROM tickets WHERE id='parent1'").fetchone()[0])

    def test_stale_result_cannot_complete_amended_turn(self):
        self.send("parent1")
        def read(*args):
            self.send("amend01", follow_up_to="parent1")
            return {"status": "done", "text": "stale"}
        self.exchange.side_effect = read
        with patch.object(ClaudeManager, "steer", return_value={"status": "pending"}):
            result = bridge.request("claude_manager", request_id="parent1", wait=0)
        self.assertEqual(result["status"], "pending")
        self.assertNotIn("text", result)

    def test_stale_reader_cannot_fail_an_amended_request(self):
        self.send("parent1")
        def read(*args):
            self.send("amend01", follow_up_to="parent1")
            return {"status":"failed", "reason":"interleaved_turn"}
        self.exchange.side_effect = read
        with patch.object(ClaudeManager, "steer", return_value={"status":"pending"}):
            data = bridge.request("claude_manager", request_id="parent1", wait=0)
        self.assertEqual(data["status"], "pending")
        self.assertNotIn("reason", data)

    def test_steer_reaches_only_the_original_writer(self):
        rpc = Mock(return_value={"turnId": "turn1"})
        with steering.listen(self.sid, "[linkora:parent1]") as server, ThreadPoolExecutor(1) as pool:
            server.settimeout(3)
            job = pool.submit(steering.accept, server, rpc, self.sid, "turn1")
            self.assertEqual(steering.steer(self.sid, "parent1", "", "edit")["delivery"], "accepted")
            job.result()
        rpc.assert_called_once_with("turn/steer", threadId=self.sid, expectedTurnId="turn1",
                                    input=[{"type": "text", "text": "edit", "text_elements": []}])
        self.assertEqual(steering.steer(self.sid, "parent1", "", "edit")["reason"], "steer_owner_unavailable")

    def test_unavailable_steering_explains_queue_without_resending(self):
        store.reserve(self.db, "codex", self.sid, "parent1", "original", "")
        args = dict(sid=self.sid, follow_up_to="parent1", request_id="amend01", message="update")
        result = invoke("codex", "send_message", args)
        self.assertEqual((result["status"], result["delivery"], result["steerable"]), ("rejected", "not_sent", False))
        for field in ("send_message", "target", "sid", "message", "fresh request_id", "omit follow_up_to and steerable"):
            self.assertIn(field, result["action"])
        self.assertEqual(invoke("codex", "send_message", args), {**result, "replayed": True})
        self.launch.assert_not_called()
        queued = invoke("codex", "send_message", dict(sid=self.sid, request_id="queue01", message="update"))
        self.assertEqual(queued["status"], "queued")
        self.launch.assert_called_once()

    def test_desktop_writer_fallback_only_before_send(self):
        client = Codex()
        client.owned = True
        with patch.object(steering, "start_turn", return_value={"status": "rejected",
                "reason": "desktop_owns_thread", "delivery": "not_sent"}) as start, \
                patch("adapters.codex.common.app_server.AppServer.exchange", return_value={"status": "pending"}) as queue:
            client.require_owner = True
            result = client.exchange(self.sid, "marker", "", "task", 0)
            self.assertEqual(result["delivery"], "not_sent")
            self.assertIn("send_message", result["action"])
            queue.assert_not_called()
            client.require_owner = False
            self.assertFalse(client.exchange(self.sid, "marker", "", "task", 0)["steerable"])
            start.side_effect = TimeoutError()
            with self.assertRaises(TimeoutError):
                client.exchange(self.sid, "marker", "", "task", 0)
            queue.assert_called_once()

    def test_claude_inline_late_and_foreign_amendments(self):
        def digest(s):
            return hashlib.sha256(s.encode()).hexdigest()
        def row(role, **kw):
            return dict(type=role, sessionId=self.sid, uuid=str(uuid4()), entrypoint="claude-desktop", **kw)
        def peer(text):
            return row("user", turnOrigin="peer", message={"content": text})
        def finish(text):
            return [row("assistant", message={"content": text, "id": text, "stop_reason": "end_turn"}),
                    row("system", subtype="stop_hook_summary")]
        path = store.STATE / "chat"
        path.touch()
        cursor = messaging.checkpoint(path) + [{"peer": digest("task"), "follow": [digest("change")]}]
        def read(*events):
            path.write_text("".join(json.dumps(r) + "\n" for r in [peer("task"), *events]))
            return messaging.watch(path, dict(op="result", marker="", sid=self.sid, cursor=cursor, wait=0), None)
        self.assertEqual(read(*finish("first"))["status"], "running")
        inline = row("attachment", attachment=dict(type="queued_command", origin=dict(kind="peer"), prompt="change"))
        self.assertEqual(read(inline, *finish("final"))["follow_up"], "in_turn")
        late = read(*finish("first"), peer("change"), *finish("second"))
        self.assertEqual((late["follow_up"], late["text"]), ("next_turn", "second"))
        for stray in (peer("different"), row("user", message={"content": "change"})):
            with self.assertRaisesRegex(ValueError, "interleaved_turn"):
                read(*finish("first"), stray)
        inline["attachment"]["origin"] = {"kind": "human"}
        with self.assertRaisesRegex(ValueError, "interleaved_turn"):
            read(inline, *finish("wrong"))
