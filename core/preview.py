"""Local, non-sending CLI preview for manual desktop checks. Not an MCP tool."""
from adapters import ADAPTERS
from adapters.claude.desktop.runtime import draft as native_draft
from adapters.claude.sandboxes.manager import ClaudeManager
from adapters.codex.desktop import draft as codex_draft
from core.errors import LaunchIssue
from core.bridge import check_settings
from core.workspace import workspace

DRAFTS = {"codex", "claude_manager", "claude_desktop"}


def draft(agent, message="", cwd=None, worktree=False, base_branch=None, request_id=None,
          model=None, effort=None, verify=False):
    if not isinstance(message, str) or "\x00" in message or len(message.encode()) > 8192:
        raise ValueError("invalid_message_max_8192_bytes")
    preview = verify or model is not None or effort is not None
    if preview:
        if agent != "claude_manager" or not message.strip():
            raise ValueError("preview_requires_cc_draft_text")
        check_settings(model, effort)
        ClaudeManager.validate_settings(model, effort)
    if agent == "claude_desktop":
        if cwd is not None or worktree or base_branch is not None or request_id is not None:
            raise ValueError("unsupported_native_options")
        return native_draft(message)
    if agent not in ADAPTERS:
        raise ValueError("unsupported_draft_target")
    folder = workspace(cwd, worktree, base_branch, request_id)
    trust = bool(folder.get("worktree"))
    try:
        if agent == "codex":
            data = codex_draft(message, folder.get("cwd"))
        else:
            from adapters.gui import controls, desktop_operation, issue, wait_for_idle
            with desktop_operation(), ADAPTERS[agent]() as a:
                if preview or trust:
                    a.ready_for_gui()
                    if any(row.get("state") != "idle" for row in a.sessions()):
                        raise issue("gui_busy")
                idle = wait_for_idle()
                data = a.draft(message, folder.get("cwd"), folder.get("base_commit"))
                if preview or trust:
                    try:
                        via = controls(agent, draft=message, cwd=folder.get("cwd"), model=model,
                                       effort=effort, submit=False, trust_worktree=trust, idle=idle)
                    except LaunchIssue as error:
                        return {**folder, **error.result(), "draft_open_requested": True}
                    data = {"status": "verified", "delivery": "not_sent", "verified_by": via,
                            "model": model, "effort": effort}
    except LaunchIssue as error:
        data = error.result()
    except (RuntimeError, ValueError, OSError):
        data = LaunchIssue("draft", "draft_unconfirmed", "Inspect the chosen workspace.").result()
    return {**data, **folder}
