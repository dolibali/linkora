"""Codex app-server protocol shared by Codex clients."""
import json
from functools import cached_property
import os
from pathlib import Path
import select
import subprocess
import time

from core import __version__
from core.errors import LaunchIssue
from core.progress import progress
from . import questions


def unfinished(rows):
    # A separate reader can see a live desktop turn as interrupted without
    # a completion timestamp. This alone does not prove delivery.
    if rows and (rows[0]["status"] == "inProgress" or
                 rows[0]["status"] == "interrupted" and rows[0].get("completedAt") is None):
        return rows[0]


def user_wait(status):
    if isinstance(status, dict) and status.get("type") == "active":
        flags = status.get("activeFlags")
        if isinstance(flags, list):
            if "waitingOnApproval" in flags:
                return "waiting_for_approval"
            if "waitingOnUserInput" in flags:
                return "waiting_for_input"


def find_reply(row, marker):
    items = row["items"]
    if not any(i["type"] == "userMessage" and any(
        c.get("text", "").startswith(marker) for c in i["content"]
    ) for i in items):
        return None
    # A separate reader can observe a partially persisted desktop turn.
    # Only an explicit failure or a completed final answer is terminal.
    if row["status"] != "completed":
        failed = row["status"] == "failed" and row.get("error")
        return {"status": "failed" if failed else "running", "turn": row["id"]}
    answers = [i["text"] for i in items if i["type"] == "agentMessage"
               and i.get("phase") == "final_answer" and i.get("text")]
    item = questions.suggestion(items, answers[-1] if answers else "")
    if not answers and not item:
        return {"status": "running", "turn": row["id"]}
    data = {"status": "done", "turn": row["id"], "text": answers[-1] if answers else ""}
    if item:
        data.update(_choice=item, _checkpoint=row["id"])
    return data


