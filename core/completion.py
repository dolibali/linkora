"""One local completion receipt to the originating session. No resident service."""
from contextlib import closing, ExitStack
import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
from uuid import UUID

from adapters.registry import ADAPTERS, from_ledger, ledger, resolve_caller, worker_env
from core import language
from core.paths import CODE, LEASE
from core.store import database, notification
from core.bridge import background_read, request


def check_origin(agent, meta, name, request_id, caller=None):
    # This is per-call transport context, never a destination in tool arguments.
    meta = meta if isinstance(meta, dict) else {}
    source = resolve_caller(meta, caller)
    if source == agent:
        raise ValueError("notify_requires_unique_caller")
    cls = ADAPTERS[source]
    sid = cls.notification_origin(meta, name, request_id)
    if not isinstance(sid, str) or str(UUID(sid)) != sid:
        raise ValueError("invalid_notification_origin")
    return f"{source}:{sid}"


def sender(agent, meta, name, request_id, caller):
    """Remember the transport identity at creation, without subscribing or waking a client."""
    if not meta:
        return None
    try:
        source = resolve_caller(meta, caller)
        if source == agent:
            return None
        sid = meta.get("threadId" if source == "codex" else "claudecode/sessionId")
        if sid is None and "claudecode/toolUseId" in meta:
            # A tool-only Claude caller can only be resolved while this call is open.
            return check_origin(agent, meta, "track:" + name, request_id, caller)
        if isinstance(sid, str) and str(UUID(sid)) == sid:
            return f"{source}:{sid}"
    except (OSError, RuntimeError, ValueError, KeyError, subprocess.SubprocessError):
        pass  # Missing provenance disables late notices, never normal messaging.
    return None


def launch(*args, pipe=False):
    pin = ["_pinned", str(LEASE[0])] if LEASE else []
    channel = subprocess.PIPE if pipe else subprocess.DEVNULL
    proc = subprocess.Popen([sys.executable, "-IB", str(CODE / "linkora"), *pin, "_notify", *args],
                            cwd=CODE, pass_fds=LEASE, env={**os.environ, **worker_env()}, stdin=channel, stdout=channel, text=True,
                            stderr=subprocess.DEVNULL, start_new_session=True, close_fds=True)
    threading.Thread(target=proc.wait, daemon=True).start()
    return proc


def start_detached(agent, origin, opts):
    # The first Codex turn is owned by its app-server connection. The same
    # one-shot worker starts it and sends the receipt even if MCP disconnects.
    proc = launch(pipe=True)
    try:
        with proc.stdout:
            with proc.stdin:
                json.dump([agent, origin, {**opts, "_language": language.current()}], proc.stdin)
            return json.loads(proc.stdout.readline())
    except (ValueError, OSError):
        return {"request_id": opts["request_id"], "status": "unknown",
                "action": "Check get_result with the same ID. Do not resend."}


def start_worker():
    from core.session import create_session

    agent, origin, opts = json.load(sys.stdin)
    finished = threading.Event()
    wait, limit = opts.pop("wait"), opts.pop("limit", 2400)
    try:
        data = create_session(agent, finished=finished, **opts)
    except ValueError as exc:
        print(json.dumps({"request_id": opts["request_id"], "status": "rejected",
                          "reason": str(exc)[:100], "delivery": "not_sent"}), flush=True)
        return
    rid = data["request_id"]
    if data.get("replayed") or data["status"] != "pending":
        print(json.dumps(data), flush=True)
        return
    if wait and finished.wait(wait):
        try:
            data.update(request(agent, request_id=rid, wait=0, limit=limit))
        except Exception:
            data.update(status="unknown", action="Check get_result. Do not resend.")
    pending = data["status"] in ("pending", "running")
    if pending:
        data = watch(origin, data, inline=True)
    try:
        print(json.dumps(data), flush=True)
    except BrokenPipeError:
        pass
    if pending:
        finished.wait(1830)
        worker(rid)


