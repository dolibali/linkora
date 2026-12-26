"""Real Git operations in temporary repositories only. No windows or traffic."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit, parse_qs

from core.errors import LaunchIssue
from adapters.claude.common.deeplink import code_link
from adapters.claude.common import messaging as guest
from adapters.claude.sandboxes.manager import ClaudeManager
from core.preview import draft
from core.workspace import git, workspace


class WorkspaceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve() / "repo 中文"
        self.root.mkdir()
        git(self.root, "init", "-b", "base")
        self.part = self.root / "folder"
        self.part.mkdir()
        self.file = self.part / "f"
        self.file.write_text("base")
        self.commit()
        self.sha = git(self.root, "rev-parse", "HEAD")
        git(self.root, "switch", "-c", "current")
        self.file.write_text("current")
        self.commit()
        self.file.write_text("unstaged")

    def commit(self):
        git(self.root, "add", "folder/f")
        git(self.root, "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
            "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null", "commit", "-m", "test")

    def test_base_branch_subdir_and_dirty_checkout(self):
        info = workspace(str(self.part), True, "base")
        self.assertEqual(Path(info["cwd"], "f").read_text(), "base")
        self.assertEqual(info["base_commit"], self.sha)
        self.assertEqual(git(info["cwd"], "branch", "--show-current"), "")
        self.assertEqual(self.file.read_text(), "unstaged")
        self.assertEqual(git(self.root, "branch", "--show-current"), "current")
        self.assertEqual(git(self.root, "status", "--porcelain"), " M folder/f")

    def test_worktree_off_and_default_head(self):
        self.assertEqual(workspace(str(self.root)), {"cwd": str(self.root), "worktree": False})
        self.assertEqual(workspace(), {})
        tree = workspace(str(self.part), True)
        self.assertEqual(Path(tree["cwd"], "f").read_text(), "current")

    def test_remote_tracking_and_ambiguous(self):
        git(self.root, "update-ref", "refs/remotes/origin/base", self.sha)
        self.assertEqual(workspace(str(self.root), True, "origin/base")["base_commit"], self.sha)
        git(self.root, "branch", "origin/base")
        with self.assertRaisesRegex(LaunchIssue, "ambiguous"):
            workspace(str(self.root), True, "origin/base")

    def test_missing_subdirectory_on_old_branch(self):
        new = self.root / "new"
        new.mkdir()
        with self.assertRaisesRegex(LaunchIssue, "mismatch"):
            workspace(str(new), True, "base")
        self.assertEqual(git(self.root, "worktree", "list", "--porcelain").count("worktree "), 1)

    def test_bad_inputs_cannot_open_or_send(self):
        with patch("adapters.codex.desktop.open_app") as op:
            for args in ({"worktree": True}, {"base_branch": "base", "cwd": str(self.root)},
                         {"cwd": "."}, {"cwd": str(self.root), "worktree": 1},
                         {"worktree": True, "cwd": str(self.root), "base_branch": "missing"},
                         {"worktree": True, "cwd": str(self.root), "base_branch": "--help"},
                         {"worktree": True, "cwd": str(self.root), "base_branch": "base~1"}):
                with self.assertRaises((LaunchIssue, ValueError)):
                    draft("codex", **args)
            op.assert_not_called()

    def test_preview_link_and_double_create(self):
        options = {"worktree": True, "cwd": str(self.root), "base_branch": "base",
                   "message": "a + # &path=/other", "request_id": "draft0123"}
        with patch("adapters.codex.desktop.open_app") as op, patch("adapters.codex.desktop.desktop"):
            result = draft("codex", **options)
            self.assertEqual(result["delivery"], "not_sent")
            args = parse_qs(urlsplit(op.call_args.args[1]).query)
            self.assertEqual(args, {"prompt": [options["message"]], "path": [result["cwd"]]})
            with self.assertRaisesRegex(LaunchIssue, "worktree_exists"):
                draft("codex", **options)
            op.assert_called_once()

    def test_guest_checks_checkout_and_refuses_wrong_commit(self):
        self.assertTrue(guest.main({"op": "workspace", "cwd": str(self.root)})["available"])
        self.assertFalse(guest.main({"op": "workspace", "cwd": str(self.root),
                                     "base_commit": self.sha})["available"])
        with (patch("platforms.macos.process.ROOT", self.root.parent),
              patch("adapters.gui.wait_for_idle"), patch.object(ClaudeManager, "ready_for_gui"), patch.object(ClaudeManager, "ready"),
              patch.object(ClaudeManager, "sessions", return_value=[]),
              patch.object(ClaudeManager, "call", return_value={"available": False}) as send):
            result = draft("claude_manager", **{"cwd": str(self.part), "worktree": True, "base_branch": "base"})
            self.assertEqual(result["reason"], "cc_workspace_unavailable")
            self.assertTrue(Path(result["cwd"]).is_dir())
            self.assertEqual(send.call_count, 1)
            self.assertEqual(send.call_args.args[0], "workspace")

    def test_manager_folder_deep_link(self):
        url = code_link("字 &folder=bad", window=True, cwd=str(self.root))
        self.assertEqual(parse_qs(urlsplit(url).query), {"folder": [str(self.root)], "window": ["new"],
                                                         "q": ["字 &folder=bad"]})
