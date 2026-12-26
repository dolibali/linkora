"""Offline. No user settings, live sessions or network access."""
import hashlib
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4

from core import bridge, store
from adapters.codex.common.app_server import find_reply
from adapters.codex.desktop import Codex
from adapters.claude.common.messaging import Reply, deliver
from mcp.tools import invoke

SID = str(uuid4())
TAG = "[linkora:case001]"


class TranscriptTests(unittest.TestCase):
    def setUp(self):
        self.reader = Reply(SID, TAG)
        self.start = dict(type="user", turnOrigin="peer", message={"content": "peer\n" + TAG})
        self.stop = dict(type="system", subtype="stop_hook_summary")
        self.answer = dict(type="assistant", message={"id": "a", "stop_reason": "end_turn",
                           "content": [{"type": "text", "text": "hello"}]})

    def feed(self, **event):
        record = dict(entrypoint="claude-desktop", sessionId=SID, uuid=str(uuid4()))
        self.reader.feed({**record, **event})

    def test_guest_remount_only_allows_matching_read(self):
        from adapters.claude.common import messaging
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "fixture.jsonl"
        path.write_text("".join(json.dumps(dict(row, entrypoint="claude-desktop", sessionId=SID, uuid=str(uuid4()))) + "\n"
                                for row in [self.start, self.answer, self.stop]))
        digest = hashlib.sha256(self.start["message"]["content"].encode()).hexdigest()
        st = path.stat()
        cursor = [st.st_dev + 1, st.st_ino, 0, {"peer":digest}]
        req = dict(op="result", sid=SID, marker=TAG, cursor=cursor, wait=0)
        with patch.object(messaging.sys, "platform", "linux"):
            self.assertEqual(messaging.watch(path, req, None)["text"], "hello")
            for changed in [cursor[:3], [cursor[0], 9, 0, cursor[3]], [*cursor[:2], st.st_size + 1, cursor[3]]]:
                with self.assertRaisesRegex(ValueError, "transcript_changed"):
                    messaging.watch(path, dict(req, cursor=changed), None)
            with self.assertRaisesRegex(ValueError, "peer_identity_mismatch"):
                messaging.watch(path, dict(req, cursor=[*cursor[:3], {"peer":"bad"}]), None)
            with self.assertRaisesRegex(ValueError, "transcript_changed"):
                messaging.watch(path, dict(req, op="notify"), None)
        with patch.object(messaging.sys, "platform", "darwin"), self.assertRaisesRegex(ValueError, "transcript_changed"):
            messaging.watch(path, req, None)

    def test_marker_and_terminal_required(self):
        self.feed(**self.answer)
        self.feed(**self.stop)
        self.assertFalse(self.reader.answer())
        self.feed(**self.start)
        self.feed(**self.answer)
        self.assertFalse(self.reader.answer())
        self.feed(**self.stop)
        self.assertEqual(self.reader.answer(), "hello")

    def test_thinking_first_duplicate_and_multiblock(self):
        self.feed(**self.start)
        self.feed(type="assistant", message={"id": "a", "stop_reason": "end_turn",
                                             "content": [{"type": "thinking"}]})
        self.assertFalse(self.reader.answer())
        for _ in range(2):
            self.feed(uuid="same", **self.answer)
        self.feed(type="assistant", message={"id": "a", "stop_reason": "end_turn",
                                             "content": [{"type": "text", "text": "你好"}]})
        self.feed(**self.stop)
        self.assertEqual(self.reader.answer(), "hello\n你好")

    def test_no_tool_output_or_sidechains(self):
        self.feed(**self.start)
        self.feed(type="assistant", message={"id": "b", "stop_reason": "tool_use",
                                             "content": [{"type": "text", "text": "progress"}]})
        self.feed(type="user", message={"content": [{"type": "tool_result", "content": "secret"}]})
        self.feed(isSidechain=True, **self.answer)
        self.feed(**self.stop)
        self.assertFalse(self.reader.answer())
        self.feed(**self.answer)
        self.feed(**self.stop)
        self.assertEqual(self.reader.answer(), "hello")

    def test_composer_requires_the_exact_prompt_not_a_peer_or_same_prefix(self):
        prompt = TAG + " Linkora request.\n读文件"
        digest = hashlib.sha256(prompt.encode()).hexdigest()
        for wrong, origin in [(prompt+"!", None), (prompt, "peer"), ("unrelated", None)]:
            self.reader = Reply(SID, TAG, expected=digest)
            with self.assertRaisesRegex(ValueError, "composer_identity_mismatch"):
                self.feed(type="user", message={"content":wrong}, turnOrigin=origin)
        self.reader = Reply(SID, TAG, expected=digest)
        self.feed(type="user", message={"content":"<command-name>/model</command-name>"})
        self.feed(type="user", message={"content":"<local-command-stdout>Set model</local-command-stdout>"})
        self.feed(type="user", turnOrigin="human", message={"content":prompt})
        self.feed(type="assistant", message={"id":"b", "content":[{"type":"tool_use","name":"Read"}]})
        self.feed(type="user", message={"content":[{"type":"tool_result","content":"secret"}]})
        self.feed(**self.answer)
        self.feed(**self.stop)
        self.assertEqual((self.reader.answer(), self.reader.tool_calls), ("hello", 1))

    def test_plain_inbox_matches_full_body_only_and_requires_peer_origin(self):
        body = "Fix x.\n\n保留换行\n"
        digest = hashlib.sha256(body.encode()).hexdigest()
        wrapped = "Another Claude session sent a message:\n" + body + "\n\nThis came from another Claude session — test"
        for raw in (body, wrapped):
            self.reader = Reply(SID, TAG, peer_digest=digest)
            self.feed(type="user", message={"content":"<command-name>/model</command-name>"})
            self.feed(type="user", turnOrigin="peer", isMeta=True, message={"content":raw})
            self.feed(**self.answer)
            self.feed(**self.stop)
            self.assertEqual(self.reader.answer(), "hello")
        for wrong in (body+"x", "quote: "+wrapped, wrapped.replace(body, body.rstrip()), TAG):
            self.reader = Reply(SID, TAG, peer_digest=digest)
            with self.assertRaisesRegex(ValueError, "peer_identity_mismatch"):
                self.feed(type="user", turnOrigin="peer", isMeta=True, message={"content":wrong})
        self.reader = Reply(SID, TAG, peer_digest=digest)
        with self.assertRaisesRegex(ValueError, "interleaved_turn"):
            self.feed(type="user",turnOrigin="human",message={"content":body})

    def test_tool_free_peer_reply_is_still_a_reply(self):
        self.feed(**self.start)
        self.feed(**self.answer)
        self.feed(**self.stop)
        self.assertEqual((self.reader.answer(),self.reader.tool_calls), ("hello",0))

    def test_wrong_session(self):
        with self.assertRaisesRegex(ValueError, "session_changed"):
            self.feed(sessionId="other", **self.start)

    def test_interleaving(self):
        self.feed(**self.start)
        with self.assertRaisesRegex(ValueError, "interleaved_turn"):
            self.feed(type="user", message={"content": "unrelated"})

    def test_compaction_preserves_the_bound_turn_across_tool_calls(self):
        digest = hashlib.sha256(b"review").hexdigest()
        for origin, binding in (("peer", {"peer_digest": digest}), ("human", {"expected": digest})):
            with self.subTest(origin=origin):
                self.reader = Reply(SID, TAG, **binding)
                self.feed(type="user", turnOrigin=origin, isMeta=origin == "peer",
                          turnPromptId="task", message={"content": "review"})
                for i in range(2):
                    self.feed(type="assistant", message={"id": str(i), "content": [{"type": "tool_use"}]})
                    self.feed(type="system", subtype="compact_boundary")
                    self.feed(type="user", turnOrigin=origin, turnPromptId="task", isCompactSummary=True,
                              message={"content": "summary"})
                self.feed(**self.answer)
                self.assertIsNone(self.reader.answer())
                self.feed(**self.stop)
                self.assertEqual((self.reader.answer(), self.reader.tool_calls), ("hello", 2))

    def test_compaction_requires_a_matching_nonempty_prompt_id(self):
        for original, summary in (("task", "other"), ("task", None), (None, None), ("", ""), (1, 1)):
            with self.subTest(original=original, summary=summary):
                self.reader = Reply(SID, TAG)
                self.feed(**self.start, turnPromptId=original)
                with self.assertRaisesRegex(ValueError, "interleaved_turn"):
                    self.feed(type="user", turnOrigin="peer", turnPromptId=summary, isCompactSummary=True)

    def test_prompt_id_alone_cannot_hide_an_interleaved_message(self):
        for origin in ("human", "peer"):
            with self.subTest(origin=origin):
                self.reader = Reply(SID, TAG)
                self.feed(**self.start, turnPromptId="task")
                with self.assertRaisesRegex(ValueError, "interleaved_turn"):
                    self.feed(type="user", turnOrigin=origin, isMeta=origin == "peer",
                              turnPromptId="task", message={"content": "another request"})

    def test_busy_and_unknown_protocol_fail_closed(self):
        for meta in [{"status": "busy"}, {"status": "idle", "peerProtocol": 99}]:
            with self.assertRaises(ValueError):
                deliver(meta, "message", None, None)


