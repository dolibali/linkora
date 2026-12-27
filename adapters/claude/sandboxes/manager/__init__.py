"""Claude Desktop Code in a Claude Manager Linux guest."""
import json

from ...common.desktop import DesktopAdapter
from .runtime import DESKTOP, ManagerRuntime
from core.errors import LaunchIssue


class ClaudeManager(DesktopAdapter):
    target = "claude_manager"
    transient_read_errors = frozenset({"manager_not_running", "sandbox_not_running", "manager_daemon_error",
                                       "manager_timeout", "manager_command_failed", "manager_unavailable"})
    lock_name = "cc_desktop"
    isolated_draft = True
    can_trust_worktree = True
    help = DESKTOP
    workspace_error = ("cc_workspace_unavailable", "Check the sandbox share and exact repository path. No sharing was changed.")
    label = "Claude Desktop Code in Claude Manager"

    def __init__(self, runtime=None):
        self.runtime = runtime or ManagerRuntime()

    @staticmethod
    def probe():
        runtime = ManagerRuntime()
        try:
            return runtime.state() if runtime.online() else "stopped"
        except LaunchIssue as exc:
            if str(exc) == "app_missing":
                return "not_installed"
            raise

    def call(self, op, **req):
        raw = self.runtime.execute(
            ["python3", "-IB", "adapters/claude/sandboxes/manager/guest.py"],
            json.dumps(dict(op=op, **req)), req.get("wait", 0) + 16)
        data = json.loads(raw)
        if "rejected" in data:
            raise ValueError(data["rejected"])
        if "error" in data:
            if op == "sessions" and data["error"] == "TimeoutExpired":
                raise LaunchIssue("discovery", "session_list_timeout",
                                  "Session discovery timed out twice. Retry when the desktop is ready.")
            raise RuntimeError("guest_" + data["error"])
        return data
