"""Codex end-of-turn choices and live, owner-only user-input requests."""
import json
from pathlib import Path
import socket
import threading

from core.questions import choice, explicit, question_id
from .steering import address


def suggestion(items, text):
    # A user reply, including a reply to the desktop card, supersedes it.
    current = False
    for item in reversed(items):
        if item["type"] == "userMessage":
            break
        if item["type"] == "agentMessage" and item.get("phase") == "final_answer" and item.get("text") == text:
            current = True
        if item["type"] == "agentMessage" and item.get("questions"):
            group = item["questions"]
            if isinstance(group, list) and len(group) == 1 and isinstance(group[0], dict):
                return choice(item.get("id"), group[0].get("title"), group[0].get("options"))
            return None
    return explicit(text) if current else None


def ordinary_call(path, key):
    # Connector consent can use the same RPC. Require a matching ordinary
    # function call in the owner's own rollout, not just a plausible label.
    if not path or not key:
        return False
    try:
        with Path(path).open("rb") as stream:
            stream.seek(max(0, stream.seek(0, 2) - 65536))
            for line in reversed(stream.read(65536).splitlines()):
                if key.encode() in line:
                    row = json.loads(line)
                    p = row.get("payload", {})
                    if row.get("type") == "response_item" and p.get("call_id") == key:
                        return p.get("type") == "function_call" and p.get("name") == "request_user_input"
    except (OSError, ValueError, AttributeError, TypeError):
        pass
    return False


class Pending:
    """Only the turn owner holds the RPC ID, labels and write capability."""
    def __init__(self, sid, turn, marker, path, writer):
        self.sid, self.turn, self.marker = sid, turn, marker
        self.path, self.writer = path, writer
        self.flag = address(sid, marker).with_suffix(".ask")
        self.item = None
        self.seen = set()

    def open(self, event):
        p = event.get("params")
        if not isinstance(p, dict) or type(event.get("id")) not in (str, int):
            return False
        group = p.get("questions")
        if (p.get("threadId") != self.sid or p.get("turnId") != self.turn
                or p.get("isBlocking") is not True or not isinstance(group, list) or len(group) != 1):
            return False
        if event["id"] in self.seen:
            return True
        if self.item:
            return False
        q = group[0]
        if (not isinstance(q, dict) or q.get("isSecret") or not isinstance(q.get("id"), str)
                or not q["id"] or not isinstance(q.get("options"), list)):
            return False
        labels = [o.get("label") if isinstance(o, dict) else None for o in q["options"]]
        item = choice(p.get("itemId"), q.get("question"), labels, blocking=True)
        if not item or not ordinary_call(self.path, item["key"]):
            return False
        try:
            self.flag.touch(mode=0o600)
        except OSError:
            return False
        self.item, self.rpc_id, self.field = item, event["id"], q["id"]
        self.seen.add(self.rpc_id)
        self.closed = threading.Event()
        from core.completion import question_notice
        rid = self.marker[len("[linkora:"):-1]
        qid = question_id("codex", self.sid, rid, self.turn, item)
        try:
            threading.Thread(target=question_notice, args=(rid, qid, self.closed), daemon=True).start()
        except RuntimeError:
            pass  # The caller can still read and answer the question.
        return True

    def close(self):
        if self.item:
            self.item = None
            self.closed.set()
            self.flag.unlink(missing_ok=True)

    def handle(self, msg):
        if not self.item or msg.get("turn") != self.turn:
            return {}
        if "answer" not in msg:
            return self.item
        if msg.get("key") != self.item["key"] or msg["answer"] not in self.item["options"]:
            return {}
        self.close()  # Consume before writing, including an uncertain write.
        answers = {self.field: {"answers": [msg["answer"]]}}
        self.writer.write((json.dumps({"id": self.rpc_id, "result": {"answers": answers}}) + "\n").encode())
        return {"delivery": "submitted"}


def contact(sid, marker, turn, **params):
    path = address(sid, marker)
    if not path.with_suffix(".ask").exists():
        return {}
    with socket.socket(socket.AF_UNIX) as client:
        client.settimeout(2)
        client.connect(str(path))
        client.sendall(b"\0" + json.dumps(dict(turn=turn, **params)).encode())
        client.shutdown(socket.SHUT_WR)
        with client.makefile("rb") as stream:
            return json.loads(stream.read(65536))


def answer(sid, parent, turn, key, label):
    try:
        reply = contact(sid, f"[linkora:{parent}]", turn, key=key, answer=label)
    except (OSError, ValueError):
        return {"request_id": parent, "status": "unknown", "delivery": "unknown",
                "action": "Read the original ID. Do not repeat the answer."}
    if not reply:
        raise ValueError("question_inactive")
    return {"request_id": parent, "status": "running", **reply}
