"""No user applications, GUI input or token use. All endpoints are fakes."""
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

from core import bridge, store
from adapters import gui
from adapters.claude.common import messaging as guest, transcript
from adapters.claude.sandboxes.manager import ClaudeManager, runtime
from core.errors import LaunchIssue
from mcp.tools import invoke, tools
from core.preview import draft


class GUITests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.enterContext(patch.object(store, "STATE", self.root))
        self.enterContext(patch("platforms.macos.process.ROOT", self.root))
        self.sid, self.new = str(uuid4()), str(uuid4())
        self.args = dict(request_id="auto1234", message="test", model="Haiku 5.5", effort="medium")
        self.idle = self.enterContext(patch.object(gui, "wait_for_idle", return_value={"counts":[1]}))
        self.helper = self.enterContext(patch.object(gui, "helper"))
        self.controls = self.enterContext(patch.object(gui, "controls", return_value="vision"))
        self.history = self.enterContext(patch.object(gui, "open_history"))
        self.checkpoint = self.enterContext(patch.object(ClaudeManager, "call", return_value={"cursor":[1,2,3]}))
        self.ready = self.enterContext(patch.object(ClaudeManager, "ready_for_gui"))
        self.enterContext(patch.object(runtime.ManagerRuntime, "unique_account"))
        self.sessions = self.enterContext(patch.object(ClaudeManager, "sessions", return_value=[
            dict(id=self.sid, name="test", state="idle")]))
        self.draft = self.enterContext(patch.object(ClaudeManager, "draft"))
        self.attach = self.enterContext(patch.object(ClaudeManager, "bind_submitted", return_value={
            "sid": self.new, "cursor": [1, 2, 0, "draft"]}))
        self.read = self.enterContext(patch.object(ClaudeManager, "exchange", return_value={"status": "done", "text": "OK"}))

    def create(self, **opts):
        return invoke("claude_manager", "create_session", {**self.args, **opts})

    def result(self, **opts):
        return invoke("claude_manager", "get_result", dict(request_id="auto1234", wait=0, **opts))

    def test_real_draft_route_never_requests_submission(self):
        self.draft.return_value = {"status": "open_requested", "delivery": "not_sent"}
        for args in ({"verify": True}, {"effort": "medium"}, {"model": "Haiku 5.5"}):
            data = draft("claude_manager", message="preview", **args)
            self.assertEqual(data["status"], "verified")
            self.assertEqual(data["delivery"], "not_sent")
            self.assertIs(self.controls.call_args.kwargs["submit"], False)
        self.read.assert_not_called()
        self.attach.assert_not_called()

    def test_draft_cannot_submit_or_interrupt_busy_session(self):
        for args in ({"message": "preview", "send": True}, {"message": "   ", "verify": True}):
            with self.assertRaises((ValueError, TypeError)):
                draft("claude_manager", **args)
        self.sessions.return_value = [dict(id=self.sid, name="busy", state="running")]
        result = draft("claude_manager", message="preview", verify=True)
        self.assertEqual((result["reason"], result["delivery"]), ("gui_busy", "not_sent"))
        self.draft.assert_not_called()
        self.controls.assert_not_called()

    def test_draft_stops_at_workspace_prompt(self):
        self.controls.side_effect = gui.issue("folder_confirmation_required")
        data = draft("claude_manager", message="preview", verify=True)
        self.assertEqual(data["reason"], "folder_confirmation_required")
        self.assertEqual(data["delivery"], "not_sent")
        self.assertTrue(data["draft_open_requested"])
        self.read.assert_not_called()

    def test_only_this_calls_new_worktree_enables_trust(self):
        args = {"message":"preview", "cwd":str(self.root), "verify":True}
        self.draft.return_value = {"status":"open_requested", "delivery":"not_sent"}
        draft("claude_manager", **args)
        self.assertFalse(self.controls.call_args.kwargs["trust_worktree"])
        with self.assertRaises((ValueError, TypeError)):
            draft("claude_manager", **{**args, "trust_worktree":True})
        meta = dict(worktree=True, cwd="/tmp/demo.linkora-auto1234", base_commit="test")
        with patch("core.preview.workspace", return_value=meta):
            out = draft("claude_manager", worktree=True, cwd=str(self.root))
            self.assertEqual(out["delivery"],"not_sent")
            self.assertTrue(self.controls.call_args.kwargs["trust_worktree"])
            self.assertEqual(self.controls.call_args.kwargs["cwd"],meta["cwd"])
            self.assertFalse(self.controls.call_args.kwargs["submit"])
        with patch("core.session.workspace", return_value=meta):
            self.controls.side_effect = gui.issue("folder_confirmation_required")
            out = self.create(worktree=True, cwd=str(self.root), request_id="another1")
            self.assertTrue(self.controls.call_args.kwargs["trust_worktree"])
            self.assertEqual(out["delivery"], "not_sent")
            self.assertEqual(out["reason"], "folder_confirmation_required")
        self.attach.assert_not_called()
        self.read.assert_not_called()

    def test_one_call_binds_correct_session_once(self):
        data = self.create()
        self.assertEqual((data["status"], data["sid"], data["delivery"]), ("pending", self.new, "received"))
        self.assertEqual(self.attach.call_args.args[0]["before"], [self.sid])
        self.assertEqual(self.draft.call_args.args[0], self.args["message"])
        self.assertEqual(self.controls.call_args.kwargs["draft"], self.draft.call_args.args[0])
        self.assertEqual(self.controls.call_args.kwargs["effort"], "medium")
        self.assertTrue(self.controls.call_args.kwargs["submit"])
        self.assertEqual(self.result()["text"], "OK")
        self.assertIsNone(self.read.call_args.args[3])
        self.assertTrue(self.create()["replayed"])
        self.controls.assert_called_once()
        self.draft.assert_called_once()
        self.assertEqual(store.pending("claude_manager"), [])

    def test_language_matches_composer_and_receipt_across_preference_changes(self):
        with patch("core.language.current", return_value="ja"):
            self.assertEqual(self.create()["sid"], self.new)
        text = "test\n\n日本語で返信してください。"
        self.assertEqual(self.draft.call_args.args[0], text)
        self.assertEqual(self.controls.call_args.kwargs["draft"], text)
        self.assertEqual(self.attach.call_args.args[0]["digest"], transcript.draft_digests(text))
        self.assertTrue(self.create()["replayed"])
        self.assertEqual(self.result()["text"], "OK")
        self.controls.assert_called_once()

    def test_language_overflow_stops_before_workspace_or_ui(self):
        with patch("core.language.current", return_value="en"), patch("core.session.workspace") as workspace:
            result = self.create(message="a" * 8192)
        self.assertEqual((result["delivery"], result["reason"]), ("not_sent", "invalid_message_max_8192_bytes"))
        workspace.assert_not_called()
        self.draft.assert_not_called()

    def test_wait_returns_answer_in_one_call(self):
        self.read.side_effect = lambda *a: {"status": "done", "text": "OK"}
        data = self.create(wait=2, limit=1)
        self.assertEqual((data["status"], data["text"], data["next_offset"]), ("done", "O", 1))
        self.assertEqual(self.create(wait=1)["text"], "OK")
        self.controls.assert_called_once()
        self.draft.assert_called_once()

    def test_idle_timeout_does_not_open_window(self):
        self.idle.side_effect = gui.issue("gui_busy")
        result = self.create()
        self.assertEqual((result["reason"], result["delivery"]), ("gui_busy", "not_sent"))
        self.draft.assert_not_called()
        self.controls.assert_not_called()

    def test_interruption_after_open_does_not_retry(self):
        self.controls.side_effect = gui.issue("gui_interrupted")
        result = self.create()
        self.assertEqual((result["reason"], result["delivery"]), ("gui_interrupted", "not_sent"))
        self.assertTrue(result["draft_open_requested"])
        self.assertIn("get_result", result["action"])
        self.assertIn("Do not resend", result["action"])
        self.assertEqual(self.controls.call_args.kwargs["idle"], self.idle.return_value)
        self.assertTrue(self.create()["replayed"])
        self.draft.assert_called_once()
        self.controls.assert_called_once()
        self.attach.assert_not_called()

    def test_bad_wait_does_not_trigger_a_draft(self):
        for opts in ({"wait": 601}, {"wait": 3, "send": False}, {"limit": 0}):
            with self.assertRaises(ValueError):
                self.create(**opts)
        self.draft.assert_not_called()
        self.controls.assert_not_called()

    def test_draft_and_native_are_isolated(self):
        for params in ({"draft":True}, {"send":False}, {"target":"claude_desktop"}):
            with self.assertRaises(ValueError):
                self.create(**params)
        self.controls.assert_not_called()
        self.draft.assert_not_called()
        self.assertNotIn("ui_checked", str(tools("claude_manager")))

    def test_driver_fails_before_submit(self):
        self.controls.side_effect = gui.issue("claude_usage_limit")
        data = self.create()
        self.assertEqual((data["delivery"],data["reason"]), ("not_sent","claude_usage_limit"))
        self.assertEqual(self.result()["status"], "rejected")
        self.attach.assert_not_called()
        self.read.assert_not_called()

    def test_blocked_draft_can_bind_only_after_explicit_manual_submission(self):
        self.controls.side_effect = gui.issue("folder_confirmation_required")
        data = self.create(cwd=str(self.root))
        self.assertIn("get_result", data["action"])
        self.assertEqual(self.result()["status"], "rejected")
        with patch.object(ClaudeManager, "bind", return_value=[1, 2, 0, "draft"]) as bind:
            with self.assertRaisesRegex(ValueError, "preexisting_session"):
                self.result(sid=self.sid)
            bind.assert_not_called()
            bind.side_effect = ValueError("draft_identity_mismatch")
            from mcp.worker import call
            error, failed = call("claude_manager", "codex", {"name":"get_result", "arguments":{
                "request_id":"auto1234", "sid":self.new, "wait":0}})
            self.assertTrue(failed)
            self.assertFalse(error["retryable"])
            self.assertIn("Do not resend", error["action"])
            with self.assertRaisesRegex(ValueError, "draft_identity_mismatch"):
                self.result(sid=self.new)
            bind.side_effect = None
            self.assertEqual(self.result(sid=self.new)["text"], "OK")
            self.assertEqual(bind.call_args.args, (self.new, dict(cwd=str(self.root.resolve()),
                             digest=transcript.draft_digests(self.args["message"]))))
            self.assertEqual(self.result()["status"], "done")
        self.attach.assert_not_called()
        self.draft.assert_called_once()
        self.controls.assert_called_once()

    def test_discovery_retries_only_timeout_once(self):
        timeout = subprocess.TimeoutExpired("agents", 6)
        with patch.object(guest, "resolve", side_effect=[timeout, []]) as discover:
            self.assertEqual(guest.main(dict(op="sessions")), {"sessions": []})
            self.assertEqual(discover.call_count, 2)
        with patch.object(guest, "resolve", side_effect=timeout) as discover:
            with self.assertRaises(subprocess.TimeoutExpired):
                guest.main(dict(op="sessions"))
            self.assertEqual(discover.call_count, 2)
            with self.assertRaises(subprocess.TimeoutExpired):
                guest.main(dict(op="prepare", sid=self.new))
            self.assertEqual(discover.call_count, 3)

    def test_timeout_after_submit_no_retry(self):
        self.controls.side_effect = RuntimeError("desktop_submit_unconfirmed")
        self.attach.side_effect = [{"reason":"awaiting_new_session"}, self.attach.return_value]
        self.assertEqual(self.create()["delivery"], "unknown")
        self.assertTrue(self.create()["replayed"])
        with self.assertRaisesRegex(ValueError, "preexisting"):
            bridge.request("claude_manager", request_id="auto1234",sid=self.sid)
        self.assertEqual(self.result()["sid"], self.new)
        self.controls.assert_called_once()
        self.draft.assert_called_once()

    def test_busy_before_draft(self):
        self.sessions.return_value[0]["state"] = "running"
        self.assertEqual(self.create()["reason"], "gui_busy")
        self.draft.assert_not_called()
        self.controls.assert_not_called()

    def test_active_session_needs_no_desktop_or_sidebar_for_plain_messages(self):
        args = {"sid":self.sid, "message":"检查 a.py。\n只回复结果。", "request_id":"active01"}
        with patch.object(ClaudeManager, "prepare", return_value=[1,2,3]), \
                patch.object(gui, "desktop_operation", side_effect=AssertionError("unexpected GUI")):
            self.assertEqual(invoke("claude_manager", "send_message", args)["status"], "done")
            cursor, text = self.read.call_args.args[2:4]
            self.assertEqual(text, args["message"])
            self.assertEqual(cursor[3].keys(), {"peer"})
            self.assertTrue(invoke("claude_manager", "send_message", args)["replayed"])
            self.assertEqual(self.read.call_args.args[2:4], (cursor, None))
        self.sessions.assert_not_called()
        self.controls.assert_not_called()
        self.draft.assert_not_called()

    def test_settings_only_then_single_inbox_send(self):
        args = {"sid":self.sid,"message":"x","model":"Haiku 5.5","request_id":"existing1"}
        with patch.object(ClaudeManager, "prepare", return_value=[1,2,3]):
            self.read.return_value = {"status":"done","text":"OK"}
            data = invoke("claude_manager", "send_message", args)
            self.assertEqual(data["settings_checked_by"], "vision")
            self.assertEqual(data["text"], "OK")
            self.assertEqual(self.read.call_args.args[2][3].keys(), {"peer"})
            self.controls.assert_called_once_with("claude_manager",title="test",model="Haiku 5.5",effort=None)
            self.assertEqual(self.read.call_args.args[3], args["message"])
            self.assertTrue(invoke("claude_manager", "send_message", args)["replayed"])
            self.assertIsNone(self.read.call_args.args[3])
            self.controls.assert_called_once()

    def test_busy_peer_only_allows_a_verified_new_composer_in_background(self):
        self.sessions.return_value[0]["state"] = "busy"
        self.assertEqual(self.create()["reason"], "gui_busy")
        self.draft.assert_not_called()
        self.idle.return_value["isolatedDraft"] = True
        self.create(request_id="new_safe1")
        self.draft.assert_called_once()
        self.assertTrue(self.controls.call_args.kwargs["idle"]["isolatedDraft"])

    def test_uncertain_submission_never_retries_or_reposts(self):
        self.read.side_effect = [TimeoutError(), {"status":"pending"}]
        with patch.object(ClaudeManager, "prepare", return_value=[1,2,3]):
            args = {"sid":self.sid, "message":"x", "request_id":"guiuncertain"}
            self.assertEqual(invoke("claude_manager", "send_message", args)["status"], "unknown")
            self.assertEqual(self.read.call_args.args[3], "x")
            self.assertTrue(invoke("claude_manager", "send_message", args)["replayed"])
            self.assertIsNone(self.read.call_args.args[3])
            self.controls.assert_not_called()
            self.history.assert_not_called()
            self.sessions.assert_not_called()

    def test_changed_session_before_settings(self):
        self.checkpoint.return_value = {"cursor":[1,2,4]}
        with patch.object(ClaudeManager, "prepare", return_value=[1,2,3]):
            with self.assertRaisesRegex(LaunchIssue, "session_changed"):
                invoke("claude_manager", "send_message", {"sid":self.sid, "message":"x","effort":"medium"})
        self.controls.assert_not_called()
        self.read.assert_not_called()

    def test_duplicate_title_and_stale_token_are_rejected(self):
        self.sessions.return_value.append(dict(id=self.new, name="test", state="idle"))
        args = {"sid":self.sid, "message":"x", "effort":"medium"}
        with patch.object(ClaudeManager, "prepare", return_value=[1,2,3]):
            with self.assertRaisesRegex(LaunchIssue, "ambiguous_session_title"):
                invoke("claude_manager", "send_message", args)
            with self.assertRaises(ValueError):
                invoke("claude_manager", "send_message", dict(**args, ui_checked="stale"))
            self.read.assert_not_called()
            self.controls.assert_not_called()

    def test_ambiguous_new_ids_never_open_transcripts(self):
        rows = [{"sessionId":n} for n in (self.sid, self.new, str(uuid4()))]
        with patch.object(guest, "resolve", return_value=rows), patch.object(guest, "transcript") as read:
            data=guest.submitted(dict(before=[self.sid], wait=0, cwd=None))
            self.assertEqual(data["reason"], "ambiguous_new_session")
            read.assert_not_called()

    def test_scratch_does_not_open_concurrent_project_or_guess_between_scratch_chats(self):
        rows = [dict(sessionId=self.new, cwd="/home/u/scratch-workspaces/scratch-1"),
                dict(sessionId=str(uuid4()), cwd="/home/u/project")]
        match = dict(before=[], wait=0, cwd=None, digest="test")
        with patch.object(guest, "resolve", return_value=rows), patch.object(guest, "transcript") as read, \
             patch.object(guest, "bind_draft", return_value={"cursor": []}):
            self.assertEqual(guest.submitted(match)["sid"], self.new)
            rows[-1]["cwd"] = "/home/u/scratch-workspaces/scratch-2"
            self.assertEqual(guest.submitted(match)["reason"], "ambiguous_new_session")
            read.assert_called_once_with(self.new)

    def test_discovery_verifies_first_prompt_digest(self):
        path = self.root / "fixture"
        text = "test"
        row = dict(type="user",message=dict(content=text), sessionId=self.new, entrypoint="claude-desktop")
        path.write_text(json.dumps(row)+"\n")
        self.create()
        match = self.attach.call_args.args[0]
        with patch.object(guest, "resolve", return_value=[{"sessionId":self.sid},{"sessionId":self.new}]), \
                patch.object(guest,"transcript",return_value=path):
            self.assertEqual(guest.submitted(dict(match,wait=0))["sid"], self.new)
            self.assertEqual(guest.submitted(dict(match,wait=0,digest="bad"))["reason"],"draft_identity_mismatch")

    def test_desktop_narrowed_punctuation_preserves_full_message_binding(self):
        path = self.root / "fixture"
        text, rendered = "检查（原文），确认；完成。", "检查(原文),确认;完成。"
        digest = transcript.draft_digests(text)
        row = dict(type="user", uuid="a", turnOrigin="human", sessionId=self.new,
                   entrypoint="claude-desktop", cwd="/project")
        for body in (text, rendered):
            path.write_text(json.dumps(dict(row, message={"content":body}))+"\n")
            for key in [digest, digest[0]]:
                cursor = transcript.bind_draft(path, self.new, key, "/project")["cursor"]
                req = dict(op="result", sid=self.new, marker="", cursor=cursor, wait=0)
                self.assertEqual(guest.watch(path, req, None)["status"], "running")
            with self.assertRaisesRegex(ValueError, "identity_mismatch"):
                transcript.bind_draft(path, self.new, digest, "/elsewhere")
        for wrong in (rendered+" ", rendered.replace("确认","修改"), rendered.replace(";", "；")):
            path.write_text(json.dumps(dict(row,message={"content":wrong}))+"\n")
            with self.assertRaisesRegex(ValueError, "identity_mismatch"):
                transcript.bind_draft(path, self.new, digest, "/project")

    def test_desktop_lock_busy(self):
        with gui.desktop_operation():
            self.assertEqual(self.create()["reason"], "gui_busy")
            self.controls.assert_not_called()


