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

    def test_guest_notice_rechecks_duplicate_process_records(self):
        from adapters.claude.common import messaging
        row = dict(pid=1, status="idle")
        req = dict(sid=SID, op="notice_ready", wait=0)
        with patch.object(messaging.sys, "platform", "linux"), \
                patch.object(messaging, "local_sessions", return_value=[row, dict(pid=2)]), \
                patch.object(messaging, "resolve", return_value=[row]) as resolve:
            self.assertEqual(messaging.notify(req)["identity"][0], 1)
            resolve.return_value = [row, dict(pid=2)]
            with self.assertRaisesRegex(ValueError, "session_not_active"):
                messaging.notify(req)

    def test_early_amendment_waits_only_for_original_append(self):
        from contextlib import nullcontext
        from adapters.claude.common import messaging
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "fixture.jsonl"
        path.touch()
        req = dict(op="steer", sid=SID, wait=2, marker=TAG, text="update", cursor=messaging.checkpoint(path))
        def append(left):
            self.assertTrue(0 < left <= 2)
            path.write_text(json.dumps(dict(self.start, entrypoint="claude-desktop", sessionId=SID,
                                            uuid=str(uuid4()))) + "\n")
            return True
        with patch.object(messaging.ipc(), "watch_file", return_value=nullcontext(append)), \
                patch.object(messaging, "deliver") as deliver:
            self.assertEqual(messaging.watch(path, req, {"status":"busy"})["status"], "pending")
            deliver.assert_called_once()
            path.write_text("")
            with self.assertRaisesRegex(ValueError, "turn_not_ready"):
                messaging.watch(path, dict(req, wait=0), {"status":"busy"})
            deliver.assert_called_once()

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
            for changed in [[st.st_dev, 9, 0, cursor[3]], [cursor[0], 9, 0, cursor[3]]]:
                self.assertEqual(messaging.watch(path, dict(req, cursor=changed), None)["text"], "hello")
            for changed in [cursor[:3], [cursor[0], 9, 1, cursor[3]], [*cursor[:2], st.st_size + 1, cursor[3]]]:
                with self.assertRaisesRegex(ValueError, "transcript_changed"):
                    messaging.watch(path, dict(req, cursor=changed), None)
            with self.assertRaisesRegex(ValueError, "peer_identity_mismatch"):
                messaging.watch(path, dict(req, cursor=[*cursor[:3], {"peer":"bad"}]), None)
            with self.assertRaisesRegex(ValueError, "transcript_changed"):
                messaging.watch(path, dict(req, op="notify"), None)
        with patch.object(messaging.sys, "platform", "darwin"), self.assertRaisesRegex(ValueError, "transcript_changed"):
            messaging.watch(path, req, None)

    def test_restart_requires_bound_prompt_and_proof_of_a_new_owner(self):
        from adapters.claude.common import messaging
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "history.jsonl"
        base = dict(entrypoint="claude-desktop", sessionId=SID)
        def row(event):
            return json.dumps(dict(base, uuid=str(uuid4()), **event)) + "\n"
        prefix = "{}\n"
        prompt = dict(self.start, timestamp="2025-01-01T00:00:00Z", turnPromptId="original")
        summary = dict(self.start, turnPromptId="original", isCompactSummary=True, message={"content":"summary"})
        path.write_text(prefix + row(prompt) + row(summary))
        digest = hashlib.sha256(prompt["message"]["content"].encode()).hexdigest()
        cursor = [path.stat().st_dev, -1, len(prefix), {"peer": digest}]
        req = dict(op="result", sid=SID, marker=TAG, cursor=cursor, wait=0)
        newer = dict(status="idle", startedAt=1735689700000)
        with patch.object(messaging.sys, "platform", "linux"), patch.object(messaging, "resolve") as live, \
                patch.object(messaging, "deliver") as send, patch.object(messaging.time, "time", return_value=1735689800):
            for rows in [[dict(newer, status="busy")], [dict(newer, startedAt=1735689500000)], [newer, newer]]:
                live.return_value = rows
                self.assertEqual(messaging.watch(path, req, None)["status"], "running")
            live.return_value = []
            with patch.object(Path, "read_text", return_value="500.0 0.0"):
                self.assertEqual(messaging.watch(path, req, None)["status"], "running")
            with patch.object(Path, "read_text", return_value="20.0 0.0"):
                self.assertEqual(messaging.watch(path, req, None)["reason"], "turn_interrupted")
            live.return_value = [newer]
            data = messaging.watch(path, req, None)
            self.assertEqual((data["status"], data["delivery"], data["reason"]),
                             ("failed", "received", "turn_interrupted"))
            def finish_during_check(sid):
                with path.open("a") as stream:
                    stream.write(row(self.answer) + row(self.stop))
                return [newer]
            live.side_effect = finish_during_check
            self.assertEqual(messaging.watch(path, req, None)["text"], "hello")
            send.assert_not_called()

    def test_replaced_history_never_searches_for_later_matches(self):
        from adapters.claude.common import messaging
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "history.jsonl"
        cursor = [0, 0, 0, {"composer": hashlib.sha256(b"body").hexdigest()}]
        req = dict(op="result", sid=SID, marker=TAG, cursor=cursor, wait=0)
        first = dict(type="user", turnOrigin="human", message={"content": "body"})
        def read(*events):
            path.write_text("".join(json.dumps({**dict(entrypoint="claude-desktop", sessionId=SID, uuid=str(uuid4())),
                                               **row}) + "\n" for row in events))
            return messaging.watch(path, req, None)
        with patch.object(messaging.sys, "platform", "linux"):
            self.assertEqual(read(first, self.answer, self.stop)["text"], "hello")
            with self.assertRaisesRegex(ValueError, "composer_identity_mismatch"):
                read(dict(first, message={"content": "other"}), first, self.answer, self.stop)
            with self.assertRaisesRegex(ValueError, "session_changed"):
                read(dict(first, sessionId=str(uuid4())), self.answer, self.stop)
            with self.assertRaisesRegex(ValueError, "transcript_changed"):
                read()

    def test_server_error_waits_for_same_turn_recovery(self):
        from adapters.claude.common import messaging
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "chat"
        path.touch()
        req = dict(op="result", sid=SID, marker=TAG, cursor=messaging.checkpoint(path), wait=0)
        def append(*events):
            with path.open("a") as f:
                for row in events:
                    print(json.dumps(dict(row, sessionId=SID, entrypoint="claude-desktop", uuid=str(uuid4()))), file=f)
        error = dict(type="assistant", isApiErrorMessage=True, error="server_error",
                     message={"model":"<synthetic>", "stop_reason":"tool_use", "content":"Connection lost"})
        append(self.start, error, error, dict(self.stop, preventedContinuation=True))
        with patch.object(messaging, "local_sessions", return_value=[dict(status="busy")]), \
                patch.object(messaging, "deliver") as deliver:
            self.assertEqual(messaging.watch(path, req, None)["status"], "running")
            messaging.watch(path, dict(req, op="steer", text="edit"), {"status":"busy"})
            self.assertTrue(deliver.call_args.kwargs["follow_up"])
            deliver.assert_called_once()
        def resumed(sid):
            append(dict(type="assistant", message={"id":"tool", "content":[{"type":"tool_use"}]}),
                   self.answer, self.stop)
            return [dict(status="idle")]
        with patch.object(messaging, "local_sessions", side_effect=resumed) as lookup:
            result = messaging.watch(path, req, None)
            self.assertEqual((result["status"], result["text"], result["tool_calls"]), ("done", "hello", 1))
            self.assertEqual(messaging.watch(path, req, None), result)
            lookup.assert_called_once_with(SID)
        with self.assertRaisesRegex(ValueError, "turn_not_active"):
            messaging.watch(path, dict(req, op="steer"), {"status":"busy"})

    def test_unrecovered_server_error_and_terminal_errors(self):
        from adapters.claude.common import messaging
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "chat"
        path.touch()
        req = dict(op="result", sid=SID, marker=TAG, cursor=messaging.checkpoint(path), wait=0)
        def read(code, *tail):
            error = dict(type="assistant", isApiErrorMessage=True, error=code, message={"content":"private"})
            path.write_text("".join(json.dumps(dict(row, entrypoint="claude-desktop", sessionId=SID,
                                                   uuid=str(uuid4()))) + "\n" for row in [self.start, error, *tail]))
            return messaging.watch(path, req, None)
        with patch.object(messaging, "local_sessions", return_value=[dict(status="idle")]) as lookup:
            result = read("server_error")
            self.assertEqual((result["status"], result["reason"]), ("failed", "claude_api_error"))
            self.assertNotIn("private", str(result))
            self.assertEqual(read("server_error", self.stop, self.answer)["reason"], "claude_api_error")
            self.assertEqual(read("authentication_error", self.answer)["reason"], "claude_api_error")
            self.assertEqual(read("rate_limit_error", self.answer)["reason"], "claude_usage_limit")
            with self.assertRaisesRegex(ValueError, "interleaved_turn"):
                read("server_error", dict(type="user", message={"content":"other"}), self.answer, self.stop)
            lookup.assert_called_once_with(SID)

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
