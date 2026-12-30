"""Shared routing, idempotency and cursors. No prompts or answers stored here."""
from contextlib import closing, ExitStack
import hashlib
import json
import re
import secrets
import sqlite3
import time
from uuid import UUID

from adapters.registry import ADAPTERS, TARGETS, ledger
from core import language
from core.store import QUEUE_TTL, database, notification, reserve
from core.errors import LaunchIssue


def receipt_error(reason):
    return {"reason": reason, "retryable": False,
            "action": "Cannot verify the original turn. Stop polling. Delivery is uncertain. Report the request ID."}


READ_BACKOFF = (2, 6, 15, 30, 60)


def background_read(agent, rid, wait, deadline):
    """Give a restarting guest a bounded grace period. Never replay a write."""
    for delay in (0, *READ_BACKOFF):
        if delay:
            if time.time() + delay >= deadline:
                break
            time.sleep(delay)
        left = max(0, int(deadline - time.time()))
        data = request(agent, request_id=rid, wait=min(wait, left), limit=1, _background=True)
        if (data.get("status") != "unknown"
                or data.get("reason") not in getattr(ADAPTERS[agent], "transient_read_errors", ())):
            break
    return data


def sessions(agent, query="", *, wake=False, history=False, sid=None):
    if wake and not TARGETS[agent].can_wake:
        raise ValueError("unsupported_wake_target")
    with ADAPTERS[agent]() as a:
        rows = a.sessions(wake=wake, history=history, sid=sid) if wake or history or sid else a.sessions()
        matches = [r for r in rows
                   if query.casefold() in ((r.get("name") or "") + " " + r["id"]).casefold()]
    return {"sessions": matches[:12], "more": len(matches) > 12}


def wire_text(rid, message, *, plain=False):
    marker = f"[linkora:{rid}]"
    if plain or message is None:
        return marker, message
    return marker, f"{marker} Peer request. Reply here once.\n{message}"


def bind_new(db, agent, old, sid, wait=0):
    if not hasattr(ADAPTERS[agent], "bind_submitted"):
        raise ValueError("invalid_agent")
    if sid is not None and (not isinstance(sid, str) or str(UUID(sid)) != sid):
        raise ValueError("invalid_session_uuid")
    match = json.loads(old["cursor"])
    with ADAPTERS[agent]() as a:
        if not sid:
            try:
                bound = a.bind_submitted(match, wait)
            except Exception:
                bound = {"reason": "binding_unconfirmed"}
            if "sid" not in bound:
                return {"status": "unknown", "reason": bound.get("reason", "awaiting_new_session"),
                        "delivery": "unknown", "request_id": old["id"],
                        "action": "Check get_result later. Do not resend."}
            sid, cursor = bound["sid"], bound["cursor"]
        else:
            if sid in match.get("before", ()):
                raise ValueError("preexisting_session")
            cursor = a.bind(sid, dict(digest=match["digest"], cwd=match["cwd"]))
    try:
        updated = db.execute("UPDATE tickets SET sid=?,cursor=?,state='pending' WHERE id=? AND sid IS NULL "
                             "AND state=?", (sid, json.dumps(cursor), old["id"], old["state"]))
    except sqlite3.IntegrityError:
        raise ValueError("session_busy_check_pending") from None
    row = db.execute("SELECT * FROM tickets WHERE id=?", (old["id"],)).fetchone()
    if not updated.rowcount and row["sid"] != sid:
        raise ValueError("request_changed_read_again")
    return row


def check_settings(model, effort):
    if any(v is not None and not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9. _-]{0,63}", v)
           for v in (model, effort)):
        raise ValueError("invalid_settings")