class CodexTests(unittest.TestCase):
    def setUp(self):
        self.row = {"id": "turn", "status": "completed", "items": [
            {"type": "userMessage", "content": [{"text": TAG + " question"}]},
            {"type": "agentMessage", "phase": "commentary", "text": "progress"},
            {"type": "agentMessage", "phase": "final_answer", "text": "yes"}]}

    def test_match_only_final(self):
        self.assertEqual(find_reply(self.row, TAG)["text"], "yes")
        self.assertIsNone(find_reply(self.row, "another"))
        self.row["items"][0]["content"][0]["text"] = "quoted " + TAG
        self.assertIsNone(find_reply(self.row, TAG))

    def test_partial_desktop_turn_is_not_failure(self):
        self.row.update(status="interrupted", error=None)
        self.assertEqual(find_reply(self.row, TAG)["status"], "running")
        self.row.update(status="failed", error={"message": "failed"})
        self.assertEqual(find_reply(self.row, TAG)["status"], "failed")

    def test_no_previous_turn(self):
        c = Codex()
        c.turns = lambda *a: {"data": [self.row]}
        self.assertEqual(c.exchange(SID, TAG, "turn", None, 0)["status"], "pending")

    def test_saved_turn_rechecks_marker(self):
        c = Codex()
        c.rpc = lambda *a, **k: {"data": [{"turnId": "turn", "item": i}
                                          for i in self.row["items"]]}
        self.assertEqual(c.saved(SID, "turn", TAG)["text"], "yes")
        self.assertEqual(c.saved(SID, "turn", "wrong")["status"], "unknown")

    def test_moved_head_after_reply(self):
        c = Codex()
        other = dict(self.row, id="other", items=[])
        c.turns = lambda *a: {"data": [other, self.row]}
        self.assertEqual(c.exchange(SID, TAG, "prev", None, 0)["text"], "yes")