def watch(origin, result, *, inline=False, late=False):
    if result.get("replayed") or (result.get("status") not in ("pending", "running", "queued")
                                  and result.get("reason") != "awaiting_new_session"):
        return result
    rid = result["request_id"]
    # Errors here must never make a successful first send look like a rejection.
    try:
        with closing(database()) as db:
            mark_question_read(db, result, origin)
            if late:
                # A concurrent reader may already have finished or abandoned this task.
                inserted = db.execute(
                    "INSERT OR IGNORE INTO notifications SELECT id,sender,'watching',unixepoch()+3600 "
                    "FROM tickets WHERE id=? AND sender=? AND state IN ('pending','running','queued','unknown')",
                    (rid, origin)).rowcount
                if not inserted and not db.execute("SELECT 1 FROM notifications WHERE id=?", (rid,)).fetchone():
                    return None  # Read the new state instead of registering a stale notice.
            else:
                inserted = db.execute("INSERT OR IGNORE INTO notifications VALUES(?,?,'watching',unixepoch()+3600)",
                                      (rid, origin)).rowcount
            if inserted and not inline:
                try:
                    launch(rid)
                except OSError:
                    db.execute("UPDATE notifications SET state='failed' WHERE id=?", (rid,))
                    return {**result, "notification":"failed", "action":"Use get_result. Do not resend."}
            result["notification"] = db.execute("SELECT state FROM notifications WHERE id=?", (rid,)).fetchone()[0]
    except (OSError, RuntimeError, sqlite3.Error):
        result.update(notification="unconfirmed", action="Use get_result with the same ID. Do not resend.")
    return result


def resume(db, rid):
    # Only failed *before* sending. Never reclaim queued or uncertain receipts.
    if db.execute("UPDATE notifications SET state='watching' WHERE id=? AND state='failed' "
                  "AND expires>unixepoch()", (rid,)).rowcount:
        try:
            launch(rid)
        except OSError:
            db.execute("UPDATE notifications SET state='failed' WHERE id=? AND state='watching'", (rid,))


def read_result(agent, opts, meta, caller, *, subscribe=False):
    """Only an explicit read by the originating MCP session can consume a notice."""
    rid = opts["request_id"]
    with closing(database()) as db:
        # No lock is held during I/O. One short lease per overlapping MCP
        # reader keeps an in-flight long read ahead of the background watcher.
        row = db.execute("SELECT t.sender,t.state,n.origin,n.state AS notice FROM tickets t "
                         "LEFT JOIN notifications n USING(id) WHERE id=? AND t.agent=?",
                         (rid, ledger(agent))).fetchone()
        owner = (row["origin"] or row["sender"]) if row else None
        if subscribe:
            if not row:
                raise ValueError("unknown_request")
            if row["state"] in ("steering", "follow_up"):
                raise ValueError("use_original_request_id")
            if not owner:
                raise ValueError("notify_origin_unknown")
            try:
                verified = check_origin(agent, meta, "get_result", rid, caller)
            except (OSError, RuntimeError, KeyError, subprocess.SubprocessError):
                raise ValueError("notify_origin_unknown") from None
            if verified != (owner if ":" in owner else "codex:" + owner):
                raise ValueError("notify_origin_mismatch")
            opts.setdefault("wait", 0)
        if not owner or row["notice"] not in (None, "watching", "failed"):
            return request(agent, **opts)
        # A long foreground read can start before another call enables notifications.
        if not subscribe and not row["notice"] and row["state"] not in ("pending", "running", "queued", "unknown"):
            return request(agent, **opts)
        verify_tool = not subscribe and "claudecode/toolUseId" in meta
        if not subscribe and not verify_tool and not matches_origin(owner, meta, caller, rid):
            return request(agent, **opts)
        db.execute("DELETE FROM notification_reads WHERE expires<=unixepoch()")
        lease = db.execute("INSERT INTO notification_reads(id,expires) VALUES(?,unixepoch()+?)",
                           (rid, opts.get("wait", 30) + 30)).lastrowid
        try:
            data = request(agent, **opts)
            status = data["status"]
            final = status == "failed" or status == "done" and "text" in data
            if subscribe and not row["notice"] and data.get("retryable") is not False:
                data = watch(owner, data, late=True)
                if data is None:
                    return request(agent, **{**opts, "wait": 0})
            if final or data.get("blocking"):
                # A plain read usually has no watcher. Avoid probing the Claude
                # caller unless someone subscribed before this read finished.
                if not (row["notice"] or data.get("notification") or notification(db, rid)):
                    return data
                if verify_tool and not matches_origin(owner, meta, caller, rid):
                    return data
                if not final:
                    mark_question_read(db, data, owner)
                    return data
                if db.execute("UPDATE notifications SET state='consumed' WHERE id=? AND state='watching' "
                              "AND EXISTS(SELECT 1 FROM tickets WHERE id=? AND state=?)", (rid, rid, status)).rowcount:
                    data["notification"] = "consumed"
            elif not subscribe and row["sender"] and not row["notice"]:
                data["_can_notify"] = True
            return data
        finally:
            db.execute("DELETE FROM notification_reads WHERE token=? AND id=?", (lease, rid))


