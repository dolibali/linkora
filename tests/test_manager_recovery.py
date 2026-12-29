"""Managed history restores. No real desktop, user state or network."""
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from adapters import gui
from adapters.claude.common import messaging
from adapters.claude.sandboxes.manager import ClaudeManager, guest, ManagerRuntime
from adapters.registry import manager_account
from core.errors import LaunchIssue
from platforms.macos import process


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(process, "ROOT", self.root))
        self.enterContext(patch.dict("os.environ", {"LINKORA_MANAGER_ACCOUNT": "CC"}))
        self.addCleanup(manager_account.reset, manager_account.set(None))
        self.sid = str(uuid4())
        self.instance = dict(id="abc", name="CC", proxyId="private-route", updatedAt="v1")
        self.status = dict(state=dict(kind="running"), setup=dict(kind="done"), since="boot",
                           signedInAs="private-login", pendingRestart=False, proxyHealth="healthy")

    def runtime(self):
        runtime = ManagerRuntime()
        runtime.run = Mock(side_effect=lambda *a: json.dumps([dict(instance=self.instance, status=self.status)]))
        return runtime

    def test_unhealthy_or_incomplete_account_never_enters_guest(self):
        for row, key, bad in (
                (self.status, "setup", {"kind": "starting"}), (self.status, "lastError", "private-error"),
                (self.status, "state", {"kind": "starting"}), (self.status, "pendingRestart", True),
                (self.status, "pendingRestart", None), (self.status, "signedInAs", ""),
                (self.status, "proxyHealth", "degraded"), (self.status, "proxyHealth", None),
                (self.instance, "proxyId", None), (self.status, "since", None)):
            with self.subTest(key=key, bad=bad), patch.dict(row, {key:bad}):
                adapter = ClaudeManager(self.runtime())
                adapter.call = Mock()
                with self.assertRaises(LaunchIssue) as err:
                    adapter.restore_history(self.sid)
                self.assertNotIn("private", json.dumps(err.exception.result()))
                adapter.call.assert_not_called()

    def test_changed_binding_stops_before_opener(self):
        for row, key in ((self.instance,"proxyId"), (self.instance,"updatedAt"),
                         (self.status,"since"), (self.status,"signedInAs")):
            with self.subTest(key=key), patch.dict(row):
                adapter = ClaudeManager(self.runtime())
                adapter.call = Mock(return_value={"checked_at":1.0})
                with patch.object(gui, "run_control", side_effect=lambda _: row.update({key:"changed"})), \
                        self.assertRaisesRegex(LaunchIssue, "recovery_account_unconfirmed"):
                    adapter.restore_history(self.sid)
                adapter.call.assert_called_once_with("recovery_check", sid=self.sid)

    def test_proxy_change_after_activation_stops_before_delivery(self):
        adapter = ClaudeManager(self.runtime())
        def call(op, **kw):
            if op == "await_active":
                self.instance["proxyId"] = "changed"
                return {"cursor":[1,2,3]}
            return {"recovery_check":{"checked_at":1.0}, "resume_link":{"opened":"manager_link"}}[op]
        adapter.call = Mock(side_effect=call)
        with patch.object(gui,"run_control"), self.assertRaisesRegex(LaunchIssue,"recovery_account_unconfirmed"):
            adapter.restore_history(self.sid)
        self.assertEqual([c.args[0] for c in adapter.call.call_args_list],
                         ["recovery_check","resume_link","await_active"])

    def test_verified_tls_only_and_no_alternate_route(self):
        with patch("urllib.request.getproxies", return_value={}) as proxy, \
                patch("socket.create_connection") as connect, patch("ssl.create_default_context") as tls:
            guest.check_network()
            hosts = ["claude.ai","api.anthropic.com"]
            self.assertEqual([c.args[0] for c in connect.call_args_list], [(h,443) for h in hosts])
            self.assertEqual([c.kwargs["server_hostname"] for c in tls.return_value.wrap_socket.call_args_list], hosts)
            connect.reset_mock()
            proxy.return_value = {"https":"private"}
            with self.assertRaisesRegex(ValueError, "^network_unverified$"):
                guest.check_network()
            connect.assert_not_called()
            proxy.return_value = {}
            tls.return_value.wrap_socket.side_effect = OSError("private")
            with self.assertRaisesRegex(ValueError, "^network_unverified$"):
                guest.check_network()
            connect.assert_called_once()

    def test_foreign_or_unregistered_owner_is_not_inactive(self):
        for kind in ("background", "interactive"):
            owner = dict(sessionId=self.sid, kind=kind, pid=1)
            with patch.object(messaging.sys, "platform", "linux"), patch.object(messaging,"HOME",self.root), \
                    patch.object(subprocess,"check_output",return_value=json.dumps([owner])), \
                    self.assertRaisesRegex(ValueError,"session_in_use"):
                guest.main(dict(op="recovery_check",sid=self.sid))

    def mock_guest(self):
        self.active = self.enterContext(patch.object(messaging,"resolve",return_value=[]))
        self.history = self.enterContext(patch.object(messaging,"history",return_value=[
            {"id":self.sid,"name":"same"}, {"id":str(uuid4()),"name":"same"}]))
        self.enterContext(patch.object(messaging,"transcript",return_value=self.root))
        self.enterContext(patch.object(guest, "desktop_running", return_value=True))
        self.enterContext(patch.object(Path, "is_file", return_value=True))
        self.access = self.enterContext(patch.object(guest.os, "access", return_value=True))
        self.network = self.enterContext(patch.object(guest, "check_network"))
        self.run = self.enterContext(patch.object(subprocess,"run",return_value=Mock(stdout=b"",stderr=b"")))

    def test_opener_only_gets_uuid_even_with_duplicate_titles(self):
        self.mock_guest()
        checked = guest.main(dict(op="recovery_check",sid=self.sid))
        self.network.assert_called_once()
        self.run.assert_not_called()
        self.assertEqual(guest.main(dict(op="resume_link",sid=self.sid,**checked)), {"opened":"manager_link"})
        self.run.assert_called_once_with(["/usr/local/bin/xdg-open", "claude://resume?session="+self.sid],
                                        stdin=subprocess.DEVNULL, capture_output=True, timeout=5, check=True)

    def test_other_busy_or_waiting_sessions_do_not_block_uuid_link(self):
        rows = [dict(sessionId=str(uuid4()), kind="interactive", pid=pid, status=state)
                for pid, state in enumerate(("busy", "waiting_for_permission"), 1)]
        resolve = messaging.resolve
        self.mock_guest()
        self.active.side_effect = resolve
        with patch.object(messaging.sys,"platform","linux"), \
                patch.object(subprocess,"check_output",return_value=json.dumps(rows)), \
                patch.object(Path,"read_bytes",side_effect=AssertionError("read another session")):
            checked = guest.main(dict(op="recovery_check",sid=self.sid))
            self.assertEqual(guest.main(dict(op="resume_link",sid=self.sid,**checked)), {"opened":"manager_link"})
        self.run.assert_called_once()

    def test_busy_race_and_unsupported_bridge_never_open(self):
        self.mock_guest()
        self.active.return_value = [dict(sessionId=self.sid,status="busy")]
        with self.assertRaisesRegex(ValueError,"^busy$"):
            guest.main(dict(op="resume_link",sid=self.sid))
        self.active.return_value[0]["status"] = "idle"
        self.assertIn("cursor",guest.main(dict(op="resume_link",sid=self.sid)))
        self.active.return_value = []
        self.access.return_value = False
        with self.assertRaisesRegex(ValueError,"manager_link_unavailable"):
            guest.main(dict(op="resume_link",sid=self.sid))
        with self.assertRaises(ValueError):
            guest.main(dict(op="resume_link",sid=self.sid+"&prompt=extra"))
        self.run.assert_not_called()

    def test_foreground_viewer_uses_only_the_native_link(self):
        adapter = ClaudeManager(Mock(launch_idle=None))
        adapter.call = Mock(side_effect=[{"inactive":True}, {"checked_at":1.0},
                                         {"opened":"manager_link"}, {"cursor":[1,2,3]}])
        with patch.object(gui,"run_control",return_value={"viewerPID":7,"counts":[1]}) as guard, \
                patch.object(gui,"open_history") as click:
            self.assertEqual(adapter.prepare(self.sid), [1,2,3])
            guard.assert_called_once()
            self.assertEqual(guard.call_args.args[0]["operation"], "resumeIdle")
            click.assert_not_called()
        self.assertEqual([c.args[0] for c in adapter.call.call_args_list],
                         ["prepare","recovery_check","resume_link","await_active"])

    def test_stale_or_missing_guest_preflight_never_opens(self):
        self.mock_guest()
        with patch("time.monotonic", return_value=120.0):
            for stamp in (None, 100.0, 130.0, True):
                with self.assertRaisesRegex(ValueError, "network_unverified"):
                    guest.main(dict(op="resume_link",sid=self.sid,checked_at=stamp))
        self.run.assert_not_called()

    def test_partial_inbox_registration_waits_for_protocol(self):
        row = dict(sessionId=self.sid,status="idle",peerProtocol=1)
        with patch.object(messaging.sys,"platform","linux"), patch.object(messaging,"transcript",return_value=self.root), \
                patch.object(messaging,"resolve",side_effect=[[row],[dict(row,messagingSocketPath="socket")]]), \
                patch("time.sleep") as pause:
            self.assertIn("cursor",guest.main(dict(op="await_active",sid=self.sid,wait=1)))
            pause.assert_called_once()

    def test_uncertain_dispatch_stops_and_restores_focus_guard(self):
        self.mock_guest()
        self.run.side_effect = subprocess.TimeoutExpired("xdg-open", 5)
        adapter = ClaudeManager(Mock(launch_idle=None))
        adapter.call = lambda op, **args: guest.main(dict(op=op,**args))
        with patch.object(gui,"run_control") as guard, self.assertRaisesRegex(LaunchIssue,"restore_unconfirmed"):
            adapter.restore_history(self.sid)
        self.run.assert_called_once()
        self.assertEqual([c.args[0]["operation"] for c in guard.call_args_list],["resumeIdle","resumeFocus"])
