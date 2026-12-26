"""Portable macOS fixtures. No apps, account state or client configs needed."""
import json
import os
from pathlib import Path
import plistlib
import shlex
import tempfile
import unittest
from unittest.mock import Mock, patch

from adapters.claude.sandboxes.manager.runtime import ManagerRuntime
from adapters.codex.desktop import Codex
from adapters.registry import manager_account, worker_env
from core import onboarding
from core.errors import LaunchIssue
from platforms import apps as host
from platforms.macos import apps
from mcp.tools import invoke


class Discovery(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, {"PATH": str(self.root)}, clear=True))
        self.enterContext(patch.dict(apps._CACHE, clear=True))
        self.enterContext(patch.object(host.sys, "platform", "darwin"))
        self.live = self.enterContext(patch.object(apps, "running_bundles", return_value=[]))
        self.ls = self.enterContext(patch.object(apps, "registered", return_value=[]))
        self.standard = self.enterContext(patch.object(apps, "defaults", return_value=[]))
        self.addCleanup(manager_account.reset, manager_account.set(None))

    def bundle(self, name="Some App", target="codex", binary=None):
        spec = apps.BUNDLES[target]
        root = self.root / (name + ".app")
        exe = binary or spec.executables[0]
        (root / "Contents/MacOS").mkdir(parents=True)
        (root / "Contents/MacOS" / exe).touch(mode=0o755)
        (root / "Contents/Info.plist").write_bytes(plistlib.dumps({
            "CFBundleIdentifier": spec.identifier, "CFBundleExecutable": exe,
            "CFBundleShortVersionString": "1.2.3"}))
        return root

    def test_valid_running_instance_and_cache(self):
        app = self.bundle(binary="Codex")
        self.live.return_value = [app, self.bundle("Unrelated", "claude_manager")]
        with patch.object(apps.time, "monotonic", side_effect=[1, 3, 35, 36]):
            self.assertEqual(host.installation("codex").binary, "Codex")
            self.assertEqual(host.installation("codex").version, "1.2.3")
            self.live.assert_called_once()
            self.ls.assert_not_called()
            self.live.return_value = [self.bundle("Moved")]
            self.assertNotEqual(host.installation("codex").path, str(app))

    def test_moved_and_replaced_bundles(self):
        app = self.bundle()
        self.ls.return_value = [app, app]
        self.assertEqual(host.installation("codex").path, str(app))
        moved = app.rename(self.root / "Moved.app")
        self.ls.return_value = [moved]
        self.assertEqual(host.installation("codex").path, str(moved))
        (moved / "Contents/Info.plist").write_bytes(b"not plist")
        with self.assertRaisesRegex(LaunchIssue, "app_missing"):
            host.installation("codex")

    def test_ambiguous_and_explicit_selection(self):
        a, b = self.bundle(), self.bundle("Alt")
        self.live.return_value = [a, b]
        with self.assertRaisesRegex(LaunchIssue, "ambiguous_installation"):
            host.installation("codex")
        os.environ["LINKORA_CODEX_APP"] = str(b)
        self.assertEqual(host.installation("codex").path, str(b))
        for wrong in (self.bundle("Claude", "claude_desktop"), self.bundle("Bad", binary="other"), self.root):
            os.environ["LINKORA_CODEX_APP"] = str(wrong)
            with self.assertRaisesRegex(LaunchIssue, "invalid_app_override"):
                host.installation("codex")

    def test_standard_install_over_duplicate_and_bundled_cli(self):
        app = self.bundle()
        self.standard.return_value = [app]
        self.ls.return_value = [self.bundle("Backup"), app]
        binary = app / "Contents/Resources/codex"
        binary.parent.mkdir()
        binary.touch(mode=0o755)
        (self.root / "codex").touch(mode=0o755)
        self.assertEqual(Codex.cli(), str(binary))
        os.environ["LINKORA_CODEX"] = str(self.root / "missing")
        with self.assertRaisesRegex(LaunchIssue, "codex_cli_missing"):
            Codex.cli()

    def test_non_mac_declines_without_search(self):
        for platform in ("win32", "linux"):
            with patch.object(host.sys, "platform", platform):
                with self.assertRaisesRegex(LaunchIssue, "unsupported_platform"):
                    host.installation("codex")
        self.live.assert_not_called()

    @staticmethod
    def rows(*entries):
        return json.dumps([{"instance": {"id": key, "name": name}, "status": {"state": {"kind": kind}}}
                           for key, name, kind in entries])

    def test_auto_account_pins_id_even_across_rename(self):
        rt = ManagerRuntime()
        rt.run = Mock(return_value=self.rows(("stable", "My Team", "running")))
        self.assertEqual(rt.state(), "running")
        self.assertEqual(worker_env(), {"LINKORA_MANAGER_ACCOUNT": "stable"})
        rt.run.return_value = self.rows(("new", "My Team", "running"), ("stable", "Changed", "running"))
        rt.state()
        self.assertEqual(rt.account, "Changed")
        rt.execute(["python3"], "", 1)
        self.assertEqual(rt.run.call_args.args[1], ["shell", "-T", "stable", "--", "python3"])
        with self.assertRaisesRegex(LaunchIssue, "ambiguous_manager_account"):
            rt.unique_account()
        rt.run.return_value = self.rows(("new", "Changed", "running"))
        with self.assertRaisesRegex(LaunchIssue, "account_not_unique"):
            rt.state()

    def test_multiple_accounts_need_explicit_unique_match(self):
        rt = ManagerRuntime()
        rt.run = Mock(return_value=self.rows(("a", "Team", "stopped"), ("b", "Team", "running")))
        for env in ({}, {"LINKORA_MANAGER_ACCOUNT": "Team"}, {"LINKORA_MANAGER_ACCOUNT": "missing"}):
            with patch.dict(os.environ, env), self.assertRaisesRegex(LaunchIssue, "account_not_unique"):
                rt.state()
        os.environ["LINKORA_MANAGER_ACCOUNT"] = "b"
        self.assertEqual(rt.state(), "running")
        self.assertEqual(rt.key, "b")
        self.assertTrue(all(args.args[1] == ["list", "--json"] for args in rt.run.call_args_list))

    def test_no_probe_on_discovery_and_clear_ambiguity(self):
        with patch.object(ManagerRuntime, "online", return_value=True), patch.object(
            ManagerRuntime, "run", return_value=self.rows(("a","One","running"), ("b","Two","stopped"))) as run:
            invoke("claude_manager", "list_agents", {})
            run.assert_not_called()
            row = invoke("claude_manager", "list_agents", {"probe":True})["agents"][0]
            self.assertEqual(row["reason"], "account_not_unique_or_missing")
            self.assertIn("LINKORA_MANAGER_ACCOUNT", row["action"])

    def test_setup_quotes_paths_and_binds_both_ends_without_registration(self):
        app = self.bundle("Manager", "claude_manager")
        (app / "Contents/MacOS/cm").touch(mode=0o755)
        self.live.return_value = [app, self.bundle()]
        with patch.object(ManagerRuntime, "online", return_value=True), patch.object(ManagerRuntime, "run",
                return_value=self.rows(("selected", "Other", "stopped"))), patch.object(Codex, "cli", return_value="/a b/codex"), \
                patch.object(onboarding, "ENTRY", "/a'b/Linkora Folder/linkora"), patch.object(onboarding.subprocess, "run") as run:
            commands = [shlex.split(line) for line in onboarding.setup().splitlines()]
            run.assert_not_called()
            for command in commands[:2]:
                self.assertIn("LINKORA_MANAGER_ACCOUNT=selected", command)
                self.assertIn(onboarding.ENTRY, command)
            self.assertEqual(commands[2][-2:], ["--account","selected"])
            self.live.return_value.append(self.bundle("Native","claude_desktop"))
            with self.assertRaisesRegex(LaunchIssue, "select_target"):
                onboarding.setup()
            native = onboarding.setup("claude_desktop")
            self.assertIn("claude_desktop", native)
            self.assertNotIn("claude_manager", native)

    def test_daemon_warmup_before_list_and_start(self):
        rt = ManagerRuntime()
        rt.online = Mock(side_effect=[False, False, True])
        rt.start_manager = Mock()
        inactive = self.rows(("stable", "Other", "stopped"))
        rt.run = Mock(side_effect=[inactive, inactive, "", self.rows(("stable", "Other", "running"))])
        with patch("time.sleep"), patch("adapters.claude.sandboxes.manager.runtime.launch_lock"):
            rt.ensure(launch=True)
        rt.start_manager.assert_called_once()
        self.assertEqual(rt.run.call_args_list[2].args[1], ["start", "stable"])
