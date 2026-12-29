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

    def _preflight(self, sid):
        self.runtime.unique_account(recovery=True)
        try:
            checked = self.call("recovery_check", sid=sid)
        except ValueError as exc:
            if str(exc) == "busy":
                raise
            if str(exc) == "gui_busy":
                raise LaunchIssue("desktop_ui", "gui_busy", "Wait for other Claude sessions to finish. No message sent.") from None
            reason = str(exc) if str(exc).isidentifier() else "recovery_unverified"
            raise LaunchIssue("sandbox", reason, "Check the sandbox, proxy and original session. No message sent.") from None
        if "checked_at" not in checked and "cursor" not in checked:
            raise LaunchIssue("session", "session_not_active", self.help)
        return checked

    def before_reopen(self, sid):
        if "cursor" in self._preflight(sid):
            raise LaunchIssue("session", "session_changed", self.help)
        self.runtime.unique_account(recovery=True)

    def restore_history(self, sid):
        from adapters.gui import run_control
        checked = self._preflight(sid)
        if "cursor" in checked:
            self.runtime.unique_account(recovery=True)
            return checked["cursor"]
        # Only observe input and foreground ownership. No title matching,
        # screenshot or message passes through the opener.
        idle = run_control(dict(agent=self.target, operation="resumeIdle", idle=self.runtime.launch_idle))
        self.runtime.unique_account(recovery=True)
        found = None
        try:
            try:
                found = self.call("resume_link", sid=sid, checked_at=checked["checked_at"])
            finally:
                if not found or "cursor" not in found:
                    run_control(dict(agent=self.target, operation="resumeFocus", idle=idle))
            if found.get("opened") == "manager_link":
                found = self.call("await_active", sid=sid, wait=12)
            if "cursor" not in found:
                raise ValueError("restore_unconfirmed")
            self.runtime.unique_account(recovery=True)
        except (ValueError, RuntimeError) as exc:
            # A queued job must not redispatch a link on transport loss.
            if isinstance(exc, ValueError) and str(exc) == "busy":
                raise
            if isinstance(exc, LaunchIssue) and exc.stage == "sandbox" and str(exc) not in self.transient_read_errors:
                raise
            reason = str(exc) if isinstance(exc, ValueError) and str(exc).isidentifier() else "restore_unconfirmed"
            raise LaunchIssue("session", reason, "Check the original session. No message sent.") from None
        return found["cursor"]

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
        if op == "prepare" and "cursor" in data and self.runtime.launch_idle:
            # The cold desktop may have restored the target by itself.
            self.runtime.unique_account(recovery=True)
        return data
