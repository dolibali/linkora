"""Local desktop controls. A normal queue send never launches this helper."""
from contextlib import contextmanager
import hashlib
import json
import os
import re
from pathlib import Path
import subprocess
import tempfile

from core.paths import CODE
from core.errors import LaunchIssue
from platforms.apps import installation
from platforms.macos.process import ROOT, launch_lock

SOURCE = CODE / "platforms/macos/controls.swift"
SOURCES = (SOURCE, CODE / "adapters/claude/common/history.swift", CODE / "adapters/claude/common/settings.swift",
           CODE / "adapters/claude/sandboxes/manager/draft.swift",
           CODE / "adapters/codex/desktop/codexSettings.swift", CODE / "adapters/codex/desktop/codexSteer.swift")
CLAUDE = ("claude_manager", "claude_desktop")
ACTIONS = {
    "accessibility_required": "Allow Accessibility for the local integration in macOS.",
    "screen_access_required": "The managed desktop needs Screen Recording permission for local recognition.",
    "claude_usage_limit": "Wait for Claude usage to reset.",
    "folder_confirmation_required": "Review the folder confirmation in Claude Desktop.",
    "workspace_not_verified": "Check the selected folder. Keep the existing checkout.",
    "target_in_background": "Bring the target Claude desktop to the foreground first.",
    "history_row_not_visible": "Check the Claude session title or open that conversation manually. No message sent.",
    "sidebar_unavailable": "Show the Claude sidebar before retrying. No message sent.",
    "history_search_timeout": "Open the requested Claude conversation manually. No message sent.",
    "search_not_verified": "Check the Claude search dialog. No message sent.",
    "search_not_closed": "Close the Claude search dialog before retrying. No message sent.",
    "search_already_open": "Finish the current search in Claude first.",
    "history_ambiguous": "Multiple results in Claude. Open the intended conversation first.",
    "draft_marker_missing": "Cannot locate the draft in the composer. No message sent.",
    "draft_copy_unavailable": "Could not read the composer. Check clipboard sharing. No message sent.",
    "draft_text_mismatch": "The composer differs from the task. Check the unsent draft.",
    "clipboard_busy": "The clipboard is in use or cannot be saved safely. No message sent.",
    "target_not_visible": "Check that the intended desktop session is visible.",
    "viewer_not_open": "Open the selected account's desktop in Claude Manager.",
    "model_confirmation_unverified": "Check the model name and switch warning in Claude. No message sent.",
    "gui_busy": "Desktop or session still busy. No message sent.",
    "gui_interrupted": "Focus was interrupted repeatedly. Check the original window. No message sent.",
    "gui_build_failed": "Check Xcode Command Line Tools and macOS 14 or later.",
}


def issue(reason):
    return LaunchIssue("desktop_ui", reason, ACTIONS.get(reason, "Check the target window. No automatic retry."))


@contextmanager
def desktop_operation():
    try:
        with launch_lock("desktop_ui"):
            yield
    except LaunchIssue as exc:
        if str(exc) == "startup_busy":
            raise issue("gui_busy") from None
        raise


def helper():
    # Single stable path for macOS permissions. Called under the desktop lock.
    folder = ROOT / ".state"
    binary = folder / "linkora-controls"
    stamp = folder / "controls.version"
    digest = hashlib.sha256(b"".join(path.read_bytes() for path in SOURCES)).hexdigest()
    if binary.is_file() and stamp.is_file() and stamp.read_text() == digest:
        return binary
    try:
        with tempfile.TemporaryDirectory(dir=folder) as build:
            output = Path(build) / binary.name
            subprocess.run(["/usr/bin/swiftc", "-parse-as-library", *map(str, SOURCES), "-o", str(output)],
                           stdin=subprocess.DEVNULL, capture_output=True, timeout=60, check=True)
            os.replace(output, binary)
            stamp.write_text(digest)
    except (OSError, subprocess.SubprocessError):
        raise issue("gui_build_failed") from None
    return binary


def permissions(agent):
    keys = ("accessibility", "screen_capture") if agent == "claude_manager" else ("accessibility",)
    try:
        with desktop_operation():
            result = run_control({"agent": agent, "operation": "permissions"})
    except (LaunchIssue, OSError):
        result = {}
    return {key: result[key] if result.get(key) in ("granted", "denied") else "unknown" for key in keys}


def wait_for_idle(agent="claude_manager"):
    # The Claude deep link can bring the app forward before the controls run.
    return run_control({"agent": agent, "operation": "idle"})


