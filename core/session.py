"""One first-turn receipt, one submit boundary. Adapters own the actual launch."""
from contextlib import closing, ExitStack
import hashlib
from functools import partial
import json
import re
from uuid import UUID

from adapters.registry import ADAPTERS, TARGETS, ledger
from core import language
from core.errors import LaunchIssue
from core.bridge import bind_new, check_settings, wire_text
from core.store import database, notification
from core.workspace import workspace


class FirstTurn:
    def __init__(self, db, agent, rid, finished=None):
        self.db, self.agent, self.rid = db, agent, rid
        self.finished = finished
        self.attempted = False

    def arm(self, *, sid=None, cursor=""):
        # Commit the intent before handing control to the only sending operation.
        if sid is not None and str(UUID(sid)) != sid:
            raise ValueError("invalid_session_uuid")
        state = "pending" if sid else "unknown"
        if not self.db.execute("UPDATE tickets SET sid=?,cursor=?,state=? WHERE id=? AND state='starting'",
                               (sid, json.dumps(cursor), state, self.rid)).rowcount:
            raise ValueError("creation_cancelled")
        self.attempted = True
        # Only immutable IDs cross into a background reader, never this SQLite handle.
        return partial(complete, self.rid, sid, finished=self.finished) if sid else None

    def bind(self):
        row = self.db.execute("SELECT * FROM tickets WHERE id=?", (self.rid,)).fetchone()
        if row["state"] == "unknown" and not row["sid"]:
            row = bind_new(self.db, self.agent, row, None, wait=5)
        if isinstance(row, dict):
            return row
        return {"sid": row["sid"], "status": row["state"], "delivery": "received"}


def complete(rid, sid, turn, status, *, finished=None):
    try:
        with closing(database()) as db:
            db.execute("UPDATE tickets SET state=?,cursor=? WHERE id=? AND sid=? "
                       "AND state IN ('pending','running','unknown')",
                       (status, json.dumps({"turn": turn} if status == "done" else ""), rid, sid))
    finally:
        if finished is not None:
            finished.set()


def create_session(agent, *, request_id, message, cwd=None, worktree=False, base_branch=None,
                   model=None, effort=None, finished=None, _language=None, _sender=None):
    cls = ADAPTERS[agent]
    if not re.fullmatch(r"[A-Za-z0-9_-]{6,48}", request_id):
        raise ValueError("invalid_request_id")
    if not message.strip() or "\0" in message or len(message.encode()) > 8192:
        raise ValueError("invalid_message_max_8192_bytes")
    if TARGETS[agent].requires_cwd and not cwd:
        raise ValueError("valid_absolute_cwd_required")
    check_settings(model, effort)
    code = language.current() if _language is None else _language
    digest = cls.start_prefix + hashlib.sha256(json.dumps(
        [message, cwd, worktree, base_branch, model, effort]).encode()).hexdigest()
    meta = {"request_id": request_id}
    with closing(database()) as db:
        cur = db.execute("INSERT INTO tickets(id,agent,digest,state,sender) VALUES(?,?,?,'starting',?) "
                         "ON CONFLICT(id) DO NOTHING", (request_id, ledger(agent), language.tagged(digest, code), _sender))
        if not cur.rowcount:
            old = db.execute("SELECT * FROM tickets WHERE id=?", (request_id,)).fetchone()
            if old["agent"] != ledger(agent) or old["digest"] != language.tagged(digest, language.saved(old)):
                raise ValueError("request_conflict")
            return {**meta, "sid": old["sid"], "status": old["state"], "replayed": True,
                    "action": "Use get_result. No new send.", **notification(db, request_id)}
        ticket = FirstTurn(db, agent, request_id, finished)
        try:
            marker, text = wire_text(request_id, language.prompt(message, code),
                                     plain=getattr(cls, "plain_first_turn", False))
            if cls.wire_limit is not None and len(text.encode()) > cls.wire_limit:
                raise ValueError("message_with_marker_too_long")
            with ExitStack() as stack:
                if not cls.slots.acquire(blocking=False):
                    raise ValueError("new_threads_busy")
                stack.callback(cls.slots.release)
                client = stack.enter_context(cls())
                client.validate_settings(model, effort)
                meta.update(workspace(cwd, worktree, base_branch, request_id))
                data = client.start(ticket, stack, meta, marker, text, model, effort)
                return {**meta, **data}
        except Exception as exc:
            if ticket.attempted:
                result = {"status": "unknown", "delivery": "unknown", "reason": "turn_start_unconfirmed",
                          "action": "Check get_result. Do not resend."}
            elif isinstance(exc, LaunchIssue):
                result = exc.result()
            else:
                reason = str(exc) if isinstance(exc, ValueError) and str(exc).isidentifier() else "start_failed"
                result = LaunchIssue("start", reason, "Check settings and working directory.").result()
            db.execute("UPDATE tickets SET state=? WHERE id=? AND state IN ('starting','pending','unknown')",
                       (result["status"], request_id))
            return {**meta, **result}
