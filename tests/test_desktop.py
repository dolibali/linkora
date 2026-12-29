"""No desktop actions, network requests or real user sessions."""
import json
import os
import shutil
import sys
from pathlib import Path
import plistlib
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch, call
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from core import bridge, store
from platforms.apps import Installation
from platforms.macos import apps
from adapters.claude.desktop import runtime as claude
from platforms.macos import process as desktop
from adapters.claude.sandboxes.manager import ClaudeManager, runtime, guest
from core.errors import LaunchIssue
from adapters.codex.desktop import Codex
from mcp.tools import invoke, tools


def account(kind, error=None):
    return json.dumps([{"instance": {"name": "Sample"},
                        "status": {"state": {"kind": kind}, "lastError": error}}])


class LaunchTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.enterContext(patch.dict(os.environ))
        os.environ.pop("LINKORA_MANAGER_ACCOUNT", None)
        self.enterContext(patch.dict(apps._CACHE, clear=True))
        self.enterContext(patch.object(runtime, "installation", return_value=Installation(
            "/tmp/Manager Example.app", "/tmp/Manager Example.app/Contents/MacOS/claude-manager", "fake", "1")))
        self.enterContext(patch("adapters.codex.desktop.desktop", return_value=Installation(
            "/tmp/Client.app", "/tmp/Client.app/Contents/MacOS/ChatGPT", "fake", "1")))
        self.enterContext(patch.object(store, "STATE", self.root / ".state"))
        self.enterContext(patch.object(desktop, "ROOT", self.root))
        self.enterContext(patch.object(runtime, "running", return_value=True))
        self.enterContext(patch("adapters.gui.wait_for_idle"))
        self.app = self.enterContext(patch.object(runtime, "ensure_app"))
        self.open = self.enterContext(patch.object(desktop, "open_app"))
        self.run = self.enterContext(patch.object(runtime.ManagerRuntime, "run"))
        self.manager = runtime.ManagerRuntime()
        self.sid = str(uuid4())

    def test_proxy_refusal_redacted_no_send_or_ticket(self):
        self.run.side_effect = [account("stopped"), account("stopped"),
                                runtime.problem("sandbox", "代理拒绝 secret-value")]
        with self.assertRaises(LaunchIssue) as issue:
            bridge.request("claude_manager", sid=self.sid, message="x", request_id="test-run")
        result = issue.exception.result()
        self.assertEqual(result["delivery"], "not_sent")
        self.assertEqual(result["reason"], "manager_proxy_error")
        self.assertNotIn("secret", json.dumps(result))
        self.assertEqual(self.run.call_args.args[1], ["start", "Sample"])
        self.assertFalse(store.pending("claude_manager"))

    def test_stdio_native_proxy_failure(self):
        # Run an isolated stdio server using only synthetic Manager state.
        root = Path(bridge.__file__).parents[1]
        shutil.copyfile(root / "linkora", self.root / "linkora")
        for folder in ("adapters", "core", "platforms", "mcp"):
            shutil.copytree(root / folder, self.root / folder)
        fake = self.root / "cm"
        fake.write_text("#!/bin/sh\n"
                        f"""if [ "$1" = list ]; then echo '{account("stopped")}'; exit 0; fi
if [ "$1 $2" = "start Sample" ]; then echo 'proxy blocked private-example' >&2; exit 1; fi
exit 7
""")
        fake.chmod(0o700)
        # The adapter runs in a pinned worker. Patch only the copied fixture.
        with (self.root / "adapters/claude/sandboxes/manager/runtime.py").open("a") as fixture:
            fixture.write("\nManagerRuntime.online=lambda self: True\nManagerRuntime.start_manager=lambda self: None\n")
        with subprocess.Popen([sys.executable, "-IB", "linkora", "serve", "claude"], cwd=self.root, text=True,
                              env={**os.environ, "PATH": str(self.root), "LINKORA_CM":str(fake)}, stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE) as proc:
            params = {"name": "send_message", "arguments": {"sid": self.sid, "message": "x"}}
            proc.stdin.write(json.dumps({"id": 1, "jsonrpc": "2.0", "method": "tools/call",
                                        "params": params}) + "\n")
            proc.stdin.flush()
            result = json.loads(proc.stdout.readline())["result"]
            proc.stdin.close()
            proc.wait(3)
        self.assertIs(result["isError"], True)
        self.assertNotIn("private-example", str(result))
        data = json.loads(result["content"][0]["text"])
        self.assertEqual((data["stage"], data["reason"], data["delivery"], data["target"]),
                         ("sandbox", "manager_proxy_error", "not_sent", "claude_manager"))

    def test_no_background_start_on_lookup(self):
        self.run.return_value = account("stopped")
        with self.assertRaisesRegex(LaunchIssue, "sandbox_not_running"):
            invoke("claude_manager", "list_sessions", {})
        self.assertEqual(self.run.call_count, 1)
        self.app.assert_not_called()

    def test_account_validation(self):
        self.enterContext(patch.dict(os.environ, {"LINKORA_MANAGER_ACCOUNT":"Sample"}))
        for raw in ("[]", "invalid", account("stopping"), account("running").replace("Sample", "Other")):
            self.run.reset_mock()
            self.run.return_value = raw
            with self.assertRaises(LaunchIssue):
                self.manager.ensure(launch=True)
            self.assertTrue(all(c.args[1] == ["list", "--json"] for c in self.run.call_args_list))

    def test_start_only_selected_account_then_wait(self):
        self.run.side_effect = [account("stopped"), account("stopped"), "", account("starting"), account("running")]
        with patch("time.sleep"):
            self.manager.ensure(launch=True)
        self.assertEqual([c.args[1] for c in self.run.call_args_list if c.args[0] == "sandbox"], [["start", "Sample"]])

    def test_late_refusal_in_manager_status(self):
        self.run.side_effect = [account("stopped"), account("stopped"), "", account("stopped", "proxy unavailable")]
        with self.assertRaisesRegex(LaunchIssue, "manager_proxy_error"):
            self.manager.ensure(launch=True)

    def test_cold_ui_launch_only_once_for_an_inactive_guest(self):
        adapter = ClaudeManager(Mock())
        adapter.call = Mock(side_effect=[{"desktop_offline": True}, {"desktop_offline": True}, {"checked_at":1.0},
                                         {"inactive": True}, {"cursor": [1, 2, 3]}])
        with patch("time.sleep"):
            self.assertEqual(adapter.prepare(self.sid), [1, 2, 3])
        adapter.runtime.open_desktop.assert_called_once()
        adapter.runtime.ensure.assert_called_once_with(launch=True)

    def test_inactive_existing_desktop_does_not_take_focus(self):
        adapter = ClaudeManager(Mock())
        adapter.call = Mock(return_value={"inactive": True})
        with self.assertRaisesRegex(LaunchIssue, "session_not_active"):
            adapter.prepare(self.sid)
        adapter.runtime.open_desktop.assert_not_called()

    def test_retry_never_sends_or_starts(self):
        adapter = ClaudeManager(Mock())
        adapter.call = Mock(side_effect=[{"cursor": [1, 2, 3]}, {"status": "pending"},
                                         {"status": "done", "text": "ok"}])
        with patch.dict(bridge.ADAPTERS, {"claude_manager": lambda: adapter}):
            args = dict(sid=self.sid, message="test", request_id="legacy01")
            bridge.request("claude_manager", **args)
            self.assertEqual(bridge.request("claude_manager", **args)["text"], "ok")
        self.assertEqual(adapter.runtime.ensure.call_args_list, [call(launch=True), call()])
        self.assertEqual([c.args[0] for c in adapter.call.call_args_list], ["prepare", "ask", "result"])
        self.assertEqual(adapter.call.call_args_list[1].kwargs["text"], "test")
        self.assertIsNone(adapter.call.call_args_list[2].kwargs["text"])

    def test_chatgpt_running_keeps_focus(self):
        with patch.object(desktop, "running", return_value=True):
            desktop.ensure_app("chatgpt", "app", "exe", "link")
        self.open.assert_not_called()

    def test_chatgpt_cold_launch_uses_original_validated_thread(self):
        c = Codex()
        c.rpc = Mock(return_value={"thread": {"source": "vscode", "id": self.sid}})
        c.turns = Mock(return_value={"data": []})
        with patch.object(desktop, "running", side_effect=[False, False, True]):
            c.prepare(self.sid)
        self.open.assert_called_once_with("/tmp/Client.app", "codex://threads/" + self.sid)

    def test_busy_desktop_not_opened(self):
        c = Codex()
        c.rpc = Mock(return_value={"thread": {"source": "vscode", "id": self.sid}})
        c.turns = Mock(return_value={"data": [{"status": "inProgress"}]})
        with patch.object(desktop, "running", return_value=False), self.assertRaisesRegex(ValueError, "busy"):
            c.prepare(self.sid)
        self.open.assert_not_called()

    def test_environment_separation(self):
        self.assertEqual([t["name"] for t in tools("codex")], [t["name"] for t in tools("claude_manager")])
        for target in ("claude_desktop", "claude", "codex"):
            with self.assertRaisesRegex(ValueError, "target_not_enabled"):
                invoke("claude_manager", "send_message", {"target":target,"sid":self.sid,"message":"x"})
        with self.assertRaises(ValueError):
            invoke("claude_manager", "list_sessions", {"wake": 1})
        self.run.assert_not_called()

    def test_native_draft_checks_bundle_identity_and_escapes_message(self):
        bundle = self.root / "Claude.app"
        (bundle / "Contents").mkdir(parents=True)
        info = bundle / "Contents/Info.plist"
        exe = bundle / "Contents/MacOS/Claude"
        exe.parent.mkdir()
        exe.touch(mode=0o700)
        with patch.dict(os.environ, {"LINKORA_CLAUDE_APP": str(bundle)}), patch.object(claude, "open_app") as op:
            info.write_bytes(plistlib.dumps({"CFBundleIdentifier": "other"}))
            with self.assertRaises(LaunchIssue):
                claude.draft("test")
            op.assert_not_called()
            info.write_bytes(plistlib.dumps({"CFBundleIdentifier": "com.anthropic.claudefordesktop",
                                            "CFBundleExecutable":"Claude"}))
            msg = "a &folder=/home#🪴"
            self.assertEqual(claude.draft(msg)["delivery"], "not_sent")
            self.assertEqual(parse_qs(urlsplit(op.call_args.args[1]).query), {"q": [msg]})
        self.run.assert_not_called()

    def test_draft_never_sends_to_an_existing_session(self):
        adapter = ClaudeManager(Mock())
        adapter.call = Mock(side_effect=[{"desktop_offline": False}, {"status": "open_requested"}])
        adapter.draft("test")
        self.assertEqual([c.args[0] for c in adapter.call.call_args_list], ["desktop", "draft"])
        self.assertIn("window=new", adapter.call.call_args.kwargs["url"])
        with patch.object(guest, "desktop_running", return_value=True), \
                patch.object(subprocess, "check_output", return_value="wrong.desktop"), \
                patch.object(subprocess, "run") as command, self.assertRaises(ValueError):
            guest.main({"op": "draft", "url": "claude://code/new?window=new"})
        command.assert_not_called()

    def test_ui_issue_does_not_retry(self):
        self.run.return_value = account("running").replace("Sample", "Example Team")
        with patch.object(subprocess, "check_output", return_value="manager_in_use") as cmd:
            with self.assertRaisesRegex(LaunchIssue, "manager_in_use"):
                self.manager.open_desktop()
            cmd.assert_called_once()
            self.assertEqual(cmd.call_args.args[0][-2:], [self.manager.app.executable, "Example Team"])


if __name__ == "__main__":
    unittest.main()
