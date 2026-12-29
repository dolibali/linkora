"""Codex desktop lifecycle and settings."""
from pathlib import Path
import threading
import time

from urllib.parse import urlencode, quote

from core.paths import LEASE
from core.errors import LaunchIssue
from platforms.apps import command, installation
from platforms.macos.process import ensure_app, open_app, running
from ..common.app_server import AppServer
from . import queued_steer


def desktop():
    return installation("codex")


def draft(message="", cwd=None):
    args = {}
    if cwd:
        args["path"] = cwd
    if message:
        args["prompt"] = message
    url = "codex://threads/new" + ("?" + urlencode(args, quote_via=quote) if args else "")
    open_app(desktop().path, url)
    return {"status": "open_requested", "delivery": "not_sent",
            "action": "Verify the new workspace in ChatGPT before sending."}


class Codex(AppServer):
    owned = False
    label = "Codex in ChatGPT Desktop"
    capabilities = ("history", "models", "effort", "worktree", "queue", "follow_up")
    start_prefix = "start:"
    owns_first_turn = True
    slots = threading.BoundedSemaphore(4)
    wire_limit = None
    rejected_before_send = frozenset()

    @staticmethod
    def cli():
        def bundled():
            resources = Path(desktop().path) / "Contents/Resources"
            return (resources / "codex-cli/CodexCLI.app/Contents/MacOS/codex", resources / "codex")
        return command("codex", "LINKORA_CODEX", bundled, prefer_bundle=True)

    @staticmethod
    def probe():
        try:
            return "running" if running(desktop().executable) else "stopped"
        except LaunchIssue as exc:
            return "not_installed" if str(exc) == "app_missing" else "unavailable"

    def sessions(self, *, history=True, wake=False, sid=None):
        rows = super().sessions(history=history, wake=wake, sid=sid)
        if sid and rows:
            from ..common.shared import active
            result = active(sid)
            ref = result.get("follow_up_to")
            if ref:
                rows[0]["follow_up_to"] = ref
            elif queued_steer.available(result):
                try:
                    head = queued_steer.unfinished(self.turns(sid)["data"])
                except (ValueError, OSError, EOFError):
                    return rows
                if head:
                    rows[0].update(follow_up_to="turn:" + head["id"], steering="queue_then_steer")
        return rows

    @classmethod
    def steer(cls, sid, parent, cursor, message):
        result = super().steer(sid, parent, cursor, message)
        if queued_steer.available(result):
            return queued_steer.amend(cls, sid, parent, message, result)
        return result

    def list_models(self):
        return {"models": self.models()}

    def start(self, ticket, stack, meta, marker, text, model, effort):
        from ..common.steering import listen
        app = desktop()
        cold = ensure_app("chatgpt", app.path, app.binary)
        meta.update(self.create(meta["cwd"], model, effort))
        sid = meta["sid"]
        control = stack.enter_context(listen(sid, marker))
        complete = ticket.arm(sid=sid)
        self.input_ready = ticket.finished
        turn = self.first_turn(sid, text)
        owner = stack.pop_all()

        def finish():
            status = "unknown"
            try:
                with owner:
                    status = self.finish(sid, turn, marker, control)
            except Exception:
                pass  # Keep an uncertain turn recoverable by request ID.
            finally:
                complete(turn, status)

        try:
            # Retiring MCP workers must retain the App Server until its turn ends.
            threading.Thread(target=finish, daemon=not LEASE, name="linkora-first-turn").start()
        except Exception:
            owner.close()
            raise
        link = f"codex://threads/{sid}"
        if cold:
            # Display the new thread only when we started the app. The first turn
            # is already in flight. A failed deep link must never resubmit it.
            try:
                open_app(app.path, link)
            except LaunchIssue:
                meta["display"] = "open_link_manually"
        return {"turn": turn, "status": "pending", "delivery": "accepted", "link": link,
                "steerable": control is not None}

    def configure(self, stack, sid, cursor, model, effort):
        from adapters.gui import configure, desktop_operation

        def matches():
            return (self.observed.get("id") == sid and
                    (model is None or model == self.observed.get("model")) and
                    (effort is None or effort == self.observed.get("reasoningEffort")))

        # prepare() has already read this exact thread. No desktop or AX required
        # to keep an existing setting, even if the caller specifies it explicitly.
        if matches():
            return "app_server"
        stack.enter_context(desktop_operation())
        via = configure("codex", self, sid, cursor, model, effort)
        # configure() re-read the UUID and last turn. Check persisted settings
        # as well: a desktop click alone cannot confirm the queued turn's model.
        if self.observed and not matches():
            raise LaunchIssue("settings", "codex_settings_mismatch", "Check the thread settings before sending.")
        return via

    origin_keys = ("threadId",)

    @classmethod
    def notification_origin(cls, meta, name, request_id):
        from uuid import UUID
        sid = meta["threadId"]
        if not isinstance(sid, str) or str(UUID(sid)) != sid:
            raise ValueError("notify_requires_codex_thread")
        with cls() as client:
            client.check_thread(sid)
        return sid

    def notification_ready(self, sid, wait):
        if not self.observed:
            self.observed = self.check_thread(sid)
        rows = self.turns(sid)["data"]
        if queued_steer.unfinished(rows):
            return False
        self.notice_cursor = rows[0]["id"] if rows else ""
        return True

    def notify(self, sid, notice):
        self.ack_only = True
        reply = self.exchange(sid, notice, self.notice_cursor, notice, 12)
        return "delivered" if reply.get("turn") else "queued"

    def prepare_answer(self, sid):
        self.observed = self.check_thread(sid)
        rows = self.turns(sid)["data"]
        if rows and rows[0]["status"] == "completed":
            return rows[0]["id"]

    def prepare(self, sid, *, idle_wait=0):
        self.observed = self.check_thread(sid)
        rows = self.turns(sid)["data"]
        if rows and rows[0]["status"] == "inProgress":
            deadline = time.monotonic() + idle_wait
            delay = .25
            while rows and rows[0]["status"] == "inProgress":
                left = deadline - time.monotonic()
                if left <= 0:
                    raise ValueError("busy")
                time.sleep(min(left, delay))
                delay = min(2, delay * 2)
                rows = self.turns(sid)["data"]
            self.observed = self.check_thread(sid)
        app = desktop()
        ensure_app("chatgpt", app.path, app.binary, f"codex://threads/{sid}")
        return rows[0]["id"] if rows else ""

    def select_owner(self, db, sid, steerable):
        # Desktop-owned threads keep their normal queue, permissions and tools.
        self.require_owner = steerable is True
        self.owned = steerable if steerable is not None else bool(db.execute(
            "SELECT 1 FROM tickets WHERE agent='codex' AND sid=? AND digest LIKE 'start:%' "
            "AND state='done' LIMIT 1", (sid,)).fetchone())

    def exchange(self, sid, marker, cursor, text, wait):
        if text and self.owned:
            from ..common.steering import queue_hint, start_turn
            data = start_turn(sid, marker, cursor, text, self.observed)
            if data.get("delivery") == "not_sent" and data.get("reason") in ("desktop_owns_thread", "steer_unavailable"):
                if self.require_owner:
                    return queue_hint(data["reason"])
            else:
                if not wait or data["status"] != "pending":
                    return data
                return {**super().exchange(sid, marker, cursor, None, wait), "steerable": True}
        result = super().exchange(sid, marker, cursor, text, wait)
        if text and not self.ack_only:
            result["steerable"] = False
        return result
