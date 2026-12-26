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

    def test_steer_reaches_only_the_original_writer(self):
        rpc = Mock(return_value={"turnId": "turn1"})
        with steering.listen(self.sid, "[linkora:parent1]") as server, ThreadPoolExecutor(1) as pool:
            server.settimeout(3)
            job = pool.submit(steering.accept, server, rpc, self.sid, "turn1")
            self.assertEqual(steering.steer(self.sid, "parent1", "", "edit")["delivery"], "accepted")
            job.result()
        rpc.assert_called_once_with("turn/steer", threadId=self.sid, expectedTurnId="turn1",
                                    input=[{"type": "text", "text": "edit", "text_elements": []}])
        with self.assertRaisesRegex(ValueError, "owner_unavailable"):
            steering.steer(self.sid, "parent1", "", "edit")

    def test_desktop_writer_fallback_only_before_send(self):
        client = Codex()
        client.owned = True
        with patch.object(steering, "start_turn", return_value={"status": "rejected",
                "reason": "desktop_owns_thread", "delivery": "not_sent"}) as start, \
                patch("adapters.codex.common.app_server.AppServer.exchange", return_value={"status": "pending"}) as queue:
            client.require_owner = True
            self.assertEqual(client.exchange(self.sid, "marker", "", "task", 0)["delivery"], "not_sent")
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