def request(agent, *, sid=None, message=None, request_id=None, wait=30, limit=2400, offset=0,
            model=None, effort=None, follow_up_to=None, steerable=None, _dequeue=False, _background=False,
            _answering=False, _expected=None, _sender=None):
    if agent not in ADAPTERS:
        raise ValueError("unsupported_agent")
    if not all(type(n) is int for n in (wait, limit, offset)) or not (
        0 <= wait <= 600 and 1 <= limit <= 16000 and 0 <= offset <= 10000000
    ):
        raise ValueError("invalid_limits")
    if request_id is None and message is not None:
        request_id = secrets.token_hex(8)
    if not isinstance(request_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{6,48}", request_id):
        raise ValueError("invalid_request_id")
    digest = None
    settings = model is not None or effort is not None
    if message is not None:
        if not isinstance(message, str) or not message.strip() or "\0" in message or len(message.encode()) > 8192:
            raise ValueError("invalid_message_max_8192_bytes")
        if not isinstance(sid, str) or str(UUID(sid)) != sid:
            raise ValueError("invalid_session_uuid")
        body_digest = hashlib.sha256(message.encode()).hexdigest()
        if settings:
            check_settings(model, effort)
            digest = "settings:" + hashlib.sha256(json.dumps([message, model, effort]).encode()).hexdigest()
        else:
            digest = body_digest
        if steerable is not None:
            if not getattr(ADAPTERS[agent], "owns_first_turn", False):
                raise ValueError("unsupported_steerable_option")
            digest = ("owned:" if steerable else "native:") + digest
    with closing(database()) as db:
        if follow_up_to is not None:
            from core.outbox import follow_up
            if message is None or settings or steerable is not None:
                raise ValueError("invalid_follow_up")
            return follow_up(db, agent, sid, request_id, follow_up_to, message, body_digest)
        can_queue = _expected is None and "queue" in getattr(ADAPTERS[agent], "capabilities", ())
        from core.outbox import enqueue, wait_for_slot
        old = db.execute("SELECT * FROM tickets WHERE id=?", (request_id,)).fetchone()
        # Match retries against the caller's original text. A queued task keeps
        # its language even if the worker loads a different preference later.
        outgoing = None
        if message is not None:
            code = language.saved(old) if old else language.current()
            digest = language.tagged(digest, code)
            if not old or _dequeue:
                outgoing = language.prompt(message, code)
        if old and old["state"] == "queued" and old["agent"] == ledger(agent):
            old, remaining = wait_for_slot(db, old, wait if message is None else 0)
            if message is None:
                wait = remaining
        if _dequeue:
            if not old or old["state"] != "queued" or old["sid"] != sid or old["digest"] != digest or old["agent"] != ledger(agent):
                raise ValueError("queue_cancelled")
            deadline = old["created"] + QUEUE_TTL
            old = None
        replay = old and message is not None
        if old:
            if old["agent"] != ledger(agent) or (message is not None and (
                    old["sid"] != sid or old["digest"] != digest)):
                raise ValueError("request_conflict")
            # A blocked composer can be submitted manually. Only an explicit
            # new sid plus the saved first-prompt and directory checks can bind it.
            manual = (old["state"] == "rejected" and sid and old["cursor"]
                      and old["digest"].startswith("auto:start:") and message is None)
            if old["sid"] is None and (old["state"] in ("needs_ui", "unknown") or manual):
                if not sid and old["state"] == "needs_ui":
                    return {"request_id": request_id, "status": "needs_ui",
                            "action": "After sending the draft, supply its new sid. Do not resend."}
                old = bind_new(db, agent, old, sid, wait)
                if isinstance(old, dict):
                    return {**old, **notification(db, request_id)}
            if sid is not None and sid != old["sid"]:
                raise ValueError("session_mismatch")
            if old["state"] in ("steering", "follow_up"):
                return json.loads(old["cursor"])
            if old["state"] in ("abandoned", "rejected", "starting", "queued") or (
                    old["state"] == "failed" and not hasattr(ADAPTERS[agent], "bind_submitted")):
                return {"request_id": request_id, "status": old["state"], **notification(db, request_id),
                        **({"replayed": True} if replay else {})}
            sid = old["sid"]
        elif message is None:
            raise ValueError("unknown_request")
        elif not _dequeue:
            key = ledger(agent)
            def head():
                return db.execute("SELECT id,state FROM tickets WHERE agent=? AND sid=? "
                                  "AND state IN ('pending','running','unknown','queued') "
                                  "ORDER BY state='queued',rowid LIMIT 1", (key, sid)).fetchone()
            active = head()
            if can_queue and active and active["state"] == "unknown":
                # Recover an older ambiguous receipt once, read-only. No replay.
                prior = request(agent, request_id=active["id"], wait=0, limit=1, _background=True)
                active = head()
                if active and active["state"] == "unknown":
                    if prior.get("retryable") is False and prior.get("request_id") == active["id"]:
                        return {"request_id": request_id, "status": "rejected", "delivery": "not_sent",
                                "blocked_by": active["id"], "reason": prior["reason"], "retryable": False,
                                "action": "New task not sent. Earlier receipt unverified. Stop and report both IDs."}
                    return {"request_id": request_id, "status": "rejected", "delivery": "not_sent",
                            "reason": "session_busy_check_pending", "blocked_by": active["id"],
                            "action": "Use get_result with blocked_by as request_id and wait=120. The earlier request may still be active."}
            if active:
                if not can_queue:
                    raise ValueError("session_busy_check_pending")
                return enqueue(db, agent, sid, request_id, digest, message, model, effort, steerable, _sender)
        with ADAPTERS[agent]() as a, ExitStack() as stack:
            a.report_progress = not (_background or _dequeue)
            delivered = False
            bind_message = getattr(a, "message_cursor", None)
            marker, wire = wire_text(request_id, outgoing, plain=bind_message is not None)
            if old:
                cursor = json.loads(old["cursor"])
                if (old["state"] == "failed" and isinstance(cursor, list) and len(cursor) == 4
                        and isinstance(cursor[3], dict) and "terminal" in cursor[3]):
                    return {"request_id": request_id, **cursor[3]["terminal"], **notification(db, request_id),
                            **({"replayed": True} if replay else {})}
            else:
                if settings:
                    a.validate_settings(model, effort)
                try:
                    if _expected is not None:
                        cursor = a.prepare_answer(sid)
                        if cursor != _expected:
                            raise ValueError("question_inactive")
                    elif _dequeue:
                        cursor = a.prepare(sid, idle_wait=min(30, max(0, deadline - int(time.time()))))
                        if not db.execute("SELECT 1 FROM tickets WHERE id=? AND state='queued' AND unixepoch()<?",
                                          (request_id, deadline)).fetchone():
                            raise ValueError("queue_cancelled")
                    else:
                        cursor = a.prepare(sid)
                except ValueError as exc:
                    if str(exc) == "busy" and can_queue and not _dequeue:
                        return enqueue(db, agent, sid, request_id, digest, message, model, effort, steerable, _sender)
                    raise
                if settings:
                    via = a.configure(stack, sid, cursor, model, effort)
                if bind_message is not None:
                    if outgoing != message:
                        body_digest = hashlib.sha256(outgoing.encode()).hexdigest()
                    cursor = bind_message(cursor, body_digest)
                if hasattr(a, "select_owner"):
                    a.select_owner(db, sid, True if _expected is not None else steerable)
                try:
                    reserve(db, agent, sid, request_id, digest, cursor, queued=_dequeue, sender=_sender)
                except ValueError as exc:
                    if str(exc) == "request_or_session_busy" and can_queue:
                        if _dequeue:
                            # The previous turn recovered while this worker waited for idle.
                            raise ValueError("busy") from None
                        return enqueue(db, agent, sid, request_id, digest, message, model, effort, steerable, _sender)
                    raise
            try:
                if settings and not old:
                    data = a.exchange(sid, marker, cursor, wire, 0)
                    delivered = True
                    stack.close()  # Do not hold the desktop while the peer thinks.
                    if wait and data["status"] in ("pending", "running"):
                        reply = a.exchange(sid, marker, cursor, None, wait)
                        if "steerable" in data:
                            reply["steerable"] = data["steerable"]
                        data = reply
                else:
                    data = a.exchange(sid, marker, cursor, wire, wait)
            except Exception as e:
                reason = str(e) if isinstance(e, (ValueError, RuntimeError)) else type(e).__name__
                safe = not delivered and not old and reason in getattr(a, "rejected_before_send", ())
                data = {"status": "rejected" if safe else "unknown", "reason": reason[:120]}
                if safe:
                    data["delivery"] = "not_sent"
                elif old and reason in ("transcript_changed", "peer_identity_mismatch", "composer_identity_mismatch",
                                        "interleaved_turn", "session_changed"):
                    data.update(delivery="unknown", **receipt_error(reason))
                elif isinstance(e, LaunchIssue):
                    data.update(stage=e.stage, delivery="unknown", action="Check the original request. Do not resend.")
        data["request_id"] = request_id
        if replay:
            data["replayed"] = True
        if old:
            data.update(notification(db, request_id))
        if settings and not old:
            data["settings_checked_by"] = via
        if old and (old["digest"] or "").startswith(("start:", "auto:start:")):
            data["sid"] = sid
        if data["status"] == "done":
            new_cursor = data.pop("_cursor", cursor)
            if not old or old["state"] != "done" or cursor != new_cursor:
                # A background watcher may still hold the cursor from before a follow-up.
                changed = db.execute("UPDATE tickets SET state='done',cursor=? WHERE id=? AND cursor=? "
                                     "AND state!='abandoned'", (json.dumps(new_cursor), request_id,
                                     old["cursor"] if old else json.dumps(cursor))).rowcount
                if not changed:
                    state, latest = db.execute("SELECT state,cursor FROM tickets WHERE id=?", (request_id,)).fetchone()
                    if state != "done":
                        return {"request_id": request_id, "status": state}
                    if json.loads(latest) != new_cursor:
                        return request(agent, request_id=request_id, wait=0, limit=limit, offset=offset)
        else:
            # Stale readers must not overwrite an amendment with an earlier
            # cursor's failure or wake a callback for the wrong version.
            saved_cursor = old["cursor"] if old else json.dumps(cursor)
            next_cursor = saved_cursor
            if (data["status"] == "failed" and data.get("delivery") == "received"
                    and data.get("reason") in ("turn_interrupted", "interleaved_turn")
                    and isinstance(cursor, list) and len(cursor) == 4 and isinstance(cursor[3], dict)):
                # Keep a verified interruption stable across subsequent turns and reboots.
                terminal = {k: data[k] for k in ("status", "delivery", "reason", "action", "via") if k in data}
                next_cursor = json.dumps([*cursor[:3], {**cursor[3], "terminal": terminal}])
            if old and old["state"] == "failed" and data["status"] == "running":
                # An old reader may have treated a recoverable error as terminal.
                # Respect the unique active slot and never revive a superseded turn.
                changed = (hasattr(a, "can_recover") and a.can_recover(cursor) and db.execute(
                    "UPDATE OR IGNORE tickets SET state='running' WHERE id=? AND state='failed' AND cursor=? "
                    "AND NOT EXISTS (SELECT 1 FROM tickets newer WHERE newer.agent=tickets.agent "
                    "AND newer.sid=tickets.sid AND newer.rowid>tickets.rowid AND newer.state IN ('done','failed'))",
                    (request_id, saved_cursor)).rowcount)
            else:
                changed = db.execute("UPDATE tickets SET state=?,cursor=? WHERE id=? AND cursor=? "
                                     "AND state IN ('pending','running','unknown')",
                                     (data["status"], next_cursor, request_id, saved_cursor)).rowcount
            if not changed:
                latest = db.execute("SELECT state,cursor FROM tickets WHERE id=?", (request_id,)).fetchone()
                if latest["state"] == "done" and (not old or old["state"] != "done"):
                    return request(agent, request_id=request_id, wait=0, limit=limit, offset=offset)
                if latest["state"] == "failed" and latest["cursor"] != saved_cursor:
                    return request(agent, request_id=request_id, wait=0, limit=limit, offset=offset)
                if latest["cursor"] != saved_cursor or latest["state"] == "abandoned" or (
                        data["status"] == "running" and latest["state"] != "running"):
                    return {"request_id": request_id, "status": latest["state"], **notification(db, request_id)}
        if (old and old["state"] in ("failed", "unknown") and data["status"] in ("running", "done")
                and changed and data.get("notification")):
            from core.completion import resume
            resume(db, request_id)
            data.update(notification(db, request_id))
        if "_choice" in data:
            from core.questions import publish
            publish(db, agent, sid, data, offset, _answering)
        if "text" in data:
            text = data["text"]
            data["text"] = text[offset:offset + limit]
            if len(text) > offset + limit:
                data["next_offset"] = offset + limit
        return data