class AppServer:
    pending = rollout = input_ready = None
    answer = staticmethod(questions.answer)

    @cached_property
    def bin(self):
        return self.cli()

    @staticmethod
    def cli():
        from platforms.apps import command
        return command("codex", "LINKORA_CODEX", lambda: ())

    def __init__(self, *, experimental=False):
        self.experimental = experimental
        self.seq = 0
        self.buf = bytearray()
        self.p = None
        self.early_completion = None
        self.options = None
        self.observed = {}
        self.ack_only = False
        self.report_progress = True
        self.waiting = None

    def __enter__(self):
        self.p = subprocess.Popen([self.bin, "app-server", "--stdio"], cwd=Path.home(),
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=subprocess.DEVNULL, bufsize=0)
        try:
            caps = {"capabilities": {"experimentalApi": True}} if self.experimental else {}
            self.rpc("initialize", clientInfo={"name": "linkora", "version": __version__}, **caps)
            self.p.stdin.write(b'{"method":"initialized","params":{}}' + b"\n")
        except BaseException:
            self.__exit__()
            raise
        return self

    def __exit__(self, *args):
        if self.pending:
            self.pending.close()
        if self.p:
            self.p.stdin.close()
            try:
                self.p.wait(timeout=1)
            except subprocess.TimeoutExpired:
                self.p.kill()
                self.p.wait()
            self.p.stdout.close()

    def rpc(self, method, *, _timeout=10, **params):
        self.seq += 1
        body = json.dumps({"method": method, "params": params, "id": self.seq})
        self.p.stdin.write(body.encode() + b"\n")
        end = time.monotonic() + _timeout
        while True:
            msg = self.read_event(end)
            if msg.get("method") == "thread/status/changed" and method == "thread/turns/list":
                event = msg.get("params")
                if isinstance(event, dict) and event.get("threadId") == params["threadId"]:
                    self.waiting = user_wait(event.get("status"))
            if method in ("turn/start", "turn/steer") and msg.get("method") == "turn/completed":
                self.early_completion = msg
            if msg.get("id") == self.seq and "method" not in msg:
                if "error" in msg:
                    if method == "thread/resume" and "active writer" in str(msg["error"].get("message", "")):
                        raise ValueError("desktop_owns_thread")
                    raise ValueError("codex_" + method + "_failed")
                return msg["result"]

    def read_event(self, end):
        while b"\n" not in self.buf:
            left = end - time.monotonic()
            if left <= 0 or not select.select([self.p.stdout], [], [], left)[0]:
                raise TimeoutError("codex_read_timeout")
            chunk = os.read(self.p.stdout.fileno(), 65536)
            if not chunk:
                raise EOFError("codex_closed")
            self.buf.extend(chunk)
        line, _, self.buf = self.buf.partition(b"\n")
        msg = json.loads(line)
        if self.pending and msg.get("method") == "serverRequest/resolved" and self.pending.item:
            p = msg["params"]
            if p.get("threadId") == self.pending.sid and p.get("requestId") == self.pending.rpc_id:
                self.pending.close()
        if "method" in msg and "id" in msg:
            if (self.pending and msg["method"] == "item/tool/requestUserInput"
                    and self.pending.open(msg)):
                if self.input_ready:
                    self.input_ready.set()
                return msg
            # Only the user may approve actions. This client has no approval UI.
            self.p.stdin.write((json.dumps({"id": msg["id"], "error": {
                "code": -32601, "message": "Interactive approval unavailable"}}) + "\n").encode())
        return msg

    def models(self):
        options, page = {}, {}
        while True:
            data = self.rpc("model/list", limit=100, **page)
            for m in data["data"]:
                if not m.get("hidden"):
                    options[m["model"]] = [r["reasoningEffort"] for r in m["supportedReasoningEfforts"]]
            if not data.get("nextCursor"):
                return options
            page = {"cursor": data["nextCursor"]}

    def validate_settings(self, model, effort):
        if model is None and effort is None:
            return
        self.options = self.models()
        if not any((model is None or model == name) and (effort is None or effort in levels)
                   for name, levels in self.options.items()):
            known = model in self.options
            choices = self.options[model] if known else list(self.options)
            raise LaunchIssue("settings", "unsupported_model_or_effort",
                              "Check list_models. Choose only an authorized equivalent.",
                              selection={"field": "effort" if known else "model", "options": choices[:12]})

    def create(self, cwd, model, effort):
        opts = {}
        if model:
            opts["model"] = model
        if effort:
            opts["config"] = {"model_reasoning_effort": effort}
        result = self.rpc("thread/start", cwd=cwd, **opts)
        thread = result["thread"]
        self.rollout = thread.get("path")
        if (not self.supports(thread) or result["cwd"] != cwd or thread.get("cwd") != cwd
                or model and result["model"] != model
                or effort and (result.get("reasoningEffort") != effort
                               or effort not in (self.options or {}).get(result["model"], ()))):
            raise LaunchIssue("settings", "codex_start_mismatch", "Check the directory and model settings.")
        return {"sid": thread["id"], "model": result["model"], "effort": result.get("reasoningEffort")}

    def first_turn(self, sid, text):
        result = self.rpc("turn/start", threadId=sid,
                          input=[{"type": "text", "text": text, "text_elements": []}])
        return result["turn"]["id"]

    @staticmethod
    def steer(sid, parent, cursor, message):
        from .steering import steer
        return steer(sid, parent, cursor, message)

    def finish(self, sid, turn, marker, control):
        end = time.monotonic() + 1800
        if control and self.p:
            self.pending = questions.Pending(sid, turn, marker, self.rollout, self.p.stdin)
        while time.monotonic() < end:
            if control and self.p and not self.early_completion and b"\n" not in self.buf:
                ready = select.select([self.p.stdout, control], [], [], max(0, end-time.monotonic()))[0]
                if not ready:
                    break
                if control in ready and self.p.stdout not in ready:
                    from .steering import accept
                    accept(control, self.rpc, sid, turn, self.pending)
                    continue
            event = self.early_completion or self.read_event(end)
            self.early_completion = None
            if event.get("method") != "turn/completed":
                continue
            params = event["params"]
            row = params["turn"]
            if params["threadId"] != sid or row["id"] != turn:
                continue
            if self.pending:
                self.pending.close()
            if row["status"] != "completed":
                return "failed"
            # Persist the turn cursor only when its user input and final answer match.
            return self.saved(sid, turn, marker)["status"]
        return "unknown"

    def sessions(self, *, history=True, wake=False, sid=None):
        rows = self.rpc("thread/list", limit=100, archived=False)["data"]
        return [{"id": j["id"], "name": j.get("name") or "(untitled)"}
                for j in rows if self.supports(j) and (not sid or j["id"] == sid)]

    @staticmethod
    def supports(j):
        return (not j.get("ephemeral") and j.get("threadSource") in (None, "user")
                and j.get("canAcceptDirectInput") is not False
                and j.get("source") in ("vscode", "cli", "appServer"))

    def turns(self, sid, limit=1, view="notLoaded", **kwargs):
        return self.rpc("thread/turns/list", threadId=sid, itemsView=view, limit=limit, **kwargs)

    def check_thread(self, sid):
        j = self.rpc("thread/read", threadId=sid, includeTurns=False)["thread"]
        if j["id"] != sid or not self.supports(j):
            raise ValueError("unsupported_thread")
        return j

    def saved(self, sid, turn, marker):
        # Re-open just the completed turn even after many unrelated messages.
        page, items = {}, []
        while True:
            batch = self.rpc("thread/items/list", threadId=sid, turnId=turn,
                             limit=64, **page)
            for entry in batch["data"]:
                item = entry["item"]
                if entry["turnId"] == turn and item["type"] in ("userMessage", "agentMessage"):
                    items.append(item)
            if not batch.get("nextCursor"):
                break
            page = {"cursor": batch["nextCursor"]}
        match = find_reply({"id": turn, "items": items, "status": "completed"}, marker)
        if match and "_choice" in match:
            try:
                head = self.turns(sid)["data"]
            except (OSError, EOFError, ValueError, KeyError):
                head = []
            if not head or head[0]["id"] != turn or head[0]["status"] != "completed":
                match.pop("_choice")
                match.pop("_checkpoint")
        return match or {"status": "unknown", "reason": "turn_unavailable"}

    def latest_activity(self, sid, turn):
        # Summaries omit tool events. Read only the newest item, once on
        # return, never on every head check. Optional data cannot fail a send.
        try:
            page = self.rpc("thread/items/list", threadId=sid, turnId=turn,
                            limit=1, sortDirection="desc", _timeout=1)
            entry = page["data"][0]
            item = entry["item"]
            if entry["turnId"] != turn or item["type"] == "userMessage":
                return {}
            end = entry.get("completedAtMs") or item.get("completedAtMs")
            start = entry.get("startedAtMs") or item.get("startedAtMs")
            activity = None
            if item["type"] in ("commandExecution", "mcpToolCall", "dynamicToolCall",
                                "collabAgentToolCall", "fileChange"):
                if item.get("status") == "inProgress" and end is None:
                    activity = "executing_tool"
                elif item.get("status") in ("completed", "failed", "declined", "interrupted"):
                    activity = "tool_finished"
            return progress(activity, end or start)
        except (OSError, EOFError, ValueError, KeyError, IndexError, TypeError, AttributeError):
            return {}

    def exchange(self, sid, marker, cursor, text, wait):
        if isinstance(cursor, dict):
            return self.saved(sid, cursor["turn"], marker)
        if text is not None:
            # Never resume a second writer. An accepted queue item is not an answer.
            subprocess.run([self.bin, "queue", "--thread", sid, "--message", text],
                           cwd=Path.home(), stdin=subprocess.DEVNULL,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           timeout=12, check=True)
            if not wait:
                return {"status": "pending"}
        deadline = time.monotonic() + wait
        delay = 0.5
        last = None
        result = {"status": "pending"}
        self.waiting = None
        while True:
            head = self.turns(sid)["data"]
            key = (head[0]["id"], head[0]["status"]) if head else None
            # Once identified, an in-progress turn only needs the lightweight
            # head lookup. Re-read full items on a transition or partial save.
            active = unfinished(head)
            partial = result["status"] == "running" and key and not active
            if key and key[0] != cursor and (key != last or partial):
                if last and last[0] != key[0]:
                    self.waiting = None
                last = key
                page = {}
                for _ in range(4):
                    batch = self.turns(sid, 6, "summary", **page)
                    for row in batch["data"]:
                        if row["id"] == cursor:
                            break
                        match = find_reply(row, marker)
                        if match:
                            result = match
                            if match["status"] == "done":
                                match["_cursor"] = {"turn": row["id"]}
                                if row["id"] != key[0]:
                                    match.pop("_choice", None)
                                    match.pop("_checkpoint", None)
                            if self.ack_only or match["status"] != "running":
                                return match
                            break
                    else:
                        if batch.get("nextCursor"):
                            page = {"cursor": batch["nextCursor"]}
                            continue
                    break
            left = deadline - time.monotonic()
            matched = active and result["status"] == "running" and result["turn"] == active["id"]
            if matched and self.report_progress and not self.ack_only:
                try:
                    item = questions.contact(sid, marker, active["id"])
                except (OSError, ValueError):
                    item = None
                if item:
                    return {**result, "activity": "waiting_for_input", "_choice": item}
            if left <= 0:
                if self.report_progress and matched:
                    if self.waiting and active["status"] == "inProgress":
                        result["activity"] = self.waiting
                    else:
                        result.update(self.latest_activity(sid, active["id"]))
                return result
            time.sleep(min(delay, left))
            # Keep short calls responsive. Back off only after a verified long turn.
            delay = min(delay * 1.6, 5 if matched and wait - left >= 20 else 2.5)