class Fake:
    calls = 0
    fail = False
    sync = None

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def prepare(self, sid):
        if Fake.sync:
            Fake.sync.wait(5)
        return "offset"

    def exchange(self, sid, marker, cursor, text, wait):
        if text:
            Fake.calls += 1
        if Fake.fail:
            raise TimeoutError()
        return {"status": "done", "text": "abcdef"} if wait else {"status": "pending"}


class BridgeTests(unittest.TestCase):
    def setUp(self):
        Fake.calls, Fake.fail, Fake.sync = 0, False, None
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.enterContext(patch.object(store, "STATE", Path(tmp.name)))
        self.enterContext(patch.dict(bridge.ADAPTERS, {"fake": Fake}))
        self.args = dict(agent="fake", sid=SID, message="abc-private", request_id="case001")

    def test_repeat_and_page(self):
        self.assertEqual(bridge.request(**self.args, limit=2)["next_offset"], 2)
        self.assertEqual(bridge.request(**self.args, offset=2)["text"], "cdef")
        self.assertEqual(Fake.calls, 1)
        self.assertNotIn(b"abc-private", (store.STATE / "requests.db").read_bytes())

    def test_bad_request_and_scope(self):
        for args in [{"message": ""}, {"message": "字" * 3000}, {"wait": -1},
                     {"request_id": "bad?"}, {"sid": "title"}, {"limit": 0}]:
            with self.assertRaises(ValueError):
                bridge.request(**{**self.args, **args})
        with self.assertRaises(ValueError):
            invoke("claude_manager", "send_message", {})
        self.assertEqual(Fake.calls, 0)

    def test_id_conflict(self):
        bridge.request(**self.args)
        with self.assertRaisesRegex(ValueError, "request_conflict"):
            bridge.request(**{**self.args, "message": "other"})

    def test_pending_then_read(self):
        bridge.request(**self.args, wait=0)
        self.assertEqual(len(store.pending("fake")), 1)
        with self.assertRaisesRegex(ValueError, "busy"):
            bridge.request(**{**self.args, "request_id": "case002"})
        self.assertEqual(bridge.request("fake", request_id="case001")["status"], "done")
        self.assertEqual(store.pending("fake"), [])
        self.assertEqual(Fake.calls, 1)

    def test_timeout_not_resent(self):
        Fake.fail = True
        self.assertEqual(bridge.request(**self.args)["status"], "unknown")
        Fake.fail = False
        self.assertEqual(bridge.request(**self.args)["status"], "done")
        self.assertEqual(Fake.calls, 1)

    def test_racing_writers(self):
        Fake.sync = Barrier(2)
        def attempt(i):
            try:
                return bridge.request(**{**self.args, "request_id": f"ticket{i}"}, wait=0)["status"]
            except ValueError:
                return "busy"
        with ThreadPoolExecutor(2) as pool:
            self.assertEqual(sorted(pool.map(attempt, [1, 2])), ["busy", "pending"])
        self.assertEqual(Fake.calls, 1)

    def test_abandon_is_local(self):
        bridge.request(**self.args, wait=0)
        self.assertTrue(store.abandon("fake", "case001")["released"])
        self.assertEqual(bridge.request(**self.args)["status"], "abandoned")
        self.assertEqual(Fake.calls, 1)


