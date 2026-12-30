"""Synthetic Desktop shutdown, host continuation and internal handback records."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, nullcontext
import hashlib
import json
from pathlib import Path
import tempfile
from threading import Barrier
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from adapters.claude.common import messaging
from adapters.claude.sandboxes.manager import ClaudeManager
from adapters.codex.desktop import Codex
from core import bridge, completion, outbox, store


def digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


class ResumeTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(store, "STATE", root))
        self.path = root / "chat"
        self.path.touch()
        self.sid = str(uuid4())
        self.cursor = messaging.checkpoint(self.path) + [{"peer": digest("review")}]
        self.deliver = self.enterContext(patch.object(messaging, "deliver"))
        self.resolve = self.enterContext(patch.object(messaging, "resolve", return_value=[dict(status="busy")]))
        self.prompt = dict(type="user", uuid="one", turnPromptId="A", turnOrigin="peer", isMeta=True,
                           message={"content":"review"})
        self.pause = dict(type="user", uuid="two", parentUuid="one", promptId="A", rowSource="harness",
                          timestamp="2025-01-01T00:00:00Z", interruptedByShutdown=True,
                          message={"content":[{"type":"text", "text":"[Request interrupted by user]"}]})
        self.ack = dict(type="assistant", uuid="ack", parentUuid="two",
                        message={"model":"<synthetic>", "id":"ignore", "stop_reason":"stop_sequence"})
        self.resume = dict(type="user", uuid="three", parentUuid="ack", promptId="B", turnPromptId="B",
                           isMeta=True, turnOrigin="host_synthetic", hostSaysNotTyped=True, appContinue=True,
                           promptSource="system", message={"content":"continue"})
        self.end = [dict(type="assistant", message={"id":"answer", "stop_reason":"end_turn", "content":"OK"}),
                    dict(type="system", subtype="stop_hook_summary")]
        self.handback = dict(type="queued_command", isMeta=True, prompt="supplement",
                             origin=dict(kind="peer", handback=True, senderTaskId="task", handbackToolUseId="tool",
                                         **{"from":"task"}))

    def write(self, *events):
        parent = None
        with self.path.open("w") as f:
            for r in events:
                row = {"entrypoint":"claude-desktop", "sessionId":self.sid,
                       "uuid":str(uuid4()), "parentUuid":parent, **r}
                f.write(json.dumps(row)+"\n")
                parent = row["uuid"]

    def read(self, op="result", cursor=None):
        req = dict(sid=self.sid, op=op, text="supplement", marker="", cursor=cursor or self.cursor, wait=0)
        return messaging.watch(self.path, req, {"status":"busy"} if op == "steer" else None)

    def test_shutdown_resumes_once_and_stops_before_unrelated_cli(self):
        for kind in ("peer", "composer"):
            prompt = self.prompt if kind == "peer" else dict(self.prompt, turnOrigin="human", isMeta=False)
            cursor = [*self.cursor[:3], {kind:digest("review")}]
            self.write(prompt, self.pause, self.ack, self.resume, *self.end,
                       dict(type="user", entrypoint="sdk-cli", message={"content":"unrelated"}))
            r = self.read(cursor=cursor)
            self.assertEqual((r["status"], r["text"], r["turn"]), ("done", "OK", "answer"))
            self.assertEqual(self.read(cursor=cursor), r)
        self.deliver.assert_not_called()
        self.resolve.assert_not_called()

    def test_shutdown_gap_and_verified_restart(self):
        self.write(self.prompt, self.pause)
        self.assertEqual(self.read()["activity"], "awaiting_resume")
        with self.assertRaisesRegex(ValueError, "turn_not_ready"):
            self.read("steer")
        self.deliver.assert_not_called()
        self.resolve.return_value = [dict(status="idle", startedAt=1735689700000)]
        with patch.object(messaging.time, "time", return_value=1735689800):
            self.assertEqual(self.read()["reason"], "desktop_interrupted")
        self.resolve.return_value = []
        self.assertEqual(self.read()["reason"], "desktop_interrupted")
        self.write(self.prompt, self.pause, dict(self.resume, parentUuid="two"), *self.end)
        self.assertEqual(self.read()["text"], "OK")

    def test_no_cross_turn_or_text_only_recovery(self):
        for row in (dict(self.pause, rowSource="local"), dict(self.pause, promptId="other"),
                    dict(self.pause, interruptedByShutdown=False), dict(self.pause, parentUuid="other")):
            self.write(self.prompt, row, self.ack, self.resume, *self.end)
            with self.assertRaisesRegex(ValueError, "interleaved_turn"):
                self.read()
        for row in (dict(self.resume, parentUuid="wrong"), dict(self.resume, hostSaysNotTyped=False),
                    dict(self.resume, turnOrigin="peer"), dict(self.resume, appContinue=False),
                    dict(self.resume, promptId="A"), dict(self.resume, sessionId=str(uuid4()))):
            self.write(self.prompt, self.pause, self.ack, row, *self.end)
            with self.assertRaisesRegex(ValueError, "interleaved_turn|session_changed"):
                self.read()
        self.write(self.prompt, self.pause, dict(self.resume, turnOrigin="human", isMeta=False), *self.end)
        failure = self.read()
        self.assertEqual(failure["reason"], "interleaved_turn")
        self.assertNotIn("text", failure)
        self.deliver.assert_not_called()

    def test_auto_continue_arrives_while_watching_without_owner_poll(self):
        self.write(self.prompt, self.pause)
        self.resolve.return_value = []
        batches = iter([("two", [self.ack]), ("ack", [self.resume, *self.end])])
        def changed(wait):
            self.assertTrue(0 < wait <= 90)
            parent, batch = next(batches)
            with self.path.open("a") as f:
                for item in batch:
                    row = {"entrypoint":"claude-desktop", "sessionId":self.sid,
                           "uuid":str(uuid4()), "parentUuid":parent, **item}
                    f.write(json.dumps(row)+"\n")
                    parent = row["uuid"]
            return True
        req = dict(sid=self.sid, op="result", marker="", cursor=self.cursor, wait=120)
        with patch.object(messaging.time, "time", return_value=1735689640), \
                patch.object(messaging.ipc(), "watch_file", return_value=nullcontext(changed)):
            self.assertEqual(self.read()["activity"], "awaiting_resume")
            self.assertEqual(messaging.watch(self.path, req, None)["text"], "OK")
        self.resolve.assert_not_called()
        self.deliver.assert_not_called()

    def test_only_the_resumed_branch_can_finish(self):
        self.write(self.prompt, self.pause, self.ack, self.resume,
                   dict(self.end[0], parentUuid="one"), self.end[1])
        with self.assertRaisesRegex(ValueError, "interleaved_turn"):
            self.read()
        self.write(self.prompt, self.pause, self.ack, self.resume,
                   dict(type="attachment", uuid="parallel"),
                   dict(self.end[0], parentUuid="three"), self.end[1])
        self.assertEqual(self.read()["text"], "OK")

    def test_remounted_steer_requires_linked_resume_and_busy_owner(self):
        cursor = [-1, -1, 0, self.cursor[3]]
        with patch.object(messaging.sys, "platform", "linux"), patch.object(messaging, "same_process") as owner:
            self.write(self.prompt)
            with self.assertRaisesRegex(ValueError, "transcript_changed"):
                self.read("steer", cursor)
            self.write(self.prompt, self.pause, self.ack, self.resume)
            owner.side_effect = ValueError("session_changed")
            with self.assertRaisesRegex(ValueError, "session_changed"):
                self.read("steer", cursor)
            self.deliver.assert_not_called()
            owner.side_effect = None
            owner.return_value = {"status":"busy"}
            self.assertEqual(self.read("steer", cursor)["status"], "pending")
            self.deliver.assert_called_once()
            self.assertEqual(self.deliver.call_args.args[3], messaging.checkpoint(self.path))

    def test_internal_report_never_satisfies_a_follow_up(self):
        self.cursor[3]["follow"] = [digest("supplement")]
        report = dict(type="attachment", attachment=self.handback)
        self.write(self.prompt, report, *self.end)
        self.assertEqual(self.read()["status"], "running")
        for change in (dict(handback=False), dict(senderTaskId="other"), dict(verifiedPeerPid=9),
                       dict(handbackToolUseId=None), dict(kind="human")):
            bad = dict(self.handback, origin={**self.handback["origin"], **change},
                       prompt="other" if "handback" in change else "supplement")
            self.write(self.prompt, dict(report, attachment=bad), *self.end)
            with self.assertRaisesRegex(ValueError, "interleaved_turn"):
                self.read()

    def test_old_unknown_steer_fifo_and_contested_receipts(self):
        # Exercise the real parser, SQLite claims and workers. Replace only the endpoints.
        db = self.enterContext(closing(store.database()))
        self.enterContext(patch.object(bridge.language, "current", return_value=""))
        self.enterContext(patch.object(completion, "launch"))
        self.enterContext(patch.object(ClaudeManager, "prepare", side_effect=lambda *a, **k: messaging.checkpoint(self.path)))
        self.enterContext(patch("adapters.claude.sandboxes.manager.ManagerRuntime.ensure"))
        caller = Mock()
        gate = Barrier(2, timeout=5)
        caller.notification_ready.side_effect = lambda *args: gate.wait() >= 0
        self.enterContext(patch.object(Codex, "__enter__", return_value=caller))
        def call(op, **req):
            self.assertIn(op, ("ask", "result", "steer"))
            target = {"ask":{"status":"idle"}, "steer":{"status":"busy"}}.get(op)
            return messaging.watch(self.path, dict(req, op=op, wait=0), target)
        self.enterContext(patch.object(ClaudeManager, "call", side_effect=call))
        source = "codex:" + str(uuid4())
        def send(rid, text, **opts):
            return bridge.request("claude_manager", sid=self.sid, request_id=rid, message=text, wait=0, **opts)
        completion.watch(source, send("parent1", "review"), inline=True)
        self.write(self.prompt, self.pause, self.ack, self.resume)
        db.execute("UPDATE tickets SET state='unknown' WHERE id='parent1'")
        self.assertEqual(send("amend01", "supplement", follow_up_to="parent1")["status"], "pending")
        self.assertTrue(send("amend01", "supplement", follow_up_to="parent1")["replayed"])
        self.write(self.prompt, self.pause, self.ack, self.resume, dict(type="attachment", attachment=self.handback),
                   dict(type="attachment", attachment=dict(type="queued_command", origin={"kind":"peer"},
                                                          prompt="supplement")), *self.end)
        queued = completion.watch(source, send("queued1", "next"), inline=True)
        self.assertEqual(queued["status"], "queued")
        self.assertEqual(send("parent1", "review")["follow_up"], "in_turn")
        self.assertTrue(send("queued1", "next")["replayed"])
        with patch.object(completion, "receipt", return_value="delivered") as receipt, ThreadPoolExecutor(2) as pool:
            list(pool.map(completion.worker, ["parent1"]*2))
            for _ in range(2):
                outbox.run_queued("claude_manager", "queued1", "next", None, None, None)
            with self.path.open("a") as f:
                for event in [dict(self.prompt, message={"content":"next"}), *self.end]:
                    f.write(json.dumps(dict(event, sessionId=self.sid, entrypoint="claude-desktop", uuid=str(uuid4())))+"\n")
            list(pool.map(completion.worker, ["queued1"]*2))
            self.assertEqual([c.args[2] for c in receipt.call_args_list], ["parent1", "queued1"])
        self.assertEqual([c.args[1] for c in self.deliver.call_args_list], ["review", "supplement", "next"])
        self.assertFalse(store.pending("claude_manager"))