class DesktopHelperTests(unittest.TestCase):
    def test_menu_feedback_contains_only_model_options(self):
        result = {"reason": "menu_not_verified", "field": "model",
                  "options": ["Haiku 5.5", "private transcript", "Sonnet 5.6", "Sonnet 5.6", "/tmp/private"]}
        data = gui.blocked(result, {"model": "Old model", "draft": "sensitive"}).result()
        self.assertEqual(data["delivery"], "not_sent")
        self.assertEqual(data["selection"], {"field": "model", "requested": "Old model",
                                              "options": ["Haiku 5.5", "Sonnet 5.6"]})
        self.assertNotIn("sensitive", str(data))
        result["reason"] = "approval_pending"
        self.assertNotIn("selection", gui.blocked(result, {}).result())

    def test_pasted_prompt_requires_one_whole_matching_pair(self):
        body = "[linkora:sample77] Peer message.\nReply OK"
        wrapped = '\n\n<pasted_content id="8b6a">\n' + body + '\n</pasted_content id="8b6a">\n'
        self.assertEqual(transcript.first_prompt(wrapped), body)
        for extra in [wrapped + "more", "before" + wrapped, wrapped.replace("8b6a", "aaa1", 1)]:
            self.assertNotEqual(transcript.first_prompt(extra), body)
        self.assertEqual(transcript.first_prompt(body), body)

    def test_scratch_reminder_is_separate_and_the_exact_text_is_still_required(self):
        original = "Create median.py"
        reminder = "<system-reminder>\nThe user started this session without choosing a project folder, so...\n</system-reminder>\n\n"
        block = '\n\n<pasted_content id="ab12">\n' + original + '\n</pasted_content id="ab12">\n'
        parts = [{"type":"text","text":reminder},{"type":"text","text":block}]
        self.assertEqual(transcript.first_prompt(parts), original)
        for extra in [parts + parts[1:], reminder + block, [{"type":"text","text":"other"}, parts[1]]]:
            self.assertNotEqual(transcript.first_prompt(extra), original)

    def test_result_is_not_an_unverified_click(self):
        app = self.enterContext(patch.object(gui, "installation"))
        app.return_value.path = "/tmp/Example Client.app"
        with patch.object(gui, "helper", return_value="mock"), patch.object(subprocess, "run") as call:
            call.return_value.stdout = '{"status":"blocked","reason":"screen_access_required"}'
            with self.assertRaisesRegex(LaunchIssue, "screen_access_required"):
                gui.controls("claude_manager",draft="x")
            call.return_value.stdout = '{"status":"verified","via":"ax"}'
            self.assertEqual(gui.controls("claude_manager", draft="preview"), "ax")
            self.assertFalse(json.loads(call.call_args.kwargs["input"])["submit"])
            self.assertEqual(json.loads(call.call_args.kwargs["input"])["appPath"], app.return_value.path)
            with self.assertRaisesRegex(RuntimeError,"submit_unconfirmed"):
                gui.controls("claude_manager",draft="[linkora:test001] x", submit=True)
            self.assertEqual(gui.controls("codex",title="test",model="A"), "ax")
            with self.assertRaisesRegex(LaunchIssue,"wrong_desktop"):
                gui.controls("unsupported",draft="x")
