"""Turn correlation, retries, and permission boundaries. No desktop required."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from io import BytesIO
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from adapters.claude.common import messaging
from adapters.claude.sandboxes.manager import ClaudeManager
from adapters.codex.common import questions, steering
from adapters.codex.common.app_server import find_reply
from adapters.codex.desktop import Codex
from core import completion, store
from core.questions import choice, explicit, question_id
from mcp.server import interrupted
from mcp.tools import dispatch, invoke, tools


SID = str(uuid4())
ORIGIN = str(uuid4())
RID = "fixture10"
MARKER = f"[linkora:{RID}]"
TITLE = "Pick a color?"
LABELS = ["Amber", "Blue"]
ITEM = choice("call", TITLE, LABELS)
FINAL = dict(type="agentMessage", phase="final_answer", text="Ready")
USER = dict(type="userMessage", content=[{"text": MARKER + " test"}])
CARD = dict(type="agentMessage", id="call", questions=[dict(title=TITLE, options=LABELS)])
JSON = json.dumps(dict(type="question", question=TITLE, options=LABELS))


class Local(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(dir="/tmp")))
        self.enterContext(patch.object(store, "STATE", self.root))
        self.path = self.root / "fixture.jsonl"
        self.path.touch()


class ExtractionTests(Local):
    def test_only_explicit_single_bounded_questions(self):
        for labels in (None, [], ["a"], ["a", " A"], ["ok", 2], ["x", "x\n"], ["x", "a"*257]):
            self.assertIsNone(choice("id", "Title", labels))
        for text in ("Free text?", "Example " + JSON, JSON + " 2", "{}", JSON[:-1] + ',"extra":1}',
                     "{not json", "[]", '{"type":"question","options":[1,2]}'):
            self.assertIsNone(explicit(text))
        self.assertEqual(explicit(JSON)["options"], LABELS)
        self.assertEqual(explicit("```json\n" + JSON + "\n```\n\nNote.")["options"], LABELS)

    def claude(self, error=False, side=False, compact=False):
        def row(kind, content=None, **fields):
            obj = dict(type=kind, uuid=str(uuid4()), sessionId=SID, entrypoint="claude-desktop",
                       message={"id":"msg", "content":content or []})
            with self.path.open("a") as f:
                print(json.dumps({**obj, **fields}), file=f)
        cursor = messaging.checkpoint(self.path)
        row("user", MARKER, turnOrigin="peer", turnPromptId="first")
        card = dict(type="tool_use", name="mcp__ccd_turn__wrap_up", id="call",
                    input=dict(ask=TITLE, actions=[dict(label=s) for s in LABELS], recap="hidden", blocked=True))
        row("assistant", [card], isSidechain=side)
        row("user", [dict(type="tool_result", tool_use_id="call", is_error=error, content="hidden")])
        if compact:
            row("user", "summary", isCompactSummary=True, turnPromptId="first")
        row("assistant", message=dict(id="final", content="Ready", stop_reason="end_turn"))
        row("system", subtype="stop_hook_summary")
        row("cost-state")
        req = dict(op="result", sid=SID, cursor=cursor, marker=MARKER, wait=0)
        return lambda: messaging.watch(self.path, req, None)

    def test_wrap_up_is_a_suggestion_until_next_input(self):
        read = self.claude()
        self.assertEqual(read()["_choice"], ITEM)
        self.assertNotIn("hidden", str(read()))
        with self.path.open("a") as f:
            print(json.dumps(dict(type="user", turnOrigin="human")), file=f)
        self.assertNotIn("_choice", read())
        self.assertEqual(read()["text"], "Ready")

    def test_no_unconfirmed_or_pre_compaction_suggestion(self):
        for fields in (dict(side=True), dict(error=True), dict(compact=True)):
            self.assertNotIn("_choice", self.claude(**fields)())

    def test_async_card_after_last_user_only(self):
        def match(items):
            return find_reply(dict(id="turn", status="completed", items=[USER, *items, FINAL]), MARKER)
        self.assertEqual(match([CARD])["_choice"], ITEM)
        for items in ([CARD, USER], [dict(CARD, questions=[{}, {}])], [dict(CARD, questions=True)], []):
            self.assertNotIn("_choice", match(items))
        self.assertIsNone(find_reply(dict(items=[CARD, FINAL]), MARKER))
        only = find_reply(dict(id="turn", status="completed", items=[USER, CARD]), MARKER)
        self.assertEqual(only["_choice"], ITEM)
        self.assertNotIn("_choice", find_reply(dict(id="turn", status="completed",
                         items=[USER, dict(FINAL, text=JSON), USER]), MARKER))

    def test_saved_turn_drops_card_after_thread_advanced(self):
        client = Codex()
        client.rpc = Mock(return_value={"data":[dict(turnId="one", item=i) for i in [USER, CARD, FINAL]]})
        client.turns = Mock(return_value={"data":[dict(id="one", status="completed")]})
        self.assertEqual(client.saved(SID, "one", MARKER)["_choice"], ITEM)
        client.turns.return_value["data"][0]["id"] = "two"
        self.assertNotIn("_choice", client.saved(SID, "one", MARKER))


class AnswerTests(Local):
    def setUp(self):
        super().setUp()
        self.launch = self.enterContext(patch.object(completion, "launch"))
        self.calls = []
        self.enterContext(patch.object(Codex, "__enter__", lambda s: s))
        self.enterContext(patch.object(Codex, "__exit__", lambda *args: None))
        self.enterContext(patch.object(Codex, "select_owner"))
        for cls in (ClaudeManager, Codex):
            self.enterContext(patch.object(cls, "prepare", return_value="before"))
            self.enterContext(patch.object(cls, "prepare_answer", return_value="end"))
            self.enterContext(patch.object(cls, "exchange", side_effect=self.exchange))

    def exchange(self, sid, marker, cursor, wire, wait):
        if marker == MARKER:
            return dict(status="done", text="Ready", turn="first", _choice=ITEM, _checkpoint="end")
        if wire:
            self.calls.append(wire)
        return dict(status="running")

    def start(self, agent):
        data = invoke(agent, "send_message", dict(sid=SID, message="ask", request_id=RID))
        self.assertFalse(data["blocking"])
        self.assertNotIn("_choice", data)
        self.assertNotIn("_checkpoint", data)
        qid = data["question_id"]
        read = dict(request_id=RID, wait=0)
        self.assertEqual(invoke(agent, "get_result", read)["question_id"], qid)
        self.assertNotIn("question_id", invoke(agent, "get_result", dict(read, offset=1)))
        return dict(question_id=qid, answer="Blue")

    def test_public_contract_and_stale_or_invalid_answer(self):
        for agent in ("codex", "claude_manager", "claude_desktop"):
            ts = tools(agent)
            self.assertEqual(len(ts), 6)
            fields = next(t["inputSchema"]["properties"] for t in ts if t["name"] == "send_message")
            self.assertTrue({"answer", "question_id"} <= fields.keys())
        args = self.start("codex")
        for extra in ({"message":"x"}, {"follow_up_to":RID}, {"request_id":"forced"}, {"sid":ORIGIN},
                      {"answer":"Other"}, {"question_id":"bad"}, {"question_id":RID + "." + "f"*24}):
            with self.assertRaises(ValueError):
                invoke("codex", "send_message", {**args, **extra})
        with self.assertRaisesRegex(ValueError, "mismatch"):
            invoke("claude_manager", "send_message", args)
        Codex.prepare_answer.return_value = "later"
        with self.assertRaisesRegex(ValueError, "inactive"):
            invoke("codex", "send_message", args)
        self.assertFalse(self.calls)
        self.launch.assert_not_called()

    def race(self, agent):
        args = self.start(agent)
        def answer(i):
            try:
                return invoke(agent, "send_message", {**args, "answer":LABELS[i % 2]})
            except ValueError as exc:
                return str(exc)
        with ThreadPoolExecutor(6) as pool:
            list(pool.map(answer, range(16)))
        self.assertEqual(len(self.calls), 1)
        self.assertIn("Selected option: ", self.calls[0])
        self.assertEqual(invoke(agent, "send_message", args)["reason"], "answer_recorded")
        self.assertNotIn("question_id", invoke(agent, "get_result", dict(request_id=RID)))
        self.launch.assert_not_called()
        with closing(store.database()) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM tickets").fetchone()[0], 2)
            self.assertNotIn(TITLE, str([tuple(r) for r in db.execute("SELECT * FROM tickets")]))

    def test_claude_race(self):
        self.race("claude_manager")

    def test_codex_race(self):
        self.race("codex")

    def test_busy_and_racing_answer_never_enters_fifo(self):
        args = self.start("codex")
        with closing(store.database()) as db:
            store.reserve(db, "codex", SID, "later_task", "digest", "")
        with self.assertRaisesRegex(ValueError, "busy"):
            invoke("codex", "send_message", args)
        self.assertFalse(self.calls)
        self.launch.assert_not_called()

    def test_notify_once_for_new_answer_even_after_retry(self):
        args = dict(self.start("claude_manager"), notify=True)
        with patch.object(completion, "check_origin", return_value="codex:"+ORIGIN):
            first = invoke("claude_manager", "send_message", args)
            second = invoke("claude_manager", "send_message", args)
        self.assertEqual(first["request_id"], second["request_id"])
        self.assertEqual(first["notification"], "watching")
        self.assertEqual(len(self.calls), 1)
        self.launch.assert_called_once_with(first["request_id"])

    def test_lost_receipt_uses_real_answer_ticket_and_never_replays(self):
        args = self.start("claude_manager")
        ClaudeManager.exchange.side_effect = [
            dict(status="done", text="Ready", turn="first", _choice=ITEM, _checkpoint="end"),
            TimeoutError()]
        result = dispatch("claude_manager", "claude_manager", "send_message", args, generated_id="generated")
        receipt = interrupted(dict(name="send_message", arguments=args, generated_id="generated"))
        self.assertEqual(result["status"], "unknown")
        self.assertEqual(receipt["request_id"], result["request_id"])
        count = ClaudeManager.exchange.call_count
        self.assertEqual(invoke("claude_manager", "send_message", args)["reason"], "answer_recorded")
        self.assertEqual(ClaudeManager.exchange.call_count, count)

    def test_cursor_race_does_not_send_or_queue(self):
        args = self.start("claude_manager")
        ClaudeManager.prepare_answer.side_effect = ValueError("busy")
        with self.assertRaisesRegex(ValueError, "busy"):
            invoke("claude_manager", "send_message", args)
        with patch("core.bridge.reserve", side_effect=ValueError("request_or_session_busy")):
            ClaudeManager.prepare_answer.side_effect = None
            with self.assertRaisesRegex(ValueError, "request_or_session_busy"):
                invoke("claude_manager", "send_message", args)
        self.launch.assert_not_called()
        self.assertFalse(self.calls)


class BlockingTests(Local):
    def setUp(self):
        super().setUp()
        self.path.write_text(json.dumps(dict(type="response_item", payload=dict(
            type="function_call", name="request_user_input", call_id="call"))) + "\n")
        self.writer = BytesIO()
        self.client = Codex()
        self.pending = questions.Pending(SID, "turn", MARKER, self.path, self.writer)
        self.client.pending = self.pending
        self.addCleanup(self.pending.close)
        self.params = dict(threadId=SID, turnId="turn", itemId="call", isBlocking=True,
                           questions=[dict(id="color", question=TITLE, options=[dict(label=s) for s in LABELS])])
        self.event = dict(method="item/tool/requestUserInput", id=17, params=self.params)
        self.thread = self.enterContext(patch.object(questions, "threading", Event=threading.Event))

    def event_read(self, msg):
        self.client.buf.extend(json.dumps(msg).encode() + b"\n")
        self.client.p = Mock(stdin=self.writer)
        return self.client.read_event(0)

    def test_reject_approval_secret_wrong_turn_and_unknown_call(self):
        q = self.params["questions"][0]
        for change in (dict(threadId=ORIGIN), dict(turnId="old"), dict(isBlocking=False),
                       dict(itemId="permission"), dict(questions=[dict(q, isSecret=True)]),
                       dict(questions=[q, q]), dict(questions=[]), dict(questions=[dict(q, options=None)])):
            self.assertFalse(self.pending.open(dict(self.event, params={**self.params, **change})))
        self.path.write_text(self.path.read_text().replace("request_user_input", "permission"))
        self.assertFalse(self.pending.open(self.event))
        self.event_read(dict(self.event, method="item/commandExecution/requestApproval"))
        self.assertIn("error", json.loads(self.writer.getvalue()))
        self.thread.Thread.assert_not_called()

    def test_server_resolved_discards_prompt_without_writing(self):
        self.event_read(self.event)
        self.assertTrue(self.pending.flag.exists())
        for sid in [ORIGIN, SID]:
            self.event_read(dict(method="serverRequest/resolved", params=dict(threadId=sid, requestId=17)))
            self.assertEqual(self.pending.flag.exists(), sid != SID)
        self.assertEqual(self.pending.handle(dict(turn="turn", key="call", answer="Blue")), {})
        self.assertEqual(self.writer.getvalue(), b"")

    def test_real_control_socket_single_rpc_and_callback_inheritance(self):
        self.event_read(self.event)
        with closing(store.database()) as db:
            store.reserve(db, "codex", SID, RID, "task", "")
            db.execute("INSERT INTO notifications VALUES(?,?,'watching',unixepoch()+60)", (RID,"claude_manager:"+ORIGIN))
        self.client.turns = Mock(return_value=dict(data=[dict(status="inProgress", id="turn", items=[USER])]))
        self.client.latest_activity = Mock(return_value={})
        self.client.p = None
        self.enterContext(patch.object(Codex, "__enter__", lambda _: self.client))
        self.enterContext(patch.object(Codex, "__exit__", lambda *args:None))
        with steering.listen(SID, MARKER) as server, ThreadPoolExecutor(1) as pool:
            server.settimeout(3)
            def calls():
                for _ in range(3):
                    steering.accept(server, self.client.rpc, SID, "turn", self.pending)
            task = pool.submit(calls)
            data = invoke("codex", "get_result", dict(request_id=RID, wait=60))
            self.assertEqual((data["question"], data["blocking"]), (TITLE, True))
            self.assertEqual(self.pending.handle(dict(turn="old", key="call", answer="Amber")), {})
            args = dict(question_id=data["question_id"], answer="Blue")
            result = invoke("codex", "send_message", args)
            self.assertEqual((result["request_id"], result["delivery"]), (RID, "submitted"))
            self.assertEqual(interrupted(dict(name="send_message", arguments=args))["request_id"], RID)
            self.event_read(self.event)
            self.assertIsNone(self.pending.item)
            task.result(2)
            with self.assertRaisesRegex(ValueError, "inactive"):
                invoke("codex", "send_message", args)
        self.assertEqual(json.loads(self.writer.getvalue()), {"id":17, "result":{"answers":{"color":{"answers":["Blue"]}}}})
        with closing(store.database()) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM tickets").fetchone()[0], 1)
            self.assertEqual(store.notification(db, RID), {"notification":"watching"})

    def test_question_notice_once_and_final_watch_survives(self):
        with closing(store.database()) as db:
            store.reserve(db, "codex", SID, RID, "task", "")
            db.execute("INSERT INTO notifications VALUES(?,?,'watching',unixepoch()+60)", (RID,"claude_manager:"+ORIGIN))
        closed = Mock(wait=Mock(return_value=False), is_set=Mock(return_value=False))
        qid = question_id("codex", SID, RID, "turn", dict(ITEM, blocking=True))
        with patch.object(ClaudeManager, "notification_ready", return_value=True), \
             patch.object(ClaudeManager, "notify", return_value="delivered") as notify:
            completion.question_notice(RID, qid, closed)
            completion.question_notice(RID, qid, closed)
            notify.assert_called_once_with(ORIGIN, f"Codex 等待选择 {RID}。")
        with closing(store.database()) as db:
            self.assertEqual(store.notification(db, RID), {"notification":"watching"})
            self.assertEqual(store.notification(db, qid), {"notification":"delivered"})

    def test_caller_read_consumes_prompt_but_not_completion(self):
        origin = "claude_manager:" + ORIGIN
        qid = question_id("codex", SID, RID, "turn", dict(ITEM, blocking=True))
        with closing(store.database()) as db:
            store.reserve(db, "codex", SID, RID, "task", "")
            db.execute("INSERT INTO notifications VALUES(?,?,'watching',unixepoch()+60)", (RID, origin))
        data = dict(status="running", blocking=True, question_id=qid)
        with patch.object(completion, "request", return_value=data), patch.object(ClaudeManager, "notify") as notify:
            completion.read_result("codex", dict(request_id=RID), {"claudecode/sessionId":ORIGIN}, "claude_manager")
            completion.question_notice(RID, qid, Mock(wait=Mock(return_value=False)))
            notify.assert_not_called()
        with closing(store.database()) as db:
            self.assertEqual(store.notification(db, RID), {"notification":"watching"})
            self.assertEqual(store.notification(db, qid), {"notification":"consumed"})
