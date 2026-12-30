"""No desktop input or requests to a model. Exercise the two MCP first-turn flows."""
from contextlib import closing
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

from core import bridge, store
from adapters.claude.common import messaging as guest
from adapters.claude.sandboxes.manager import ClaudeManager
from adapters.codex.desktop import Codex
from mcp.tools import invoke


class NewSessionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.enterContext(patch.object(store, "STATE", self.root))
        self.enterContext(patch("platforms.macos.process.ROOT", self.root))
        self.launch = self.enterContext(patch("adapters.codex.desktop.ensure_app", return_value=False))
        self.show = self.enterContext(patch("adapters.codex.desktop.open_app"))
        self.enterContext(patch("adapters.codex.desktop.desktop"))
        self.sid = str(uuid4())
        self.args = dict(request_id="first0001", cwd=str(self.root), message="private-prompt",
                         model="demo", effort="low")
        self.enterContext(patch.object(Codex, "__enter__", lambda client: client))
        self.models = self.enterContext(patch.object(Codex, "models", return_value={"demo": ["low"]}))
        self.rpc = self.enterContext(patch.object(Codex, "rpc", side_effect=self.server))
        self.event = self.enterContext(patch.object(Codex, "read_event", return_value={
            "method": "turn/completed", "params": {"threadId": self.sid,
                                                   "turn": {"id": "t1", "status": "completed"}}}))

    def server(self, method, **opts):
        if method == "thread/start":
            return {"cwd": str(self.root), "thread": {"id": self.sid, "cwd": str(self.root),
                        "source": "vscode"}, "model": "demo", "reasoningEffort": "low"}
        if method == "turn/start":
            self.prompt = opts["input"][0]["text"]
            return {"turn": {"id": "t1"}}
        if method == "thread/items/list":
            return {"data": [{"turnId": "t1", "item": item} for item in [
                {"type": "userMessage", "content": [{"text": self.prompt}]},
                {"type": "agentMessage", "phase": "final_answer", "text": "done"}]]}
        raise AssertionError(method)

    def terminal(self):
        end = time.monotonic() + 2
        while time.monotonic() < end:
            with closing(bridge.database()) as db:
                row = db.execute("SELECT state FROM tickets WHERE id='first0001'").fetchone()
            if row["state"] not in ("pending", "starting", "running"):
                return row["state"]
            time.sleep(.01)
        self.fail("worker not finished")

    def test_codex_new_settings_receipt_and_no_repeat(self):
        result = invoke("codex", "create_session", self.args)
        self.show.assert_not_called()
        self.assertEqual(result["delivery"], "accepted")
        self.assertEqual(result["sid"], self.sid)
        self.assertEqual(self.terminal(), "done")
        self.assertEqual(self.rpc.call_args_list[0].kwargs, dict(
            model="demo", config={"model_reasoning_effort": "low"}, cwd=str(self.root)))
        self.assertTrue(self.prompt.startswith("[linkora:first0001]"))
        self.assertTrue(invoke("codex", "create_session", self.args)["replayed"])
        self.assertEqual(invoke("codex", "get_result", {"request_id": "first0001"})["text"], "done")
        with self.assertRaisesRegex(ValueError, "conflict"):
            invoke("codex", "create_session", {**self.args, "effort": "high"})
        self.assertEqual(sum(c.args[0] == "turn/start" for c in self.rpc.call_args_list), 1)
        self.assertNotIn(b"private-prompt", (self.root / "requests.db").read_bytes())

    def test_cold_start_opens_only_new_thread_and_does_not_retry_on_link_failure(self):
        from core.errors import LaunchIssue
        self.launch.return_value = True
        self.show.side_effect = LaunchIssue("desktop", "launch_failed", "open the app")
        result = invoke("codex", "create_session", self.args)
        self.assertEqual(self.terminal(), "done")
        self.assertEqual(result["display"], "open_link_manually")
        self.assertEqual(self.show.call_args.args[1], f"codex://threads/{self.sid}")
        self.assertTrue(invoke("codex", "create_session", self.args)["replayed"])
        self.show.assert_called_once()
        self.assertEqual(sum(c.args[0] == "turn/start" for c in self.rpc.call_args_list), 1)

    def test_codex_first_turn_can_add_a_late_notice_without_starting_again(self):
        import threading
        from core import completion
        from mcp.tools import dispatch
        origin = str(uuid4())
        meta = {"claudecode/sessionId":origin}
        gate = threading.Event()
        event = self.event.return_value
        self.event.side_effect = lambda *a, **kw: gate.wait(5) and event
        with patch.object(ClaudeManager, "notification_origin", return_value=origin), \
                patch.object(ClaudeManager, "notification_ready", return_value=True), \
                patch.object(ClaudeManager, "notify", return_value="delivered") as notify, \
                patch.object(completion, "launch") as launch:
            try:
                receipt = dispatch("codex","codex","create_session",self.args,origin=meta)
                self.assertNotIn("notification", receipt)
                args = dict(request_id="first0001",notify=True)
                active = dict(id="t1", status="inProgress",
                              items=[dict(type="userMessage",content=[{"text":self.prompt}])])
                with patch.object(Codex, "turns", return_value={"data":[active]}):
                    current = dispatch("codex","codex","get_result",args,origin=meta)
                    self.assertEqual((current["status"], current["notification"]), ("running", "watching"))
            finally:
                gate.set()
            self.assertEqual(self.terminal(), "done")
            completion.worker("first0001")
            self.assertEqual(dispatch("codex","codex","get_result",args,origin=meta)["text"], "done")
            launch.assert_called_once_with("first0001")
            notify.assert_called_once_with(origin, "Codex 已完成 first0001。")
            self.assertEqual(sum(c.args[0] == "turn/start" for c in self.rpc.call_args_list), 1)

    def test_detached_owner_finishes_first_turn_and_delivers_once(self):
        import io
        from core import completion
        origin = "claude_manager:" + str(uuid4())
        payload = json.dumps(["codex", origin, dict(self.args, wait=0)])
        with patch.object(ClaudeManager, "notification_ready", return_value=True), \
                patch.object(ClaudeManager, "notify", return_value="delivered") as notify, \
                patch.object(completion, "launch") as launch:
            for replay in (False, True):
                with patch("sys.stdin", io.StringIO(payload)), patch("sys.stdout", io.StringIO()) as out:
                    completion.start_worker()
                result = json.loads(out.getvalue())
                if replay:
                    self.assertTrue(result["replayed"])
                    self.assertEqual(result["notification"], "delivered")
                else:
                    self.assertEqual(result["notification"], "watching")
            launch.assert_not_called()
            notify.assert_called_once()
            self.assertEqual(notify.call_args.args[0], origin.split(":")[1])
        result = invoke("codex", "get_result", {"request_id": "first0001"})
        self.assertEqual((result["notification"], result["text"]), ("delivered", "done"))
        self.assertEqual(sum(c.args[0] == "turn/start" for c in self.rpc.call_args_list), 1)

    def test_detached_language_snapshot_and_replay(self):
        import io
        from core import completion
        origin = "claude_manager:" + str(uuid4())
        with patch.object(completion, "launch") as launch, patch("core.language.current", return_value="fr"):
            proc = launch.return_value
            proc.stdout = io.StringIO('{"status":"pending"}\n')
            completion.start_detached("codex", origin, dict(self.args, wait=2))
            payload = "".join(call.args[0] for call in proc.stdin.write.call_args_list)
        with patch("sys.stdin", io.StringIO(payload)), patch("sys.stdout", io.StringIO()) as out:
            completion.start_worker()
        self.assertTrue(self.prompt.endswith("private-prompt\n\nRépondez en français."))
        self.assertEqual(json.loads(out.getvalue())["text"], "done")
        self.assertTrue(invoke("codex", "create_session", self.args)["replayed"])
        self.assertEqual(sum(c.args[0] == "turn/start" for c in self.rpc.call_args_list), 1)

    def test_inline_first_turn_no_redundant_callback(self):
        import io
        from core import completion
        payload = json.dumps(["codex", "claude_manager:" + str(uuid4()), dict(self.args, wait=2)])
        with patch("sys.stdin", io.StringIO(payload)), patch("sys.stdout", io.StringIO()) as out, \
                patch.object(completion, "worker") as worker:
            completion.start_worker()
        worker.assert_not_called()
        result = json.loads(out.getvalue())
        self.assertEqual((result["status"], result["text"]), ("done", "done"))
        self.assertNotIn("notification", result)

    def test_invalid_effort_before_worktree(self):
        with patch("core.session.workspace") as select:
            result = invoke("codex", "create_session", {**self.args, "worktree": True, "effort": "max"})
            self.assertEqual(result["reason"], "unsupported_model_or_effort")
            select.assert_not_called()
        self.rpc.assert_not_called()

    def test_settings_mismatch_prevents_delivery(self):
        reply = self.server("thread/start")
        reply["reasoningEffort"] = "high"
        self.rpc.side_effect = [reply]
        result = invoke("codex", "create_session", self.args)
        self.assertEqual(result["reason"], "codex_start_mismatch")
        self.assertEqual(result["delivery"], "not_sent")
        self.rpc.assert_called_once()

    def test_first_turn_timeout_no_resend(self):
        self.rpc.side_effect = [self.server("thread/start"), TimeoutError()]
        result = invoke("codex", "create_session", self.args)
        self.assertEqual(result["status"], "unknown")
        self.assertEqual(invoke("codex", "create_session", self.args)["status"], "unknown")
        self.assertEqual(self.rpc.call_count, 2)

    def test_effort_only_checks_the_effective_model(self):
        self.event.side_effect = AssertionError("early notification should be used")
        original = Codex.first_turn
        def early(client, sid, text):
            client.early_completion = self.event.return_value
            return original(client, sid, text)
        with patch.object(Codex, "first_turn", early):
            args = self.args.copy()
            del args["model"]
            result = invoke("codex", "create_session", args)
            self.assertEqual(result["model"], "demo")
            self.assertNotIn("model", self.rpc.call_args_list[0].kwargs)
            self.assertEqual(self.terminal(), "done")

    def test_no_false_success_on_failure(self):
        self.event.return_value["params"]["turn"]["status"] = "failed"
        invoke("codex", "create_session", self.args)
        self.assertEqual(self.terminal(), "failed")
        self.assertEqual(invoke("codex", "get_result", {"request_id": "first0001"})["status"], "failed")

    def test_manager_first_turn_must_match(self):
        # A tracked manual ticket from the previous release must remain readable.
        import hashlib
        _, text = bridge.wire_text("first0001", self.args["message"])
        cursor = {"digest": hashlib.sha256(text.encode()).hexdigest(), "cwd":str(self.root)}
        with closing(bridge.database()) as db:
            db.execute("INSERT INTO tickets(id,agent,digest,cursor,state) VALUES(?,?,?,?,?)",
                       ("first0001","claude","start:legacy",json.dumps(cursor),"needs_ui"))
        path = self.root / "example.jsonl"
        def attach(sid, info):
            return guest.bind_draft(path, sid, **info)["cursor"]
        def write(content, cwd):
            row = dict(type="user", entrypoint="claude-desktop", sessionId=self.sid, cwd=cwd,
                       message={"content": [{"type": "text", "text": content}]})
            path.write_text(json.dumps(row) + "\n")
        with patch.object(ClaudeManager, "bind", side_effect=attach), patch.object(
                ClaudeManager, "exchange", return_value={"status": "done", "text": "OK"}) as read:
            opts = {"request_id": "first0001"}
            self.assertEqual(bridge.request("claude_manager", **opts)["status"], "needs_ui")
            for body, cwd in ((text + "x", str(self.root)), (text, "/another")):
                write(body, cwd)
                with self.assertRaisesRegex(ValueError, "mismatch"):
                    bridge.request("claude_manager", sid=self.sid, **opts)
            read.assert_not_called()
            write(text, str(self.root))
            self.assertEqual(bridge.request("claude_manager", sid=self.sid, **opts)["text"], "OK")
            self.assertIsNone(read.call_args.args[3])
            self.assertEqual(read.call_args.args[2][-1], {"composer": cursor["digest"]})
            with self.assertRaisesRegex(ValueError, "session_mismatch"):
                bridge.request("claude_manager", sid=str(uuid4()), **opts)

    def test_changed_session_stops_internal_settings_before_send(self):
        args = dict(sid=self.sid, message="x", model="demo", effort="low", wait=0)
        with patch.object(Codex, "prepare", side_effect=["t1","t2","t2","t2"]), patch.object(
                Codex, "sessions", return_value=[{"name":"test", "id": self.sid}]), patch(
                "adapters.gui.controls", return_value="ax"), patch.object(
                Codex, "exchange", return_value={"status": "pending"}) as send:
            with self.assertRaisesRegex(RuntimeError, "session_changed"):
                invoke("codex", "send_message", args)
            send.assert_not_called()
            result = invoke("codex", "send_message", args)
            self.assertEqual(result["settings_checked_by"], "ax")
            send.assert_called_once()

    def test_limit_is_not_a_successful_reply(self):
        reader = guest.Reply(self.sid, "[linkora:first0001]", draft=True)
        def feed(role, content, **opts):
            reader.feed(dict(uuid=str(uuid4()), entrypoint="claude-desktop", type=role,
                             sessionId=self.sid, message={"id": "m", "content": content,
                             "stop_reason": "end_turn"}, **opts))
        feed("user", "[linkora:first0001] Peer")
        feed("assistant", [{"type": "text", "text": "Usage limit reached"}], isApiErrorMessage=True)
        feed("system", "", subtype="stop_hook_summary")
        self.assertIsNone(reader.answer())
        self.assertEqual(reader.failure, "claude_usage_limit")


