"""Official Claude Desktop, local Code sessions. No managed guest or separate CLI."""
from core.errors import LaunchIssue
from ..common.desktop import DesktopAdapter
from .runtime import NativeRuntime, HELP


class ClaudeDesktop(DesktopAdapter):
    target = "claude_desktop"
    label = "Claude Desktop Code (native macOS, experimental)"
    lock_name = "native_desktop"
    help = HELP

    def __init__(self, runtime=None):
        self.runtime = runtime or NativeRuntime()

    @staticmethod
    def probe():
        try:
            return "running" if NativeRuntime().online() else "stopped"
        except LaunchIssue as exc:
            return "not_installed" if str(exc) == "native_claude_missing" else "unavailable"

    def call(self, op, **req):
        if op == "desktop":
            return {"desktop_offline": not self.runtime.online()}
        if op == "draft":
            return self.runtime.open_link(req["url"])
        from ..common import messaging
        return messaging.main(dict(op=op, **req))
