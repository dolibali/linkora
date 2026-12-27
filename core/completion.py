"""One local completion receipt to the originating session. No resident service."""
from contextlib import closing
import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
from uuid import UUID

from adapters.registry import ADAPTERS, from_ledger, resolve_caller, worker_env
from core.paths import CODE, LEASE
from core.store import database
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
                json.dump([agent, origin, opts], proc.stdin)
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


def watch(origin, result, *, inline=False):
    if result.get("replayed") or (result.get("status") not in ("pending", "running", "queued")
                                  and result.get("reason") != "awaiting_new_session"):
        return result
    rid = result["request_id"]
    # Errors here must never make a successful first send look like a rejection.
    try:
        with closing(database()) as db:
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


def receipt(source, origin, rid, target, status):
    # Never embed the other model's output in a new prompt. A matching task
    # can read it as tool data with the same request ID.
    marker = f"[linkora-result:{rid}]"
    notice = (f"{marker} {target} {status}. For a matching pending task use get_result "
              f"target={target} request_id={rid}. Never relay. Otherwise reply OK without tools.")
    with ADAPTERS[source]() as client:
        return client.notify(origin, marker, notice)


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
            first = True
            while (left := job["expires"] - int(time.time())) > 0:
                if first and job["task_state"] in ("done", "failed", "abandoned"):
                    data = {"status": job["task_state"]}
                else:
                    data = background_read(target, rid, 600, job["expires"])
                first = False
                status = data["status"]
                if status == "queued":
                    time.sleep(min(2, left))
                    continue
                if status in ("pending", "running") or data.get("reason") == "awaiting_new_session":
                    continue
                exhausted = (status == "unknown" and data.get("reason") in
                             getattr(ADAPTERS[target], "transient_read_errors", ()))
                if not exhausted and status not in ("done", "failed"):
                    state = "cancelled" if status == "abandoned" else "unconfirmed"
                    break
                # Claim only the state we observed. An exhausted read never sent
                # anything, so a subsequent verified recovery can rearm its watch.
                if not db.execute("UPDATE notifications SET state=? WHERE id=? AND state='watching' "
                                  "AND EXISTS(SELECT 1 FROM tickets WHERE id=? AND state=?)",
                                  ("failed" if exhausted else "sending", rid, rid, status)).rowcount:
                    if db.execute("SELECT 1 FROM notifications WHERE id=? AND state='watching'", (rid,)).fetchone():
                        continue  # Another reader recovered or completed this turn.
                    return
                if exhausted:
                    return
                phase = "sending"
                state = receipt(source, sid, rid, target, status)
                if state == "failed":  # Once attempted, delivery cannot be retried safely.
                    state = "unconfirmed"
                break
        except Exception:
            state = "unconfirmed"
        db.execute("UPDATE notifications SET state=? WHERE id=? AND state=?", (state, rid, phase))
