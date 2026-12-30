"""Bounded per-session FIFO. Only the one-shot worker holds the waiting prompt."""
from contextlib import closing
import hashlib
import json
import re
import sqlite3
import time

from adapters.registry import ADAPTERS, ledger
from core import language
from core.errors import LaunchIssue
from core.store import database, notification, QUEUE_TTL as TTL


def expire(db, key, sid):
    return db.execute("UPDATE tickets SET state='rejected' WHERE state='queued' AND agent=? AND sid=? "
                      "AND created<=unixepoch()-?", (key, sid, TTL)).rowcount


def wait_for_slot(db, row, wait):
    end = time.monotonic() + wait
    delay = .1
    while row["state"] == "queued":
        left = end - time.monotonic()
        expired = row["created"] + TTL <= time.time()
        if expired:
            expire(db, row["agent"], row["sid"])
        elif left <= 0:
            break
        else:
            time.sleep(min(left, delay))
            delay = min(delay * 2, 1)
        row = db.execute("SELECT * FROM tickets WHERE id=?", (row["id"],)).fetchone()
    return row, max(0, round(end - time.monotonic()))


def enqueue(db, agent, sid, rid, digest, message, model, effort, steerable, sender=None):
    from core.completion import launch
    key = ledger(agent)
    expire(db, key, sid)
    try:
        inserted = db.execute(
            "INSERT INTO tickets(id,agent,sid,digest,state,sender) SELECT ?,?,?,?,'queued',? WHERE "
            "(SELECT count(*) FROM tickets WHERE agent=? AND sid=? AND state='queued') < 8",
            (rid, key, sid, digest, sender, key, sid)).rowcount
    except sqlite3.IntegrityError:
        raise ValueError("request_conflict") from None
    if not inserted:
        raise ValueError("queue_full")
    try:
        proc = launch("--queued", pipe=True)
        with proc.stdout, proc.stdin:
            json.dump([agent, rid, message, model, effort, steerable], proc.stdin)
    except OSError:
        db.execute("UPDATE tickets SET state='rejected' WHERE id=? AND state='queued'", (rid,))
        raise ValueError("queue_worker_failed") from None
    return {"request_id": rid, "status": "queued", "delivery": "waiting"}


def failed_predecessor(db, agent, row):
    can_recover = getattr(ADAPTERS[agent], "can_recover", None)
    if not can_recover:
        return None
    # Rejected sends and amendments are not turns. Never search past a
    # completed or abandoned turn to find an older failure.
    prior = db.execute(
        "SELECT id,cursor FROM tickets WHERE state='failed' AND rowid=("
        "SELECT max(rowid) FROM tickets WHERE agent=? AND sid=? AND rowid<? "
        "AND state IN ('done','failed','abandoned') AND (state!='abandoned' OR cursor IS NOT NULL))",
        (row["agent"], row["sid"], row["rowid"])).fetchone()
    if not prior or not prior["cursor"]:
        return None
    try:
        cursor = json.loads(prior["cursor"])
    except (ValueError, TypeError):
        return None
    return prior["id"] if can_recover(cursor) else None


def run_queued(agent, rid, text, model, effort, steerable):
    from core.bridge import READ_BACKOFF, background_read, request
    with closing(database()) as db:
        row = db.execute("SELECT rowid,agent,sid,created FROM tickets WHERE id=? AND agent=? AND state='queued'",
                         (rid, ledger(agent))).fetchone()
        if not row:
            return
        sid, deadline = row["sid"], row["created"] + TTL
        delay = .2
        retries = iter(READ_BACKOFF)
        checked_prior = False
        try:
            while (left := deadline - int(time.time())) > 0:
                active = db.execute(
                    "SELECT id,state FROM tickets WHERE agent=? AND sid=? AND state IN "
                    "('pending','running','queued','unknown') ORDER BY state='queued',rowid",
                    (row["agent"], sid)).fetchall()
                if not any(r["id"] == rid for r in active):
                    return
                first = active[0]
                if first["id"] == rid:
                    if not checked_prior:
                        checked_prior = True
                        prior = failed_predecessor(db, agent, row)
                        if prior:
                            # Reconcile once without resending, then recheck FIFO
                            # and let the existing watcher or head waiter take over.
                            background_read(agent, prior, 0, deadline)
                            continue
                    try:
                        request(agent, sid=sid, request_id=rid, message=text, wait=0, model=model,
                                effort=effort, steerable=steerable, _dequeue=True)
                        return
                    except LaunchIssue as exc:
                        # Only retry pre-delivery discovery while the ticket is still queued.
                        if str(exc) not in getattr(ADAPTERS[agent], "transient_read_errors", ()):
                            raise
                        backoff = next(retries, None)
                        if backoff is None or time.time() + backoff >= deadline:
                            return
                        time.sleep(backoff)
                        continue
                    except ValueError as exc:
                        if str(exc) != "busy":
                            raise
                elif first["state"] != "queued" and active[1]["id"] == rid:
                    # Only the head waiter needs to help an unwatched predecessor finish.
                    if not db.execute(
                            "SELECT 1 FROM notifications WHERE id=? AND state='watching' AND expires>unixepoch()",
                            (first["id"],)).fetchone():
                        result = background_read(agent, first["id"], 60, deadline)
                        if result["status"] == "unknown":
                            return
                        if result["status"] in ("done", "failed", "rejected", "abandoned"):
                            checked_prior = True
                            continue
                time.sleep(min(left, delay))
                delay = min(2, delay * 1.6)
        finally:
            db.execute("UPDATE tickets SET state='rejected' WHERE id=? AND state='queued'", (rid,))


