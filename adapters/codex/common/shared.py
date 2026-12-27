"""Optional connection to an already running local Codex App Server."""
import json
import os
from pathlib import Path
import time

from .app_server import AppServer, find_reply
from .steering import queue_hint


def endpoint():
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    path = home / "app-server-control" / "app-server-control.sock"
    # Codex may point this entry at a shorter, per-user Unix socket.
    if (home.is_absolute() and path.is_socket() and path.lstat().st_uid == os.getuid()
            and path.stat().st_uid == os.getuid()):
        return str(path.resolve())
    return None


def rpc(ws, seq, method, **params):
    ws.send(json.dumps(dict(id=seq, method=method, params=params)))
    end = time.monotonic() + 5
    while True:
        msg = json.loads(ws.recv(timeout=max(0, end - time.monotonic())))
        if msg.get("id") == seq and "method" not in msg:
            if "error" in msg:
                raise ValueError("codex_rpc_rejected")
            return msg["result"]


def connect(path):
    from websockets.sync.client import unix_connect
    return unix_connect(path, proxy=None, open_timeout=2, close_timeout=1)


def active(sid, *, parent=None, message=None):
    """Discover a live turn, or steer that exact turn without a resume or a second writer."""
    attempted = False
    try:
        path = endpoint()
        if not path:
            return queue_hint("steer_owner_unavailable")
        from core import __version__
        with connect(path) as ws:
            rpc(ws, 1, "initialize", clientInfo={"name": "linkora", "version": __version__})
            ws.send('{"method":"initialized","params":{}}')
            thread = rpc(ws, 2, "thread/read", threadId=sid, includeTurns=False)["thread"]
            if thread["id"] != sid or not AppServer.supports(thread):
                return queue_hint("turn_not_verified")
            if thread["status"]["type"] == "notLoaded":
                return queue_hint("steer_owner_unavailable")
            if thread["status"]["type"] != "active":
                return queue_hint("turn_not_active")
            exact = parent and parent.startswith("turn:")
            rows = rpc(ws, 3, "thread/turns/list", threadId=sid, limit=1,
                       itemsView="summary" if parent and not exact else "notLoaded")["data"]
            if not rows or rows[0]["status"] != "inProgress":
                return queue_hint("turn_not_active")
            turn = rows[0]["id"]
            ref = "turn:" + turn
            if parent is None:
                return {"follow_up_to": ref}
            verified = parent == ref if exact else find_reply(rows[0], f"[linkora:{parent}]")
            if not verified:
                return queue_hint("turn_not_verified")
            attempted = True
            result = rpc(ws, 4, "turn/steer", threadId=sid, expectedTurnId=turn,
                         input=[{"type": "text", "text": message, "text_elements": []}])
            if result.get("turnId") == turn:
                return {"status": "accepted" if exact else "running", "delivery": "accepted", "turn": turn}
    except Exception as exc:
        if not attempted:
            reason = "shared_transport_unavailable" if isinstance(exc, ImportError) else "steer_owner_unavailable"
            return queue_hint(reason)
    # A dropped response is not permission to submit the same message to the queue.
    return {"status": "unknown", "delivery": "unconfirmed", "reason": "steer_unconfirmed",
            "action": "Check the original turn. Do not resend."}
