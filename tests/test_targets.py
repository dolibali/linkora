"""Public routing, catalog discovery and fail-closed recovery. No real UI or network."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from core import bridge, store
from adapters import destinations, gui
from platforms.macos import process as desktop
from adapters.claude.common import messaging as guest
from adapters.claude.sandboxes.manager import ClaudeManager
from adapters.codex.desktop import Codex
from mcp.tools import instructions, invoke, tools


class TargetTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.enterContext(patch.object(desktop, "ROOT", self.root))
        self.enterContext(patch.object(store, "STATE", self.root))
        self.sid = str(uuid4())
        self.enterContext(patch.dict("os.environ", {"DISPLAY":"", "WAYLAND_DISPLAY":""}))

    def test_single_and_multi_destination_contract(self):
        both = destinations(["claude", "codex", "claude_manager"])
        self.assertEqual(both, ("claude_manager", "codex"))
        self.assertEqual(len(tools(both)), 6)
        self.assertNotRegex(json.dumps(tools(both)).lower(), r"linkora|multi[ -]?agent|peer request")
        with patch.object(ClaudeManager, "probe") as probe, patch.object(Codex, "__enter__") as enter:
            self.assertEqual([r["target"] for r in invoke(both,"list_agents",{})["agents"]], list(both))
            probe.assert_not_called()
            for tool in tools(both)[1:]:
                self.assertIn("target", tool["inputSchema"]["required"])
                with self.assertRaisesRegex(ValueError, "target_required"):
                    invoke(both,tool["name"],{})
            enter.assert_not_called()
            enter.return_value.list_models.return_value = {"models":{"sample":["low"]}}
            self.assertEqual(invoke(both,"list_models",{"target":"codex"})["models"]["sample"],["low"])
            enter.assert_called_once()
        for option in ("draft", "send"):
            with self.assertRaisesRegex(ValueError, "invalid_tool"):
                invoke("claude_manager","create_session",{"message":"test","request_id":"task01",option:False})
        with self.assertRaisesRegex(ValueError,"missing_arguments"):
            invoke("codex","send_message",{"message":"never create by mistake"})

    def test_agent_intent_is_generic_and_only_enabled_destinations_are_advertised(self):
        with patch.dict(bridge.TARGETS, {"future_client": bridge.TARGETS["claude_manager"]}):
            self.assertIn("future_client", instructions("future_client"))
            self.assertNotRegex(instructions("future_client").lower(), "claude|codex")
            catalog = {t["name"]: t for t in tools("future_client")}
            self.assertEqual(len(catalog), 6)
            for name in ("create_session", "send_message"):
                schema = catalog[name]["inputSchema"]
                self.assertIn("another agent", catalog[name]["description"])
                self.assertIn("Skip introductions", schema["properties"]["message"]["description"])
                self.assertEqual(schema["properties"]["target"]["enum"], ["future_client"])
                self.assertNotIn("target", schema["required"])
            self.assertNotRegex(json.dumps(catalog).lower(), "claude|codex")

    def test_model_menu_does_not_wake_or_send(self):
        with patch.object(ClaudeManager,"sessions",return_value=[]), patch.object(gui,"inspect_models") as read, \
             patch.object(ClaudeManager,"exchange") as send, patch("adapters.claude.sandboxes.manager.ManagerRuntime") as runtime:
            read.return_value = {"models":["A","B"], "current":"B Low","via":"vision","current_efforts":["low"]}
            self.assertEqual(invoke("claude_manager","list_models",{})["models"],{"A":None, "B":["low"]})
            runtime.return_value.open_desktop.assert_not_called()
            runtime.return_value.unique_account.assert_called_once()
            send.assert_not_called()
        with patch.object(ClaudeManager,"sessions",return_value=[{"state":"running"}]), \
             patch.object(gui,"inspect_models") as read, patch("adapters.claude.sandboxes.manager.ManagerRuntime"):
            with self.assertRaisesRegex(desktop.LaunchIssue, "gui_busy"):
                invoke("claude_manager","list_models",{})
            read.assert_not_called()

    def test_manager_probe_distinguishes_screen_recording_from_accessibility(self):
        with patch.object(ClaudeManager, "probe", return_value="running"), patch.object(gui, "run_control") as run:
            invoke("claude_manager", "list_agents", {})
            run.assert_not_called()
            run.return_value = {"accessibility":"granted", "screen_capture":"denied", "unexpected":"ignored"}
            row = invoke("claude_manager", "list_agents", {"probe":True})["agents"][0]
            run.assert_called_once_with({"agent":"claude_manager", "operation":"permissions"})
            self.assertEqual((row["accessibility"], row["screen_capture"]), ("granted","denied"))
            self.assertNotIn("unexpected", row)
            self.assertEqual(gui.permissions("codex"), {"accessibility":"granted"})
            self.assertEqual(gui.permissions("claude_desktop"), {"accessibility":"granted"})
            run.side_effect = gui.issue("gui_busy")
            self.assertEqual(gui.permissions("claude_manager"), {"accessibility":"unknown", "screen_capture":"unknown"})

    def record(self, sid, name="test", archived=False):
        key = "local_" + str(uuid4())
        item = dict(sessionId=key, cliSessionId=sid, title=name, recordKind="ccd", isArchived=archived,
                    scratchPromptRecents=["never leak"])
        path = self.root / "a" / "b" / (key + ".json")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(item))

    def test_metadata_deduplication_archive_and_collision(self):
        active = str(uuid4())
        self.record(active,"active")
        self.record(self.sid)
        self.record(str(uuid4()),"old",True)
        with patch.object(guest,"DESKTOP_SESSIONS",self.root), patch.object(guest,"resolve",return_value=[
                {"sessionId":active,"status":"idle","name":"active"}]):
            rows = guest.main({"op":"sessions","history":True})["sessions"]
            self.assertEqual([r["id"] for r in rows],[active,self.sid])
            self.assertNotIn("never leak",str(rows))
            self.assertEqual(guest.restore_target(self.sid),{"name":"test"})
            self.record(str(uuid4()),"TEST")
            with self.assertRaisesRegex(ValueError,"ambiguous_session_title"):
                guest.restore_target(self.sid)

    def test_uuid_lookup_avoids_history_and_unrelated_receipts(self):
        active = {"sessionId":self.sid, "name":"target", "status":"busy"}
        client = ClaudeManager(Mock())
        client.call = lambda op, **kw: guest.main(dict(op=op, **kw))
        with patch.dict(bridge.ADAPTERS, {"claude_manager":lambda:client}), \
                patch.object(guest,"resolve",return_value=[active]) as resolve, patch.object(guest,"history") as history:
            db = store.database()
            try:
                store.reserve(db, "claude_manager", self.sid, "active1", "digest", [])
                store.reserve(db, "claude_manager", str(uuid4()), "other01", "digest", [])
            finally:
                db.close()
            data = invoke("claude_manager","list_sessions",dict(query=self.sid.upper()))
            resolve.assert_called_once_with(self.sid)
            history.assert_not_called()
            self.assertEqual([r["request_id"] for r in data["pending"]], ["active1"])
            self.assertEqual(data["sessions"][0]["id"], self.sid)
            resolve.return_value = []
            history.return_value = [dict(id=self.sid, name="target", state="inactive")]
            self.assertEqual(invoke("claude_manager","list_sessions",dict(query=self.sid))["sessions"],
                             history.return_value)
            self.assertEqual(len(invoke("claude_manager","list_sessions",dict(query="target"))["pending"]), 2)

    def test_only_recovered_uuid_reaches_inbox(self):
        adapter = ClaudeManager(Mock(launch_idle=None))
        adapter.call = Mock(side_effect=[{"inactive": True}, {"checked_at":1.0}, {"opened":"manager_link"},
                                         {"cursor":[1,2,3]}, {"status":"done","text":"OK"}, {"status":"done","text":"OK"}])
        with patch.dict(bridge.ADAPTERS, {"claude_manager":lambda:adapter}), patch.object(gui, "run_control") as ui, \
                patch.object(gui, "open_history") as click:
            args = dict(sid=self.sid,message="one",request_id="resume01")
            self.assertEqual(bridge.request("claude_manager",**args)["text"],"OK")
            self.assertTrue(bridge.request("claude_manager",**args)["replayed"])
            click.assert_not_called()
            self.assertEqual([c.args[0]["operation"] for c in ui.call_args_list], ["resumeIdle","resumeFocus"])
        calls = adapter.call.call_args_list
        self.assertEqual(calls[4].kwargs["text"], "one")
        self.assertEqual(calls[4].kwargs["cursor"][:3], [1,2,3])
        self.assertEqual([c.args[0] for c in calls],["prepare","recovery_check","resume_link","await_active","ask","result"])
        self.assertTrue(all(c.kwargs["sid"] == self.sid for c in calls))
        self.assertTrue(all("text" not in c.kwargs for c in calls[:4]))

    def test_unconfirmed_recovery_stops_before_message(self):
        for last in ({"inactive":True}, gui.issue("manager_timeout"), RuntimeError("link_lost")):
            adapter = ClaudeManager(Mock())
            adapter.call = Mock(side_effect=[{"inactive":True},{"checked_at":1.0},{"opened":"manager_link"},last])
            with patch.dict(bridge.ADAPTERS, {"claude_manager":lambda:adapter}), patch.object(gui,"run_control"), \
                    patch.object(gui, "open_history") as click:
                with self.assertRaisesRegex(desktop.LaunchIssue,"restore_unconfirmed") as err:
                    bridge.request("claude_manager",sid=self.sid,message="never submit")
                self.assertEqual(err.exception.result()["delivery"],"not_sent")
                self.assertFalse(store.pending("claude_manager"))
                self.assertEqual(adapter.call.call_count,4)
                click.assert_not_called()

    def test_inactive_network_denial_then_same_id_on_reactivated_session(self):
        adapter = ClaudeManager(Mock())
        adapter.call = Mock(side_effect=[{"inactive":True}, ValueError("network_unverified"), {"cursor":[1,2,3]},
                                         {"status":"done","text":"OK"}, {"status":"done","text":"OK"}])
        args = dict(sid=self.sid, message="Check the change.", request_id="resume02")
        with patch.dict(bridge.ADAPTERS, {"claude_manager":lambda:adapter}), patch.object(gui,"run_control") as ui:
            with self.assertRaisesRegex(desktop.LaunchIssue, "network_unverified") as err:
                invoke("claude_manager", "send_message", args)
            self.assertEqual(err.exception.result()["delivery"], "not_sent")
            self.assertFalse(store.pending("claude_manager"))
            self.assertEqual(invoke("claude_manager", "send_message", args)["text"], "OK")
            self.assertTrue(invoke("claude_manager", "send_message", args)["replayed"])
            ui.assert_not_called()
        self.assertEqual([c.args[0] for c in adapter.call.call_args_list],
                         ["prepare","recovery_check","prepare","ask","result"])

    def test_reactivated_while_checking_skips_link(self):
        adapter = ClaudeManager(Mock())
        adapter.call = Mock(side_effect=[{"inactive":True},{"cursor":[4,5,6]}])
        with patch.object(gui,"run_control") as ui:
            self.assertEqual(adapter.prepare(self.sid), [4,5,6])
            ui.assert_not_called()

    def test_headless_guest_and_native_cli(self):
        with patch.object(guest.subprocess,"run") as run, patch.object(guest.sys, "platform", "linux"):
            self.assertFalse(guest.desktop_resume(self.sid))
            run.assert_not_called()
            with patch.dict("os.environ", {"WAYLAND_DISPLAY":"test"}):
                run.return_value.returncode=0
                self.assertTrue(guest.desktop_resume(self.sid))
                self.assertEqual(run.call_args.args[0],["claude","--desktop","--resume",self.sid])
                run.return_value.returncode=1
                self.assertFalse(guest.desktop_resume(self.sid))
                run.side_effect=guest.subprocess.TimeoutExpired("claude",6)
                with self.assertRaisesRegex(ValueError,"restore_unconfirmed"):
                    guest.desktop_resume(self.sid)

    def test_uuid_resume_precedes_title_and_never_retries_uncertain_open(self):
        self.record(self.sid)
        self.record(str(uuid4()),"test")
        with patch.object(guest,"DESKTOP_SESSIONS",self.root), patch.object(guest,"resolve",return_value=[]), \
             patch.object(guest,"desktop_resume",return_value=True) as resume:
            self.assertEqual(guest.restore_target(self.sid), {"opened":"desktop_cli"})
            resume.assert_called_once_with(self.sid)
        adapter = ClaudeManager(Mock())
        adapter.call = Mock(side_effect=[{"inactive":True},{"checked_at":1.0},gui.issue("manager_timeout")])
        with patch.object(gui, "run_control"), patch.object(gui,"open_history") as click, \
                self.assertRaisesRegex(desktop.LaunchIssue,"restore_unconfirmed"):
            adapter.prepare(self.sid)
        click.assert_not_called()
        self.assertEqual(adapter.call.call_count, 3)

    def test_active_session_skips_restore_and_gui(self):
        adapter = ClaudeManager(Mock())
        adapter.call = Mock(return_value={"cursor":[1,2,3]})
        with patch.object(gui,"desktop_operation") as ui:
            self.assertEqual(adapter.prepare(self.sid), [1,2,3])
            ui.assert_not_called()
            adapter.call.assert_called_once_with("prepare",sid=self.sid)

    def test_guest_survived_viewer_reopens_once_and_rechecks_exact_session(self):
        adapter = ClaudeManager(Mock())
        adapter.call = Mock(side_effect=[{"inactive":True}, {"checked_at":1.0}, {"checked_at":1.0}, {"cursor":[4,5,6]}])
        with patch.object(gui, "run_control", side_effect=gui.issue("viewer_not_open")) as guard:
            self.assertEqual(adapter.prepare(self.sid), [4,5,6])
            guard.assert_called_once()
        adapter.runtime.open_desktop.assert_called_once()
        self.assertTrue(all(c.kwargs["sid"] == self.sid for c in adapter.call.call_args_list))

    def test_missing_viewer_does_not_repeat_launch_or_retry_ambiguous_windows(self):
        for reason in ("viewer_not_open", "gui_busy", "window_changed", "screen_access_required"):
            with self.subTest(reason=reason), patch.object(gui, "run_control", side_effect=gui.issue(reason)):
                adapter = ClaudeManager(Mock())
                adapter.call = Mock(side_effect=[{"inactive":True}, {"checked_at":1.0}, {"checked_at":1.0}, {"checked_at":1.0}])
                with self.assertRaisesRegex(desktop.LaunchIssue, reason):
                    adapter.prepare(self.sid)
                self.assertEqual(adapter.runtime.open_desktop.call_count, int(reason == "viewer_not_open"))
                self.assertNotIn("resume_link",[c.args[0] for c in adapter.call.call_args_list])

    def test_new_busy_session_after_viewer_open_stops_navigation(self):
        adapter = ClaudeManager(Mock())
        adapter.call = Mock(side_effect=[{"inactive":True}, {"checked_at":1.0}, {"checked_at":1.0}, ValueError("gui_busy")])
        with patch.object(gui, "run_control", side_effect=gui.issue("viewer_not_open")) as guard:
            with self.assertRaisesRegex(desktop.LaunchIssue, "gui_busy"):
                adapter.prepare(self.sid)
            guard.assert_called_once()
        adapter.runtime.open_desktop.assert_called_once()

    def test_cold_start_never_requests_a_second_viewer(self):
        adapter = ClaudeManager(Mock())
        adapter.call = Mock(side_effect=[{"desktop_offline":True}, {"desktop_offline":True}, {"checked_at":1.0},
                                         {"inactive":True}, {"checked_at":1.0}])
        with patch("time.sleep"), patch("time.monotonic", side_effect=[0,1,16]), \
                patch.object(gui, "run_control", side_effect=gui.issue("viewer_not_open")):
            with self.assertRaisesRegex(desktop.LaunchIssue, "viewer_not_open"):
                adapter.prepare(self.sid)
        adapter.runtime.open_desktop.assert_called_once()

    def test_group_is_private_and_busy_session_blocks_restore(self):
        self.record(self.sid)
        path = next(self.root.rglob("local_*.json"))
        path.write_text(json.dumps(dict(json.loads(path.read_text()),originCwd="/private/example")))
        with patch.object(guest,"DESKTOP_SESSIONS",self.root), patch.object(guest,"resolve",return_value=[]) as active:
            self.assertNotIn("group",guest.history()[0])
            self.assertEqual(guest.restore_target(self.sid),{"name":"test","group":"example"})
            self.assertEqual(guest.group_name({"cwd":"/app/scratch-workspaces/a/scratch-1"}),"No folder")
            active.return_value = [{"status":"running"}]
            with self.assertRaisesRegex(ValueError,"gui_busy"):
                guest.restore_target(self.sid)

    def test_timeout_on_different_uuid_never_opens_other_transcript(self):
        other = {"sessionId":str(uuid4()),"status":"idle"}
        with patch.object(guest,"resolve",return_value=[other]), patch.object(guest,"transcript") as read:
            self.assertTrue(guest.main(dict(op="await_active",sid=self.sid,wait=0))["inactive"])
            read.assert_not_called()
