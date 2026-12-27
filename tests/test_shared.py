"""Codex shared App Server contract. No desktop, network or optional package."""
from contextlib import closing
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

from adapters.codex.common import shared
from adapters.codex.desktop import Codex
from core import store
from mcp.tools import invoke


class SharedTurnTests(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(store, "STATE", Path(tmp)))
        self.sid, self.turn = str(uuid4()), str(uuid4())
        self.args = dict(sid=self.sid, request_id="update01", message="check also",
                         follow_up_to="turn:" + self.turn)
        self.enterContext(patch.object(shared, "endpoint", return_value="fixture"))
        # Never launch a real reader for a simulated foreign or missing server.
        self.enterContext(patch.object(Codex, "cli", side_effect=FileNotFoundError()))
        self.conn = self.enterContext(patch.object(shared, "connect"))
        self.ws = self.conn.return_value.__enter__.return_value
        self.thread = dict(id=self.sid, source="vscode", status={"type":"active"})
        self.head = dict(id=self.turn, status="inProgress", items=[])
        self.reply = {"turnId":self.turn}
        self.ws.recv.side_effect = self.respond

    def respond(self, **kwargs):
        frame = json.loads(self.ws.send.call_args.args[0])
        result = {"initialize":{}, "thread/read":{"thread":self.thread},
                  "thread/turns/list":{"data":[self.head]}, "turn/steer":self.reply}[frame["method"]]
        if isinstance(result, Exception):
            raise result
        return json.dumps({"id":frame["id"], "result":result})

    def sent(self):
        frames = [json.loads(c.args[0]) for c in self.ws.send.call_args_list]
        return [f["params"] for f in frames if f["method"] == "turn/steer"]

    def submit(self):
        return invoke("codex", "send_message", self.args)

    def test_discover_exact_thread_then_steer_once(self):
        with patch.object(Codex, "__enter__", lambda obj:obj), patch.object(Codex, "rpc",return_value={"data":[self.thread]}):
            self.assertNotIn("follow_up_to", invoke("codex","list_sessions",{})["sessions"][0])
            self.conn.assert_not_called()
            row = invoke("codex","list_sessions",{"query":self.sid})["sessions"][0]
            self.assertEqual(row["follow_up_to"], self.args["follow_up_to"])
        result = self.submit()
        self.assertEqual((result["status"], result["delivery"], result["turn"]), ("accepted","accepted",self.turn))
        self.assertEqual(self.submit(), {**result,"replayed":True})
        self.assertEqual(self.sent(), [dict(threadId=self.sid,expectedTurnId=self.turn,
                         input=[dict(type="text",text="check also",text_elements=[])])])
        with closing(store.database()) as db:
            self.assertFalse(db.execute("SELECT 1 FROM notifications").fetchone())
        self.args["message"] = "changed"
        with self.assertRaisesRegex(ValueError, "conflict"):
            self.submit()

    def test_queue_origin_requires_exact_parent_marker(self):
        with closing(store.database()) as db:
            store.reserve(db,"codex",self.sid,"parent01","digest","")
        self.args.update(follow_up_to="parent01")
        self.head["items"] = [{"type":"userMessage","content":[{"text":"[linkora:parent012] task"}]}]
        self.assertEqual(self.submit()["delivery"],"not_sent")
        self.assertFalse(self.sent())
        self.head["items"][0]["content"][0]["text"] = "[linkora:parent01] task"
        self.args["request_id"] = "update02"
        result = self.submit()
        self.assertEqual((result["request_id"],result["delivery"]), ("parent01","accepted"))
        self.assertEqual(len(self.sent()), 1)

    def test_foreign_inactive_or_changed_turn_never_writes(self):
        for i, (obj, key, value) in enumerate(((self.thread,"id",str(uuid4())),
                (self.thread,"status",{"type":"notLoaded"}), (self.head,"status","completed"),
                (self.head,"id",str(uuid4())))):
            with patch.dict(obj, {key:value}):
                self.args["request_id"] = f"update{i}"
                self.assertEqual(self.submit()["delivery"], "not_sent")
        self.assertFalse(self.sent())

    def test_missing_transport_allows_queue_only_before_attempt(self):
        self.conn.side_effect = ImportError()
        self.assertEqual(self.submit()["reason"], "shared_transport_unavailable")
        self.assertFalse(self.sent())

    def test_lost_response_or_wrong_ack_is_never_sent_twice(self):
        for i, response in enumerate((TimeoutError(), {"turnId":str(uuid4())})):
            self.reply = response
            self.args["request_id"] = f"update{i}"
            result = self.submit()
            self.assertEqual((result["status"],result["delivery"]), ("unknown","unconfirmed"))
            self.assertEqual(self.submit(), {**result,"replayed":True})
        self.assertEqual(len(self.sent()), 2)

    def test_no_cross_target_or_callback_for_direct_steer(self):
        with self.assertRaisesRegex(ValueError, "invalid_follow_up"):
            invoke("claude_manager", "send_message", self.args)
        with self.assertRaisesRegex(ValueError, "inherits"):
            invoke("codex", "send_message", dict(self.args, notify=True))
        self.conn.assert_not_called()