class CodexSettingsTests(unittest.TestCase):
    def test_same_settings_need_no_desktop_permission(self):
        client = Codex()
        client.observed = {"id": "session", "model": "demo", "reasoningEffort": "low"}
        with patch("adapters.gui.desktop_operation", side_effect=AssertionError):
            self.assertEqual(client.configure(None, "session", "turn", "demo", "low"), "app_server")

    def test_mismatched_persisted_settings_block_the_send(self):
        from contextlib import ExitStack
        client = Codex()
        client.observed = {"id": "session", "model": "demo", "reasoningEffort": "low"}
        with ExitStack() as stack, patch("adapters.gui.desktop_operation", return_value=ExitStack()), \
                patch("adapters.gui.configure", return_value="ax"):
            with self.assertRaisesRegex(RuntimeError, "codex_settings_mismatch"):
                client.configure(stack, "session", "turn", "demo", "medium")

    def test_queue_does_not_navigate_to_an_idle_thread(self):
        client = Codex()
        client.bin = "codex"
        with patch("adapters.codex.desktop.open_app") as launch, patch("subprocess.run") as queue, \
                patch("time.monotonic", side_effect=range(1, 32)), patch("time.sleep"), \
                patch.object(client, "turns", return_value={"data": []}):
            client.exchange("session", "[test]", "", "message", 8)
            client.exchange("session", "[test]", "", None, 5)
            queue.assert_called_once()
            launch.assert_not_called()
