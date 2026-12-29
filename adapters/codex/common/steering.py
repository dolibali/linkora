"""Forward a supplement to the process owning turn/start. No second writer."""
from contextlib import closing, contextmanager
import hashlib
import json
import socket

from core import store


def queue_hint(reason):
    return {"status": "rejected", "reason": reason, "delivery": "not_sent", "steerable": False,
            "action": "This session cannot be steered right now. To queue a separate task, call "
                      "send_message with the same target, sid and message, a fresh request_id, "
                      "and omit follow_up_to and steerable. It starts immediately if idle."}


def start_turn(sid, marker, previous, text, observed):
    from core.completion import launch
    proc = launch("--resume", pipe=True)
    with proc.stdout:
        with proc.stdin:
            json.dump([sid, marker, previous, text, observed.get("cwd"), observed.get("model"),
                       observed.get("reasoningEffort")], proc.stdin)
        line = proc.stdout.readline()
        if not line:
            raise RuntimeError("turn_start_unconfirmed")
        return json.loads(line)


def run_turn(sid, marker, previous, text, cwd, model, effort):
    """Resume only the exact idle thread selected before the ticket was reserved."""
    from adapters.codex.desktop import Codex
    from core.session import complete
    rid = marker[len("[linkora:"):-1]
    with Codex() as client:
        with closing(store.database()) as db:
            if not db.execute("SELECT 1 FROM tickets WHERE id=? AND agent='codex' AND sid=? "
                              "AND state='pending' AND cursor=?", (rid, sid, json.dumps(previous))).fetchone():
                return
        def idle():
            rows = client.turns(sid)["data"]
            return (not rows and not previous) or (rows and rows[0]["id"] == previous
                                                   and rows[0]["status"] in ("completed", "failed"))

        try:
            if not idle():
                raise ValueError("resume_target_changed")
            info = client.rpc("thread/resume", threadId=sid, excludeTurns=True)
            thread = info["thread"]
            if (thread["id"] != sid or thread["status"]["type"] != "idle" or info["cwd"] != cwd
                    or model and info["model"] != model or effort and info["reasoningEffort"] != effort
                    or not idle()):
                raise ValueError("resume_target_changed")
        except ValueError as exc:
            print(json.dumps({"status": "rejected", "reason": str(exc), "delivery": "not_sent"}), flush=True)
            return
        with listen(sid, marker) as control:
            if not control:
                print(json.dumps({"status": "rejected", "reason": "steer_unavailable", "delivery": "not_sent"}), flush=True)
                return
            turn = client.first_turn(sid, text)
            client.rollout = thread.get("path")
            status = "unknown"
            try:
                print(json.dumps({"status": "pending", "turn": turn, "delivery": "accepted",
                                  "steerable": True}), flush=True)
                status = client.finish(sid, turn, marker, control)
            finally:
                complete(rid, sid, turn, status)


def address(sid, marker):
    key = hashlib.sha256(f"{sid}:{marker}".encode()).hexdigest()[:24]
    return store.STATE / (key + ".sock")


def steer(sid, parent, cursor, message):
    from .shared import active
    if parent.startswith("turn:"):
        return active(sid, parent=parent, message=message)
    path = address(sid, f"[linkora:{parent}]")
    with socket.socket(socket.AF_UNIX) as client:
        client.settimeout(12)
        try:
            client.connect(str(path))
        except OSError:
            return active(sid, parent=parent, message=message)
        client.sendall(message.encode())
        client.shutdown(socket.SHUT_WR)
        reply = client.recv(32)
    if reply == b"accepted":
        return {"status": "running", "delivery": "accepted"}
    if reply == b"inactive":
        raise ValueError("turn_not_active")
    raise RuntimeError("steer_unconfirmed")


@contextmanager
def listen(sid, marker):
    path = address(sid, marker)
    with socket.socket(socket.AF_UNIX) as server:
        try:
            server.bind(str(path))
        except OSError:
            # An unavailable socket must never interrupt normal completion.
            yield None
            return
        try:
            path.chmod(0o600)
            server.listen(4)
            yield server
        finally:
            path.unlink(missing_ok=True)


def accept(server, rpc, sid, turn, pending=None):
    with server.accept()[0] as client:
        client.settimeout(2)
        try:
            with client.makefile("rb") as stream:
                body = stream.read(8193)
            if pending and body.startswith(b"\0") and len(body) <= 8192:
                msg = json.loads(body[1:])
                if isinstance(msg, dict):
                    client.sendall(json.dumps(pending.handle(msg)).encode())
                return
            if not body.strip() or len(body) > 8192 or b"\0" in body:
                return
            try:
                result = rpc("turn/steer", threadId=sid, expectedTurnId=turn,
                             input=[{"type": "text", "text": body.decode(), "text_elements": []}])
            except ValueError:
                client.sendall(b"inactive")
                return
            if result.get("turnId") == turn:
                client.sendall(b"accepted")
        except (OSError, ValueError, RecursionError):
            pass  # A disconnected caller must not cancel the original turn.