class ProtocolTests(unittest.TestCase):
    def test_stdio(self):
        cli = Path(bridge.__file__).parents[1] / "linkora"
        version = subprocess.check_output([str(cli), "--version"], text=True).strip()
        for agent in ("claude_manager", "claude_desktop", "codex"):
            messages = ({"jsonrpc": "2.0", "id": i, "method": m}
                        for i, m in enumerate(["initialize", "tools/list", "ping", "unknown"]))
            wire = "bad\n" + "".join(json.dumps(m) + "\n" for m in messages)
            data = subprocess.check_output([str(cli), "serve", agent], input=wire, text=True)
            rows = [json.loads(line) for line in data.splitlines()]
            self.assertEqual(rows[0]["error"]["code"], -32700)
            self.assertEqual(rows[1]["result"]["serverInfo"]["name"], "linkora")
            self.assertEqual(version, "linkora " + rows[1]["result"]["serverInfo"]["version"])
            self.assertIn("another agent", rows[1]["result"]["instructions"])
            self.assertIn(agent, rows[1]["result"]["instructions"])
            self.assertEqual([t["name"] for t in rows[2]["result"]["tools"]],
                             ["list_agents", "list_models", "list_sessions", "create_session", "send_message", "get_result"])
            self.assertEqual(rows[3]["result"], {})
            self.assertEqual(rows[4]["error"]["code"], -32601)