def matches_origin(origin, meta, caller, rid):
    try:
        source = resolve_caller(meta, caller)
        if source == "codex":
            return origin in (meta["threadId"], f"codex:{meta['threadId']}")
        if "claudecode/toolUseId" in meta:
            sid = ADAPTERS[source].notification_origin(meta, "get_result", rid)
        else:
            sid = meta["claudecode/sessionId"]
        return origin == f"{source}:{sid}"
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        return False  # Unverified reads leave the original notice intact.


def receipt(client, origin, rid, target, status):
    # Use the complete short message as its own acknowledgement marker.
    label = {"codex": "Codex", "claude_manager": "Claude", "claude_desktop": "Claude"}.get(target, target)
    notice = f"{label} {'已完成' if status == 'done' else '执行失败'} {rid}。"
    return client.notify(origin, notice)


def mark_question_read(db, result, origin):
    if result.get("blocking") and result.get("question_id"):
        db.execute("INSERT OR IGNORE INTO notifications VALUES(?,?,'consumed',unixepoch()+3600)",
                   (result["question_id"], origin))


def question_notice(rid, qid, closed):
    """Only a live blocking RPC needs an extra idle notice. Leave the final watch alone."""
    try:
        with closing(database()) as db, ExitStack() as stack:
            client, delay = None, .5
            while not closed.wait(delay):
                row = db.execute("SELECT origin,expires FROM notifications WHERE id=? AND state='watching' "
                                 "AND expires>unixepoch() AND NOT EXISTS(SELECT 1 FROM notifications WHERE id=?)",
                                 (rid, qid)).fetchone()
                if not row:
                    return
                source, _, sid = row["origin"].partition(":")
                delay = min(5, delay * 2)
                if client is None:
                    client = stack.enter_context(ADAPTERS[source]())
                if not client.notification_ready(sid, 5) or closed.is_set():
                    continue
                if not db.execute("INSERT OR IGNORE INTO notifications SELECT ?,origin,'sending',expires "
                                  "FROM notifications WHERE id=? AND state='watching' AND expires>unixepoch() "
                                  "AND NOT EXISTS(SELECT 1 FROM notification_reads WHERE id=? AND expires>unixepoch())",
                                  (qid, rid, rid)).rowcount:
                    continue
                if closed.is_set():
                    state = "cancelled"
                else:
                    state = client.notify(sid, f"Codex 等待选择 {rid}。")
                if state == "busy_before_send":
                    db.execute("DELETE FROM notifications WHERE id=? AND state='sending'", (qid,))
                    continue
                db.execute("UPDATE notifications SET state=? WHERE id=?", (state, qid))
                return
    except Exception:
        return  # A notice failure cannot cancel the RPC or replay an uncertain notice.


