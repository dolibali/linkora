"""Local macOS Claude app only. Never resolve a link through the default URL handler."""
from core.errors import LaunchIssue
from platforms.apps import installation as locate
from platforms.macos.process import ensure_app, open_app, running
from ..common.deeplink import code_link

HELP = "Check the local Claude Desktop installation and its Code session."


def installation():
    try:
        return locate("claude_desktop").path
    except LaunchIssue as exc:
        if str(exc) == "app_missing":
            raise LaunchIssue("desktop", "native_claude_missing", exc.action) from None
        raise


def draft(message=""):
    open_app(installation(), code_link(message))
    return {"status": "open_requested", "delivery": "not_sent",
            "action": "Review the draft in native Claude Desktop."}


class NativeRuntime:
    def __init__(self):
        self.app = installation()

    def online(self):
        return running(self.app + "/Contents/MacOS/Claude")

    def ensure(self, launch=False):
        # Only writes or explicit wake may start the local app. A stopped app
        # does not prevent read-only history or receipt lookup.
        if launch and not self.online():
            self.open_desktop()

    def open_desktop(self):
        ensure_app("native_claude", self.app, "Claude")

    def unique_account(self):
        from ..common.messaging import DESKTOP_SESSIONS
        if not self.online():
            raise LaunchIssue("desktop", "desktop_not_ready", HELP)
        if len({p.parent for p in DESKTOP_SESSIONS.glob("*/*/local_*.json")}) > 1:
            raise LaunchIssue("desktop", "ambiguous_native_profile", HELP)

    def open_link(self, url):
        if not url.startswith("claude://code/new?window=new"):
            raise ValueError("invalid_link")
        open_app(self.app, url)
        return {"status": "open_requested", "delivery": "not_sent"}
