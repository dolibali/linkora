"""Desktop fallback with an independent reader and no live desktop or account."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, nullcontext
from threading import Event
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

from adapters import gui
from adapters.codex.common import shared
from adapters.codex.desktop import Codex, queued_steer
from core import store
from mcp.tools import invoke


class DesktopSteerTests(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(store, "STATE", Path(tmp)))
        self.enterContext(patch.object(shared, "endpoint", return_value=None))
        self.enterContext(patch.object(Codex, "__enter__", lambda client: client))
        self.enterContext(patch.object(Codex, "rpc", side_effect=self.rpc))
        self.enterContext(patch.object(gui, "desktop_operation", return_value=nullcontext()))
        self.enterContext(patch.object(gui, "helper"))
        self.ax = self.enterContext(patch.object(gui, "run_control"))
        self.enterContext(patch.object(queued_steer.time, "sleep"))
        self.sid, self.turn = str(uuid4()), str(uuid4())
        self.thread = dict(id=self.sid, name="test", source="vscode")
        self.threads = [self.thread]
        self.head = dict(id=self.turn, status="interrupted", completedAt=None, items=[
            {"type": "userMessage", "content": [{"text": "[linkora:parent01] original"}]}])
        self.queue, self.writes, self.items = [], [], []
        self.on_add = None
        self.args = dict(sid=self.sid, request_id="amend01", message="update", follow_up_to="turn:" + self.turn)

    def rpc(self, method, **args):
        if method == "thread/list":
            return {"data": self.threads}
        if method == "thread/read":
            return {"thread": self.thread}
        if method == "thread/turns/list":
            return {"data": [self.head]}
        if method == "thread/queue/list":
            return {"data": self.queue.copy()}
        if method == "thread/queue/add":
            row = dict(id=str(uuid4()), input=args["input"], clientUserMessageId=args["clientUserMessageId"])
            self.writes.append(args)
            self.queue.append(row)
            if self.on_add:
                self.on_add()
            return {"queuedSubmission": row}
        if method == "thread/items/list":
            return {"data": self.items}
        raise AssertionError(method)

    def consume(self, *_):
        row = self.queue.pop()
        self.items.append(dict(turnId=self.turn, item=dict(type="userMessage", clientId=row["clientUserMessageId"])))

    def send(self):
        result = invoke("codex", "send_message", self.args)
        self.assertEqual(invoke("codex", "send_message", self.args), {**result, "replayed": True})
        self.assertEqual(invoke("codex", "get_result", {"request_id": self.args["request_id"]}), result)
        return result

    def test_explicit_queue_then_steer_once(self):
        row = invoke("codex", "list_sessions", {"query": self.sid})["sessions"][0]
        self.assertEqual(row["follow_up_to"], self.args["follow_up_to"])
        self.assertEqual(row["steering"], "queue_then_steer")
        self.ax.side_effect = self.consume
        self.assertEqual(self.send()["delivery"], "accepted")
        self.ax.assert_called_once_with(dict(agent="codex", operation="steer", title="test", draft="update"))
        self.assertEqual([a["input"][0]["text"] for a in self.writes], ["update"])

    def test_concurrent_retry_during_queue_write(self):
        entered, release = Event(), Event()

        def pause():
            entered.set()
            release.wait(3)

        self.on_add = pause
        self.ax.side_effect = self.consume
        with ThreadPoolExecutor(1) as pool:
            first = pool.submit(invoke, "codex", "send_message", self.args)
            try:
                self.assertTrue(entered.wait(2))
                self.assertTrue(invoke("codex", "send_message", self.args)["replayed"])
            finally:
                release.set()
            self.assertEqual(first.result()["delivery"], "accepted")
        self.assertEqual(len(self.writes), 1)
        self.ax.assert_called_once()

    def test_optional_shared_transport_missing(self):
        self.ax.side_effect = self.consume
        with patch.object(shared, "endpoint", return_value="fixture"), patch.object(shared, "connect", side_effect=ImportError()):
            self.assertEqual(self.send()["delivery"], "accepted")
        self.assertEqual(len(self.writes), 1)

    def test_already_consumed_never_presses(self):
        self.on_add = self.consume
        self.assertEqual(self.send()["delivery"], "accepted")
        self.assertEqual(len(self.writes), 1)
        self.ax.assert_not_called()

    def test_parent_keeps_one_notification(self):
        with closing(store.database()) as db:
            store.reserve(db, "codex", self.sid, "parent01", "original", "")
            db.execute("INSERT INTO notifications VALUES ('parent01','here','watching',unixepoch()+120)")
            self.args["follow_up_to"] = "parent01"
            self.ax.side_effect = self.consume
            result = self.send()
            self.assertEqual((result["status"], result["notification"]), ("running", "watching"))
            self.assertEqual(db.execute("SELECT count(*) FROM notifications").fetchone()[0], 1)

    def test_wrong_parent_completed_or_stale_turn(self):
        with closing(store.database()) as db:
            store.reserve(db, "codex", self.sid, "parent02", "original", "")
        with patch.dict(self.args, request_id="wrong01", follow_up_to="parent02"):
            self.assertEqual(self.send()["reason"], "turn_not_verified")
        with patch.dict(self.head, completedAt=123), patch.dict(self.args, request_id="ended01"):
            self.assertNotIn("follow_up_to", invoke("codex", "list_sessions", {"query": self.sid})["sessions"][0])
            self.assertEqual(self.send()["reason"], "turn_not_active")
        self.head["id"] = str(uuid4())
        self.assertEqual(self.send()["delivery"], "not_sent")
        self.assertFalse(self.writes)
        self.ax.assert_not_called()

    def test_title_collision_turn_change_and_duplicate_queue_never_press(self):
        self.threads.append(dict(self.thread, id=str(uuid4())))
        self.assertEqual(self.send()["delivery"], "native_queue")
        self.threads.pop()
        self.args["request_id"] = "amend02"
        self.args["message"] = "other"
        self.on_add = lambda: self.head.update(id=str(uuid4()))
        self.assertEqual(self.send()["delivery"], "native_queue")
        self.args.update(request_id="amend03", message="update", follow_up_to="turn:" + self.head["id"])
        self.on_add = None
        self.assertEqual(self.send()["delivery"], "native_queue")
        self.ax.assert_not_called()
        self.assertEqual(len(self.writes), 3)

    def test_helper_error_before_or_after_press(self):
        def lost_ack(_):
            self.consume()
            raise TimeoutError()
        self.ax.side_effect = lost_ack
        self.assertEqual(self.send()["delivery"], "accepted")
        self.ax.side_effect = TimeoutError()
        self.args["request_id"] = "amend02"
        result = self.send()
        self.assertEqual((result["status"], result["delivery"]), ("queued", "native_queue"))
        self.assertNotIn("get_result", result["action"])
        self.assertEqual((len(self.queue), len(self.writes), self.ax.call_count), (1, 2, 2))

    def test_disappearance_and_wrong_id_are_not_acks(self):
        self.items.append(dict(turnId=self.turn, item=dict(type="userMessage", clientId="other")))
        self.ax.side_effect = lambda _: self.queue.clear()
        self.assertEqual(self.send()["delivery"], "unconfirmed")
        self.ax.assert_called_once()
        self.assertEqual(len(self.writes), 1)

    def test_turn_finishes_during_handoff(self):
        new = str(uuid4())

        def advance():
            self.consume()
            self.head.update(id=new, items=[self.items[0]["item"]])
            self.items.clear()

        self.on_add = advance
        result = self.send()
        self.assertEqual((result["delivery"], result["turn"]), ("next_turn", new))
        self.ax.assert_not_called()
        self.assertEqual(len(self.writes), 1)

    def test_lost_add_ack_never_retries(self):
        def lost():
            raise ValueError("missing ack")
        self.on_add = lost
        self.assertEqual(self.send()["delivery"], "unconfirmed")
        self.assertEqual(len(self.writes), 1)
        self.ax.assert_not_called()

    def test_old_server_missing_queue_api_does_not_send(self):
        with patch.object(queued_steer, "queue", side_effect=ValueError()):
            self.assertEqual(self.send()["delivery"], "not_sent")
        self.assertFalse(self.writes)
        self.ax.assert_not_called()