def claim(db, rid, status, expires, stack, source, sid):
    # Keep the notice cancellable until the caller is idle. Recheck both
    # the task and any foreground reader atomically at the dispatch boundary.
    delay = .5
    client = None
    while (left := expires - time.time()) > 0:
        row = db.execute("SELECT t.state, EXISTS(SELECT 1 FROM notification_reads WHERE id=? AND expires>unixepoch()) "
                         "FROM notifications n JOIN tickets t USING(id) WHERE id=? AND n.state='watching'",
                         (rid, rid)).fetchone()
        if not row or row[0] != status:
            return None
        if not row[1]:
            if client is None:
                client = stack.enter_context(ADAPTERS[source]())
            if client.notification_ready(sid, min(30, left)) and db.execute(
                    "UPDATE notifications SET state='sending' WHERE id=? AND state='watching' AND expires>unixepoch() "
                    "AND EXISTS(SELECT 1 FROM tickets WHERE id=? AND state=?) "
                    "AND NOT EXISTS(SELECT 1 FROM notification_reads WHERE id=? AND expires>unixepoch())",
                    (rid, rid, status, rid)).rowcount:
                return client
        time.sleep(min(delay, max(0, expires - time.time())))
        delay = min(10, delay * 2)
    return None


def worker(rid):
    with closing(database()) as db:
        job = db.execute("SELECT n.*, t.agent, t.state AS task_state FROM notifications n JOIN tickets t ON t.id=n.id "
                         "WHERE n.id=? AND n.state='watching'", (rid,)).fetchone()
        if not job:
            return
        phase, state = "watching", "expired"
        try:
            target = from_ledger(job["agent"])
            source, sep, sid = job["origin"].partition(":")
            if not sep:  # Old rows held a bare Codex UUID.
                source, sid = "codex", source
            if source == target or source not in ADAPTERS or str(UUID(sid)) != sid:
                raise ValueError("invalid_notification_route")
            first, backoff = True, 1
            while (left := job["expires"] - int(time.time())) > 0:
                started = time.monotonic()
                if first and job["task_state"] in ("done", "failed", "abandoned"):
                    data = {"status": job["task_state"]}
                else:
                    data = background_read(target, rid, 600, job["expires"])
                first = False
                status = data["status"]
                if status in ("queued", "pending", "running") or data.get("reason") == "awaiting_new_session":
                    # A reader can return before its long wait (e.g. during binding).
                    # Never spin on immediate replies or keep retrying a consumed notice.
                    if not db.execute("SELECT 1 FROM notifications WHERE id=? AND state='watching'", (rid,)).fetchone():
                        return
                    elapsed = time.monotonic() - started
                    if elapsed < backoff:
                        time.sleep(min(backoff - elapsed, left))
                        backoff = min(10, backoff * 2)
                    else:
                        backoff = 1
                    continue
                exhausted = (status == "unknown" and data.get("reason") in
                             getattr(ADAPTERS[target], "transient_read_errors", ()))
                if not exhausted and status not in ("done", "failed"):
                    state = "cancelled" if status == "abandoned" else "unconfirmed"
                    break
                if exhausted:
                    if db.execute("UPDATE notifications SET state='failed' WHERE id=? AND state='watching' "
                                  "AND EXISTS(SELECT 1 FROM tickets WHERE id=? AND state=?)",
                                  (rid, rid, status)).rowcount:
                        return
                else:
                    with ExitStack() as stack:
                        client = claim(db, rid, status, job["expires"], stack, source, sid)
                        if client is not None:
                            phase = "sending"
                            state = receipt(client, sid, rid, target, status)
                            if state == "busy_before_send":
                                # The caller began a turn between the idle probe and delivery.
                                db.execute("UPDATE notifications SET state='watching' WHERE id=? AND state='sending'", (rid,))
                                phase, state = "watching", "expired"
                                continue
                            if state == "failed":  # Never retry a possibly accepted write.
                                state = "unconfirmed"
                            break
                if not db.execute("SELECT 1 FROM notifications WHERE id=? AND state='watching'", (rid,)).fetchone():
                    return
                # Another reader recovered this turn. Re-read without resending.
        except Exception:
            state = "unconfirmed"
        db.execute("UPDATE notifications SET state=? WHERE id=? AND state=?", (state, rid, phase))
