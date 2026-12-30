"""Claude Desktop Code operations. Transport and app lifecycle belong to the target."""
from contextlib import AbstractContextManager
import threading
import time

from core.errors import LaunchIssue
from platforms.macos.process import launch_lock
from .deeplink import code_link
from .transcript import draft_digests


class DesktopAdapter(AbstractContextManager):
    report_progress = True
    plain_first_turn = True
    isolated_draft = False
    can_trust_worktree = False
    workspace_error = ("workspace_unavailable", "Check the local folder and its base commit.")
    capabilities = ("history", "restore", "models_ui", "effort", "worktree", "wake", "queue", "follow_up")
    start_prefix = "auto:start:"
    slots = threading.BoundedSemaphore(1)
    wire_limit = 8192
    rejected_before_send = frozenset({"wrong_peer", "busy", "session_changed", "inbox_unavailable",
                                      "unexpected_socket", "session_not_active", "watch_unavailable"})

    origin_keys = ("claudecode/sessionId", "claudecode/toolUseId")

    @classmethod
    def notification_origin(cls, meta, name, request_id):
        with cls() as client:
            client.runtime.ensure()
            return client.call("origin", sid=meta.get("claudecode/sessionId"),
                               tool_id=meta.get("claudecode/toolUseId"), tool=name,
                               request_id=request_id)["sid"]

    def notification_ready(self, sid, wait):
        self.runtime.ensure()
        ready = self.call("notice_ready", sid=sid, wait=wait)
        identity = ready["identity"]
        if getattr(self, "notice_identity", identity) != identity:
            raise ValueError("session_changed")
        self.notice_identity = identity
        return ready["idle"]

    def notify(self, sid, notice):
        return self.call("notify", sid=sid, marker=notice, text=notice,
                         identity=self.notice_identity, wait=0)["status"]

    def list_models(self):
        from adapters.gui import desktop_operation, inspect_models
        with desktop_operation():
            self.runtime.unique_account()
            self.idle_sessions()
            menu = inspect_models(self.target)
            # Do not switch through every model just to enumerate its effort levels.
            current = menu["current"]
            models = {label: None for label in menu["models"]}
            match = [label for label in models if current == label or current.startswith(label + " ")]
            if len(match) == 1:
                models[match[0]] = menu["current_efforts"]
            return {"models": models, "current": current, "via": menu["via"]}

    def idle_sessions(self):
        from adapters.gui import issue
        rows = self.sessions()
        if any(r.get("state") != "idle" for r in rows):
            raise issue("gui_busy")
        return rows

    def start(self, ticket, stack, meta, marker, text, model, effort):
        from adapters.gui import controls, desktop_operation, wait_for_idle
        trust = self.can_trust_worktree and bool(meta.get("worktree"))
        with desktop_operation():
            self.ready_for_gui()
            idle = wait_for_idle(self.target)
            # A new composer may share the same Mac viewer as a background
            # peer. Check the title, exact draft and workspace before submit.
            rows = self.sessions()
            if any(r.get("state") != "idle" for r in rows) and not (
                    self.isolated_draft and idle.get("isolatedDraft") and all(r.get("state") in ("busy", "idle") for r in rows)):
                from adapters.gui import issue
                raise issue("gui_busy")
            self.draft(text, meta.get("cwd"), meta.get("base_commit"))
            meta.update(model=model, effort=effort)
            ticket.arm(cursor={"digest": draft_digests(text),
                               "cwd": meta.get("cwd"), "before": [r["id"] for r in rows]})
            try:
                meta["settings_checked_by"] = controls(self.target, draft=text, cwd=meta.get("cwd"),
                    model=model, effort=effort, submit=True, trust_worktree=trust, idle=idle)
            except LaunchIssue as exc:
                # The helper reports a block only before the single submission.
                ticket.attempted = False
                meta["draft_open_requested"] = True
                if str(exc) == "folder_confirmation_required":
                    exc.action = ("Workspace confirmation could not be verified. Do not open another draft. "
                                  "After manual submission, use get_result with this request_id and the new sid.")
                elif str(exc) in ("gui_busy", "gui_interrupted", "target_in_background", "window_occluded"):
                    exc.action = ("Unsent draft may be open. Ask the user to check it. After manual submission, "
                                  "use get_result with this request_id and the exact new sid. Do not resend.")
                raise
            except Exception:
                pass  # An uncertain submission is resolved by its marked first turn.
        return ticket.bind()

    def __exit__(self, *args):
        pass

    def ready(self, op, **args):
        self.runtime.ensure(launch=True)
        data = self.call(op, **args)
        if not data.get("desktop_offline"):
            return data
        with launch_lock(self.lock_name):
            opened = self.call("desktop").get("desktop_offline")
            if opened:
                if op == "prepare":
                    self.before_reopen(args["sid"])
                self.runtime.open_desktop()
            end = time.monotonic() + 15
            while time.monotonic() < end:
                time.sleep(1)
                data = self.call(op, **args)
                if not data.get("desktop_offline") and not data.get("inactive"):
                    return data
            if data.get("desktop_offline"):
                raise LaunchIssue("desktop", "desktop_not_ready", self.help)
            return {**data, "desktop_open_requested": opened}

    def configure(self, stack, sid, cursor, model, effort):
        from adapters.gui import configure, desktop_operation
        stack.enter_context(desktop_operation())
        self.runtime.unique_account()
        return configure(self.target, self, sid, cursor, model, effort)

    def sessions(self, *, wake=False, history=False, sid=None):
        if wake:
            self.ready("desktop")
        else:
            self.runtime.ensure()
        return self.call("sessions", history=history, sid=sid)["sessions"]

    def prepare_answer(self, sid):
        # A stale choice must never reopen a window or restore history.
        self.runtime.ensure()
        return self.call("prepare", sid=sid).get("cursor")

    def before_reopen(self, sid):
        """Managed desktops verify the guest before a cold launch."""

    def prepare(self, sid, *, idle_wait=0):
        info = self.ready("prepare", sid=sid, **({"wait": idle_wait} if idle_wait else {}))
        if not info.get("inactive"):
            return info["cursor"]
        # Recovery never types a prompt or sends by title. Only the exact UUID
        # becoming active again can unlock the existing inbox transport.
        from adapters.gui import desktop_operation
        with desktop_operation():
            self.runtime.unique_account()
            try:
                return self.restore_history(sid)
            except LaunchIssue as exc:
                if str(exc) != "viewer_not_open" or info.get("desktop_open_requested"):
                    raise
            # The guest is running, but the Mac viewer has no window. Open
            # it once, then recheck the UUID and idle state before navigation.
            with launch_lock(self.lock_name):
                self.before_reopen(sid)
                self.runtime.open_desktop()
            return self.restore_history(sid)

    def restore_history(self, sid):
        from adapters.gui import open_history
        try:
            candidate = self.call("restore_target", sid=sid)
        except ValueError as exc:
            raise LaunchIssue("session", str(exc), self.help) from None
        if "cursor" in candidate:
            return candidate["cursor"]
        if candidate.get("opened") != "desktop_cli":
            if not candidate.get("name"):
                raise LaunchIssue("session", "session_not_active", self.help)
            open_history(candidate["name"], group=candidate.get("group"), agent=self.target)
        found = self.call("await_active", sid=sid, wait=8)
        if "cursor" not in found:
            raise LaunchIssue("session", "restore_unconfirmed", self.help)
        return found["cursor"]

    def draft(self, message="", cwd=None, base_commit=None):
        url = code_link(message, window=True, cwd=cwd)
        self.ready("desktop")
        if cwd and not self.call("workspace", cwd=cwd, base_commit=base_commit).get("available"):
            raise LaunchIssue("workspace", *self.workspace_error)
        try:
            result = self.call("draft", url=url)
        except (ValueError, RuntimeError) as exc:
            if isinstance(exc, LaunchIssue):
                raise
            raise LaunchIssue("draft", "draft_open_unconfirmed", self.help) from None
        if result.get("desktop_offline"):
            raise LaunchIssue("desktop", "desktop_not_ready", self.help)
        return result

    @staticmethod
    def validate_settings(model, effort):
        if effort is not None and effort.lower() not in ("low", "medium", "high", "extra", "max"):
            raise ValueError("invalid_effort")
        if model is not None and not model.strip():
            raise ValueError("invalid_model")

    def bind(self, sid, cursor):
        self.runtime.ensure()
        return self.call("bind", sid=sid, **cursor)["cursor"]

    def ready_for_gui(self):
        self.ready("desktop")
        self.runtime.unique_account()

    def bind_submitted(self, cursor, wait=0):
        self.runtime.ensure()
        return self.call("submitted", **cursor, wait=min(6, wait))

    @staticmethod
    def message_cursor(cursor, digest):
        return [*cursor, {"peer": digest}]

    @staticmethod
    def can_recover(cursor):
        # Only these reads verify the original prompt at its saved transcript offset.
        return (isinstance(cursor, list) and len(cursor) == 4 and isinstance(cursor[3], dict)
                and "terminal" not in cursor[3] and bool(cursor[3].get("peer") or cursor[3].get("composer")))

    @staticmethod
    def with_follow_up(cursor, digest):
        if len(cursor) != 4 or not isinstance(cursor[3], dict):
            raise ValueError("unbound_turn")
        binding = cursor[3]
        return [*cursor[:3], {**binding, "follow": [*binding.get("follow", []), digest]}]

    @classmethod
    def steer(cls, sid, parent, cursor, message):
        with cls() as client:
            client.runtime.ensure()
            return client.call("steer", sid=sid, marker="", cursor=cursor, text=message, wait=2)

    def exchange(self, sid, marker, cursor, text, wait):
        if not text:
            self.runtime.ensure()
        result = self.call("ask" if text else "result", sid=sid, marker=marker,
                           cursor=cursor, text=text, wait=wait, report_progress=self.report_progress)
        if len(cursor) == 4 and isinstance(cursor[3], dict):
            if "peer" in cursor[3]:
                result["via"] = "inbox"
            elif "composer" in cursor[3]:
                result["via"] = "composer"
        return result