def follow_up(db, agent, sid, rid, parent, message, digest):
    direct = agent == "codex" and isinstance(parent, str) and parent.startswith("turn:")
    if direct:
        if not re.fullmatch(r"turn:[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", parent):
            raise ValueError("invalid_follow_up_to")
    elif not isinstance(parent, str) or not re.fullmatch(r"[A-Za-z0-9_-]{6,48}", parent) or rid == parent:
        raise ValueError("invalid_follow_up_to")
    key = ledger(agent)
    binding = f"follow:{parent}:{digest}"
    original = db.execute("SELECT * FROM tickets WHERE id=? AND agent=? AND sid=?", (parent, key, sid)).fetchone()
    if not direct and not original:
        raise ValueError("follow_up_target_mismatch")
    old = db.execute("SELECT * FROM tickets WHERE id=?", (rid,)).fetchone()
    if old:
        if old["digest"] != binding or old["agent"] != key or old["sid"] != sid:
            raise ValueError("request_conflict")
        return {**json.loads(old["cursor"]), "replayed": True}
    adapter = ADAPTERS[agent]
    if (not direct and original["state"] in ("failed", "unknown") and original["cursor"]
            and hasattr(adapter, "can_recover") and adapter.can_recover(json.loads(original["cursor"]))):
        # A direct amendment gets the same read-only reconciliation as get_result.
        from core.bridge import request
        current = request(agent, request_id=parent, wait=0, limit=1)
        if current["status"] in ("unknown", "pending"):
            if current.get("retryable") is False:
                return {"request_id": parent, "follow_up_id": rid, "status": "rejected", "delivery": "not_sent",
                        "reason": "turn_not_verified", "retryable": False,
                        "action": "Amendment not sent. Stop and report the unverified original request_id."}
            return {"request_id": parent, "follow_up_id": rid, "status": "rejected", "delivery": "not_sent",
                    "reason": "turn_not_verified", "action": "Check get_result with the original request_id. Do not resend."}
        if current["status"] != "running":
            raise ValueError("turn_not_active")
        original = db.execute("SELECT * FROM tickets WHERE id=?", (parent,)).fetchone()
    if not direct and original["state"] not in ("pending", "running"):
        raise ValueError("turn_not_active")
    code = language.current() if direct else language.saved(original)
    message = language.prompt(message, code)
    receipt = {"request_id": rid} if direct else {"request_id": parent, "follow_up_id": rid}
    receipt.update(status="unknown", delivery="unconfirmed")
    try:
        # Serialize supplements across MCP processes without locking other sessions during I/O.
        if not db.execute(
                "INSERT INTO tickets(id,agent,sid,digest,state,cursor) SELECT ?,?,?,?,'steering',? "
                "WHERE NOT EXISTS (SELECT 1 FROM tickets WHERE agent=? AND sid=? AND state='steering' "
                "AND created>unixepoch()-60)", (rid, key, sid, binding, json.dumps(receipt), key, sid)).rowcount:
            raise ValueError("follow_up_busy")
    except sqlite3.IntegrityError:
        raise ValueError("request_conflict") from None
    cursor = None if direct else json.loads(original["cursor"])
    updated = None
    try:
        if hasattr(adapter, "with_follow_up"):
            if code:
                digest = hashlib.sha256(message.encode()).hexdigest()
            candidate = json.dumps(adapter.with_follow_up(cursor, digest))
            if not db.execute("UPDATE tickets SET cursor=? WHERE id=? AND cursor=? AND state IN ('running','pending')",
                              (candidate, parent, original["cursor"])).rowcount:
                raise ValueError("turn_changed")
            updated = candidate
        receipt.update(adapter.steer(sid, parent, cursor, message))
        if not direct:
            receipt.update(notification(db, parent))
    except json.JSONDecodeError:
        receipt["reason"] = "steer_unconfirmed"
    except ValueError as exc:
        if updated:
            db.execute("UPDATE tickets SET cursor=? WHERE id=? AND cursor=?", (original["cursor"], parent, updated))
        receipt.update(status="rejected", delivery="not_sent", reason=str(exc)[:120])
    except (RuntimeError, OSError, EOFError):
        receipt["reason"] = "steer_unconfirmed"
    finally:
        db.execute("UPDATE tickets SET cursor=?,state='follow_up' WHERE id=?", (json.dumps(receipt), rid))
    return receipt
