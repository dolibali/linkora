"""Turn-bound choices. The ticket ledger stores IDs and digests, never the choices."""
from contextlib import closing
import hashlib
import json
import re


def choice(key, title, labels, *, blocking=False):
    """Only a single unambiguous, bounded choice. Never forward arbitrary tool fields."""
    if (not isinstance(key, str) or not key or len(key) > 256 or not isinstance(title, str)
            or not title.strip() or len(title) > 1000 or "\0" in title
            or not isinstance(labels, list) or not 2 <= len(labels) <= 10
            or not all(isinstance(s, str) and s.strip() and s.isprintable() and len(s) <= 256 for s in labels)
            or len({s.strip().casefold() for s in labels}) != len(labels)):
        return None
    return dict(key=key, question=title, options=labels, blocking=blocking)


def explicit(text):
    # Opt-in fallback for clients without a structured question tool. No prose heuristics.
    if not isinstance(text, str) or len(text) > 4096:
        return None
    text = text.strip()
    if text.startswith("```json\n") and text.count("```") == 2:
        text = text.removeprefix("```json\n").partition("\n```")[0]
    if not text.startswith("{"):
        return None
    try:
        obj = json.loads(text)
    except (ValueError, RecursionError):
        return None
    if isinstance(obj, dict) and set(obj) == {"type", "question", "options"} and obj["type"] == "question":
        return choice("explicit", obj["question"], obj["options"])


def question_id(agent, sid, rid, turn, item):
    ref = [agent, sid, rid, turn, item]
    kind = "b" if item["blocking"] else "n"
    return rid + "." + kind + hashlib.sha256(json.dumps(ref, sort_keys=True).encode()).hexdigest()[:24]


def answer_id(qid):
    if not isinstance(qid, str) or not re.fullmatch(r"[A-Za-z0-9_-]{6,48}\.[bn][0-9a-f]{24}", qid):
        raise ValueError("invalid_question_id")
    parent, token = qid.split(".")
    return parent if token.startswith("b") else "ans_" + token[1:]


def publish(db, agent, sid, data, offset, answering):
    item = data.pop("_choice", None)
    checkpoint = data.pop("_checkpoint", None)
    if not item or offset:
        return
    rid = data["request_id"]
    qid = question_id(agent, sid, rid, data["turn"], item)
    if not item["blocking"] and db.execute("SELECT 1 FROM tickets WHERE id=?", (answer_id(qid),)).fetchone():
        return
    data.update(question_id=qid, question=item["question"],
                options=item["options"], blocking=item["blocking"])
    if answering:
        data.update(_sid=sid, _checkpoint=checkpoint, _key=item["key"])


def existing(db, agent, sid, rid):
    from adapters.registry import ledger
    from core.store import notification
    row = db.execute("SELECT state FROM tickets WHERE id=? AND agent=? AND sid=?",
                     (rid, ledger(agent), sid)).fetchone()
    if row:
        return dict(status=row["state"], request_id=rid, replayed=True,
                    reason="already_answered" if row["state"] == "done" else "answer_recorded",
                    action="Read this request_id. Do not resend.", **notification(db, rid))


def respond(agent, question_id, answer, sid=None, wait=30, limit=2400, *, notify=False, _sender=None):
    from adapters.registry import ADAPTERS, ledger
    from core.bridge import request
    from core.store import database

    rid = answer_id(question_id)
    parent = question_id.split(".")[0]
    with closing(database()) as db:
        row = db.execute("SELECT sid,state FROM tickets WHERE id=? AND agent=?", (parent, ledger(agent))).fetchone()
        if not row or not row["sid"] or (sid is not None and row["sid"] != sid):
            raise ValueError("question_mismatch")
        sid = row["sid"]
        if rid != parent and (prior := existing(db, agent, sid, rid)):
            return prior
        if row["state"] not in ("pending", "running", "done"):
            raise ValueError("question_inactive")
    current = request(agent, request_id=parent, wait=0, limit=1, _answering=True)
    if current.get("question_id") != question_id or current["_sid"] != sid:
        if rid != parent:
            with closing(database()) as db:
                if prior := existing(db, agent, sid, rid):
                    return prior
        raise ValueError("question_inactive")
    if answer not in current["options"]:
        raise ValueError("answer_must_match_one_option")
    if current["blocking"]:
        if notify:
            raise ValueError("answer_inherits_callback")
        result = ADAPTERS[agent].answer(sid, parent, current["turn"], current["_key"], answer)
        if "notification" in current:
            result["notification"] = current["notification"]
        return result
    if current["status"] != "done" or current["_checkpoint"] is None:
        raise ValueError("question_inactive")
    # All callers of the same choice compete for the same atomic ticket. Never
    # queue an answer behind a newer turn, even if the writer becomes busy.
    try:
        result = request(agent, sid=sid, message="Selected option: " + answer, request_id=rid,
                         wait=wait, limit=limit, _expected=current["_checkpoint"], _sender=_sender)
    except ValueError:
        with closing(database()) as db:
            if prior := existing(db, agent, sid, rid):
                return prior
        raise
    if result["status"] == "rejected":
        result["action"] = "Cannot safely answer this choice. Leave it to the user."
    return result
