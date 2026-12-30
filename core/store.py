"""Process-shared local request ledger. No message bodies."""
from contextlib import closing
import json
import sqlite3
import time

from adapters.registry import ledger
from core.paths import ROOT

STATE = ROOT / ".state"
QUEUE_TTL = 3600


def database():
    STATE.mkdir(mode=0o700, exist_ok=True)
    db = sqlite3.connect(STATE / "requests.db", isolation_level=None)
    db.row_factory = sqlite3.Row
    db.execute("""CREATE TABLE IF NOT EXISTS tickets (
        id TEXT PRIMARY KEY, agent TEXT, sid TEXT, digest TEXT, cursor TEXT,
        state TEXT, created INTEGER DEFAULT (unixepoch()), sender TEXT)""")
    # Older workers name their columns explicitly and can finish in place.
    if not db.execute("SELECT 1 FROM pragma_table_info('tickets') WHERE name='sender'").fetchone():
        with db:
            db.execute("BEGIN IMMEDIATE")
            if not db.execute("SELECT 1 FROM pragma_table_info('tickets') WHERE name='sender'").fetchone():
                db.execute("ALTER TABLE tickets ADD COLUMN sender TEXT")
    db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS one_active ON tickets(agent, sid)
                  WHERE state IN ('pending','running','unknown')""")
    db.execute("""CREATE INDEX IF NOT EXISTS session_tickets ON tickets(agent, sid, state)""")
    db.execute("""CREATE TABLE IF NOT EXISTS notifications (
        id TEXT PRIMARY KEY, origin TEXT NOT NULL, state TEXT NOT NULL, expires INTEGER NOT NULL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS notification_reads (
        token INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT NOT NULL, expires INTEGER NOT NULL)""")
    return db


def reserve(db, agent, sid, rid, digest, cur, *, queued=False, sender=None):
    try:
        if queued:
            if not db.execute("UPDATE tickets SET state='pending',cursor=? WHERE id=? AND state='queued' "
                              "AND created>unixepoch()-?", (json.dumps(cur), rid, QUEUE_TTL)).rowcount:
                raise ValueError("queue_cancelled")
            return
        db.execute("INSERT INTO tickets(id,agent,sid,digest,cursor,state,sender) VALUES(?,?,?,?,?,'pending',?)",
                   (rid, ledger(agent), sid, digest, json.dumps(cur), sender))
    except sqlite3.IntegrityError:
        raise ValueError("request_or_session_busy") from None


def notification(db, request_id):
    row = db.execute("SELECT state,expires FROM notifications WHERE id=?", (request_id,)).fetchone()
    if not row:
        return {}
    stale = row["state"] in ("watching", "sending") and time.time() > row["expires"] + 60
    return {"notification": "unconfirmed" if stale else row["state"]}


def pending(agent, sid=None):
    with closing(database()) as db:
        return [dict(row) for row in db.execute(
            "SELECT id AS request_id, sid, state FROM tickets WHERE agent=? AND (? IS NULL OR sid=?) "
            "AND state IN ('starting','needs_ui','queued','pending','running','unknown') ORDER BY created DESC LIMIT 12",
            (ledger(agent), sid, sid))]


def abandon(agent, request_id):
    with closing(database()) as db:
        n = db.execute("UPDATE tickets SET state='abandoned' WHERE agent=? AND id=? "
                       "AND state IN ('starting','needs_ui','queued','pending','running','unknown')", (ledger(agent), request_id)).rowcount
        if n:
            db.execute("UPDATE notifications SET state='cancelled' WHERE id=? AND state='watching'", (request_id,))
        return {"released": bool(n)}