def controls(agent, *, title=None, model=None, effort=None, draft=None, cwd=None, submit=False, trust_worktree=False,
             idle=None):
    if agent not in ("codex", *CLAUDE) or (draft and agent not in CLAUDE):
        raise issue("wrong_desktop")
    if submit and (not draft or agent not in CLAUDE or not draft.strip() or draft.lstrip().startswith("/")):
        raise issue("draft_not_verified")
    if trust_worktree and (agent != "claude_manager" or not cwd or title or draft is None):
        raise issue("wrong_desktop")
    if bool(title) == bool(draft or trust_worktree):
        raise issue("missing_desktop_target")
    payload = dict(agent=agent, title=title, model=model, effort=effort, draft=draft, cwd=cwd, submit=submit,
                   trustWorktree=trust_worktree, idle=idle)
    return run_control(payload)


def inspect_models(agent="claude_manager"):
    return run_control({"agent": agent, "operation": "models"})


def open_history(name, *, group=None, agent="claude_manager"):
    return run_control({"agent": agent, "operation": "restore", "title": name, "group": group})


def blocked(result, payload):
    """Bounded, non-executable menu feedback. No new MCP tool or remote click API."""
    reason = result["reason"]
    error = issue(reason)
    if reason == "screen_access_required" and payload.get("operation") == "restore":
        error.action = ("Inactive session. Screen Recording unavailable for history search. "
                        "Ask the user to open the original Code session, then retry send_message once "
                        "with the same sid and request_id if still unsent.")
        return error
    if reason not in {"option_not_unique_or_unavailable", "menu_not_verified",
                      "effort_menu_not_verified", "model_control_unavailable",
                      "model_confirmation_unverified", "setting_not_verified",
                      "model_not_verified", "effort_not_verified"}:
        return error
    field = result.get("field")
    if field not in ("model", "effort"):
        field = "effort" if "effort" in reason else "model" if "model" in reason else "settings"
    options = []
    candidates = result.get("options")
    if isinstance(candidates, list):
        for value in candidates[:12]:
            if not isinstance(value, str) or value in options:
                continue
            if field == "model" and re.fullmatch(
                    r"(?i)(?:[a-z]{2,15}[ -])?[a-z]{2,16}[ -]?[0-9]{1,2}(?:[.][0-9]{1,2})?(?:[ -][a-z]{2,12})?", value):
                options.append(value)
            if field == "effort" and value in ("low", "medium", "high", "extra", "max", "xhigh", "ultra", "persistent"):
                options.append(value)
    error.selection = {"field": field, "options": options}
    if payload.get(field) and isinstance(payload[field], str):
        error.selection["requested"] = payload[field][:48]
    if options:
        error.action = ("Choose only an authorized equivalent from options. Recheck the target and settings "
                        "before a new request. If uncertain, ask the user.")
    return error


def run_control(payload):
    if payload.get("operation") not in ("accessibility", "permissions"):
        payload["appPath"] = installation(payload["agent"]).path
    binary = helper()
    submit = payload.get("submit", False)
    try:
        p = subprocess.run([str(binary)], input=json.dumps(payload), text=True,
                           capture_output=True, check=True, timeout=48 if payload.get("operation") != "idle" else 8)
        result = json.loads(p.stdout)
        if payload.get("operation") == "permissions" and "accessibility" in result:
            return result
        if payload.get("operation") == "accessibility" and result.get("accessibility") in ("granted", "denied"):
            return result["accessibility"]
        if payload.get("operation") in ("idle", "resumeIdle", "resumeFocus") and isinstance(result.get("counts"), list) and result["counts"]:
            return result
        if payload.get("operation") == "models" and result.get("status") == "models":
            return {k: result[k] for k in ("models", "current", "current_efforts", "via")}
        if result.get("status") == ("submitted" if submit else "verified") and result.get("via") in ("ax", "vision"):
            return result["via"]
        if result.get("status") == "blocked" and str(result.get("reason", "")).isidentifier():
            raise blocked(result, payload)
    except (ValueError, KeyError, AttributeError, OSError, subprocess.SubprocessError):
        pass
    if submit:
        # A helper exit or timeout might have happened just after a single submit.
        raise RuntimeError("desktop_submit_unconfirmed")
    raise issue("desktop_settings_unconfirmed")


def configure(agent, client, sid, cursor, model, effort):
    managed = agent == "claude_manager"
    rows = client.sessions(history=True) if managed else client.sessions()
    matches = [r for r in rows if r["id"] == sid]
    if len(matches) != 1 or matches[0].get("state", "idle") != "idle":
        raise issue("session_not_idle")
    name = matches[0].get("name")
    if not name or name == "(untitled)" or sum((r.get("name") or "").casefold() == name.casefold() for r in rows) != 1:
        raise issue("ambiguous_session_title")
    if managed:
        if any(r["state"] not in ("idle", "inactive") for r in rows):
            raise issue("gui_busy")
        open_history(name, agent=agent)
        if client.call("prepare", sid=sid).get("cursor") != cursor:
            raise issue("session_changed")
    via = controls(agent, title=name, model=model, effort=effort)
    if client.prepare(sid) != cursor:
        raise issue("session_changed")
    return via
