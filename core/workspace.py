"""Select a local directory or an isolated Git checkout without switching branches."""
import os
from pathlib import Path
import re
import secrets
import subprocess

from core.errors import LaunchIssue


def git(cwd, *args, missing_ok=False):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_TERMINAL_PROMPT="0", GIT_NO_LAZY_FETCH="1")
    try:
        result = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True,
                                stdin=subprocess.DEVNULL, env=env, timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        raise LaunchIssue("workspace", "git_unavailable_or_timeout", "Check the local worktrees.") from None
    if result.returncode:
        if missing_ok and result.returncode == 1:
            return None
        raise LaunchIssue("workspace", "git_" + args[0] + "_failed", "Check the repository and branch.")
    return result.stdout.rstrip("\n")


def resolve_base(root, base):
    if base == "HEAD":
        return git(root, "rev-parse", "--verify", "HEAD^{commit}")
    if not base or base.startswith("-") or "\x00" in base:
        raise ValueError("invalid_base_branch")
    if base.startswith("refs/"):
        if not base.startswith(("refs/heads/", "refs/remotes/")):
            raise ValueError("invalid_base_branch")
        refs = [base]
    else:
        refs = ["refs/heads/" + base, "refs/remotes/" + base]
    matches = []
    for ref in refs:
        git(root, "check-ref-format", ref)
        if git(root, "show-ref", "--verify", "--quiet", ref, missing_ok=True) is not None:
            matches.append(ref)
    if len(matches) != 1:
        raise LaunchIssue("workspace", "base_branch_missing_or_ambiguous",
                          "Use an exact local or remote-tracking branch ref. No fetch was performed.")
    return git(root, "rev-parse", "--verify", matches[0] + "^{commit}")


def workspace(cwd=None, worktree=False, base_branch=None, request_id=None):
    if type(worktree) is not bool or (base_branch is not None and not worktree):
        raise ValueError("base_branch_requires_worktree")
    if cwd is None and not worktree:
        return {}
    if not isinstance(cwd, str) or "\x00" in cwd or not Path(cwd).is_absolute() or not Path(cwd).is_dir():
        raise ValueError("valid_absolute_cwd_required")
    path = Path(cwd).resolve()
    if not worktree:
        return {"cwd": str(path), "worktree": False}
    rid = request_id if request_id is not None else secrets.token_hex(8)
    if not re.fullmatch(r"[A-Za-z0-9_-]{6,48}", rid):
        raise ValueError("invalid_request_id")
    root = Path(git(path, "rev-parse", "--show-toplevel")).resolve()
    if root.parent == root or not path.is_relative_to(root):
        raise ValueError("invalid_git_root")
    base = "HEAD" if base_branch is None else base_branch
    sha = resolve_base(root, base)
    target = root.with_name(root.name + ".linkora-" + rid)
    if os.path.lexists(target):
        raise LaunchIssue("workspace", "worktree_exists", "Inspect the existing checkout before retrying.")
    git(root, "worktree", "add", "--quiet", "--detach", str(target), sha)
    folder = target / path.relative_to(root)
    try:
        if (not folder.is_dir() or not folder.resolve().is_relative_to(target)
                or git(folder, "rev-parse", "HEAD") != sha
                or Path(git(folder, "rev-parse", "--show-toplevel")).resolve() != target):
            raise LaunchIssue("workspace", "worktree_mismatch", "Check the selected folder on the base branch.")
    except Exception:
        # No app was opened. Git refuses to remove dirty worktrees.
        git(root, "worktree", "remove", str(target))
        raise
    return {"cwd": str(folder), "worktree": True, "worktree_root": str(target),
            "base_branch": base, "base_commit": sha, "request_id": rid}
