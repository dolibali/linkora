"""Amend a desktop turn without opening its window or taking over its writer."""
import time
from uuid import uuid4

from core.errors import LaunchIssue
from ..common.app_server import find_reply
from ..common.steering import queue_hint


def available(result):
    return result.get("delivery") == "not_sent" and result.get("reason") in (
        "steer_owner_unavailable", "shared_transport_unavailable")


def unfinished(rows):
    # Another stdio reader reports the desktop's live turn as interrupted,
    # without a completion timestamp. This alone does not prove delivery.
    if rows and (rows[0]["status"] == "inProgress" or
                 rows[0]["status"] == "interrupted" and rows[0].get("completedAt") is None):
        return rows[0]


def queue(client, sid):
    return client.rpc("thread/queue/list", threadId=sid, limit=64)


def matches(row, message):
    return [part.get("text") for part in row["input"]] == [message]


def press(client, sid, turn, title, message, item):
    from adapters.gui import desktop_operation, helper, run_control
    with desktop_operation():
        # Build before the final state check. A first build may outlive the turn.
        helper()
        threads = client.rpc("thread/list", searchTerm=title, archived=False, limit=8)
        if threads.get("nextCursor") or [r["id"] for r in threads["data"] if r.get("name") == title] != [sid]:
            return False
        page = queue(client, sid)
        if (page.get("nextCursor") or [r for r in page["data"] if matches(r, message)] != [item]
                or (unfinished(client.turns(sid)["data"]) or {}).get("id") != turn):
            return False
        run_control({"agent": "codex", "operation": "steer", "title": title, "draft": message})
        return True


def verify(client, sid, turn, title, message, item, direct):
    # Never treat an AX return code or a disappearing queue row as an ack.
    pressed = False
    if title:
        try:
            pressed = press(client, sid, turn, title, message, item)
        except LaunchIssue as exc:
            pressed = str(exc) not in {"target_not_visible", "wrong_desktop", "gui_busy", "gui_build_failed"}
        except Exception:
            # The helper may have exited after pressing. Only observe from here.
            pressed = True

    def ours(item_row):
        return item_row["type"] == "userMessage" and item_row.get("clientId") == item["clientUserMessageId"]

    for delay in (0, .15, .4, .7):
        if delay:
            time.sleep(delay)
        page = queue(client, sid)
        present = any(r["id"] == item["id"] for r in page["data"])
        if present:
            if not pressed:
                break
            continue
        batch = client.rpc("thread/items/list", threadId=sid, turnId=turn, limit=12, sortDirection="desc")
        if any(e["turnId"] == turn and ours(e["item"]) for e in batch["data"]):
            return {"status": "accepted" if direct else "running", "delivery": "accepted", "turn": turn}
    if present:
        return {"status": "queued", "delivery": "native_queue",
                "action": "Waiting in Codex. No separate callback. Do not resend."}
    # The desktop may have started the queued input after the original turn ended.
    for row in client.turns(sid, 2, "summary")["data"]:
        if row["id"] == turn:
            break
        if any(ours(i) for i in row["items"]):
            return {"status": "accepted", "delivery": "next_turn", "turn": row["id"],
                    "action": "Started separately in Codex. No separate callback. Do not resend."}
    return uncertain()


def uncertain():
    return {"status": "unknown", "delivery": "unconfirmed", "reason": "steer_unconfirmed",
            "action": "Check the original turn and queue. Do not resend."}


def amend(factory, sid, parent, message, unavailable):
    attempted = False
    try:
        with factory(experimental=True) as client:
            thread = client.check_thread(sid)
            direct = parent.startswith("turn:")
            # Probe the optional API before touching the queue.
            before = queue(client, sid)
            title = thread.get("name")
            if before.get("nextCursor") or any(matches(r, message) for r in before["data"]):
                title = None
            head = unfinished(client.turns(sid, 1, "notLoaded" if direct else "summary")["data"])
            if not head:
                return queue_hint("turn_not_active")
            turn = head["id"]
            verified = parent == "turn:" + turn if direct else find_reply(head, f"[linkora:{parent}]")
            if not verified:
                return queue_hint("turn_not_verified")
            # Explicit queue/add bypasses both composer settings. Codex does NOT
            # deduplicate client IDs. The outbox owns retries, never repeat this RPC.
            token = str(uuid4())
            attempted = True
            item = client.rpc("thread/queue/add", threadId=sid, clientUserMessageId=token,
                              input=[{"type": "text", "text": message, "text_elements": []}])["queuedSubmission"]
            if not item.get("id") or item.get("clientUserMessageId") != token or not matches(item, message):
                return uncertain()
            return verify(client, sid, turn, title, message, item, direct)
    except Exception:
        return uncertain() if attempted else unavailable
