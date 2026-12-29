"""One JSON request within the Manager guest. No host process or shell state is inherited."""
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from uuid import UUID

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[4]))

from adapters.claude.common import messaging
from adapters.claude.common.transcript import require


def desktop_running():
    for proc in Path("/proc").glob("[0-9]*/exe"):
        try:
            if proc.parent.stat().st_uid == os.getuid() and proc.readlink().name == "claude-desktop":
                return True
        except OSError:
            continue
    return False


def check_network():
    # Only inside the managed guest, through its assigned network. No HTTP,
    # credentials, external IP service, host fallback or proxy overrides.
    import socket
    import ssl
    import urllib.request
    require(not {"https", "all"}.intersection(urllib.request.getproxies()), "network_unverified")
    try:
        ctx = ssl.create_default_context()
        for host in ("claude.ai", "api.anthropic.com"):
            with socket.create_connection((host, 443), timeout=3) as sock:
                with ctx.wrap_socket(sock, server_hostname=host):
                    pass
    except OSError:
        raise ValueError("network_unverified") from None


def recover(sid, *, check_only, checked_at=None):
    require(str(UUID(sid)) == sid, "invalid_session")
    active = messaging.resolve(None, restoring=sid)
    for row in active:
        if row["sessionId"] == sid:
            require(row.get("status") == "idle", "busy")
            return {"cursor": messaging.checkpoint(messaging.transcript(sid))}
    require(all(j.get("status") == "idle" for j in active), "gui_busy")
    require(sum(r["id"] == sid for r in messaging.history()) == 1, "session_not_active")
    messaging.transcript(sid)
    opener = "/usr/local/bin/xdg-open"
    require(Path("/etc/cm/browser").is_file() and os.access(opener, os.X_OK)
            and os.access("/usr/local/libexec/cm/cm-mcp", os.X_OK), "manager_link_unavailable")
    if check_only:
        check_network()
        return {"checked_at": time.monotonic()}
    # Both readings come from the same guest clock. A slow host or a
    # suspended operation cannot use an old connectivity check.
    require(type(checked_at) is float and 0 <= time.monotonic() - checked_at <= 15, "network_unverified")
    require(desktop_running(), "desktop_not_ready")
    # Manager's guest link contains only the UUID. Exit 0 is not a receipt.
    try:
        p = subprocess.run([opener, "claude://resume?session=" + sid], stdin=subprocess.DEVNULL,
                           capture_output=True, timeout=5, check=True)
        require(not p.stdout and not p.stderr, "restore_unconfirmed")
    except (OSError, subprocess.SubprocessError):
        raise ValueError("restore_unconfirmed") from None
    return {"opened": "manager_link"}


def main(req):
    op = req["op"]
    if op in ("prepare", "desktop", "draft") and not desktop_running():
        return {"desktop_offline": True}
    if op == "desktop":
        return {"desktop_offline": False}
    if op in ("recovery_check", "resume_link"):
        return recover(req["sid"], check_only=op == "recovery_check", checked_at=req.get("checked_at"))
    require(op != "restore_target", "manager_preflight_required")
    if op == "draft":
        url = req["url"]
        require(url.startswith("claude://code/new?window=new"), "invalid_link")
        handler = subprocess.check_output(["xdg-mime", "query", "default", "x-scheme-handler/claude"],
                                           text=True, timeout=3).strip()
        require(handler == "com.anthropic.Claude.desktop", "desktop_handler_unavailable")
        subprocess.run(["gio", "open", url], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, timeout=5, check=True)
        return {"status": "open_requested", "delivery": "not_sent",
                "action": "Check the new draft in Claude Desktop. No message was sent."}
    return messaging.main(req)


if __name__ == "__main__":
    try:
        print(json.dumps(main(json.load(sys.stdin)), ensure_ascii=False))
    except ValueError as e:
        print(json.dumps({"rejected": str(e) if str(e).isidentifier() else "invalid_data"}))
    except Exception as e:
        print(json.dumps({"error": type(e).__name__}))
