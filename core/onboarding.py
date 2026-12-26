"""Local diagnosis and copyable registration commands. Never send, start a desktop or change client config."""
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys

from adapters import ADAPTERS
from core.errors import LaunchIssue
from platforms.apps import installation

ENTRY = str(Path(__file__).resolve().parents[1] / "linkora")


def registration(cli):
    # Some clients include secrets in the JSON. Return only the registration flag.
    try:
        rows = json.loads(subprocess.check_output([cli, "mcp", "list", "--json"], text=True,
                                                  stderr=subprocess.DEVNULL, timeout=6))
        return any(row["name"] == "linkora" for row in rows)
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        return None


def diagnose(target):
    out = {}
    try:
        app = installation(target)
        out.update(path=app.path, version=app.version)
        cls = ADAPTERS[target]
        if target == "codex":
            cli = cls.cli()
            out.update(state=cls.probe(), cli=cli, registered=registration(cli))
            login = subprocess.run([cli, "login", "status"], capture_output=True, timeout=6)
            out["cli_login"] = "ok" if not login.returncode else "unconfirmed"
            with cls() as client:
                client.sessions()
                out["app_server"] = "ok"
        else:
            out["login"] = "unverified"
            with cls() as client:
                if target == "claude_manager":
                    runtime = client.runtime
                    if not runtime.online():
                        return {**out, "state": "manager_not_running"}
                    out.update(cli=runtime.cli, registered=registration(runtime.cli))
                    out.update(state=runtime.state(), account=runtime.account)
                    if out["state"] != "running":
                        return out
                out["desktop"] = "stopped" if client.call("desktop")["desktop_offline"] else "running"
                out["active_sessions"] = len(client.sessions())
    except LaunchIssue as exc:
        out.update(reason=str(exc), action=exc.action)
    except (ValueError, RuntimeError, OSError, subprocess.SubprocessError, EOFError):
        out.update(reason="probe_failed", action="Check the installed client and sign-in.")
    return out


def doctor(targets):
    results = {key: diagnose(key) for key in (targets or ADAPTERS)}
    if sys.platform == "darwin" and any("path" in row for row in results.values()):
        from adapters import gui
        try:
            subprocess.run(["/usr/bin/xcode-select", "-p"], capture_output=True, check=True, timeout=3)
            with gui.desktop_operation():
                key = "claude_manager" if "path" in results.get("claude_manager", {}) else "codex"
                results["local_gui"] = gui.run_control({"agent": key, "operation": "permissions"})
        except LaunchIssue as exc:
            results["local_gui"] = {"reason": str(exc), "action": exc.action}
        except (OSError, subprocess.SubprocessError):
            results["local_gui"] = {"reason": "developer_tools_unavailable"}
    return results


def setup(target=None):
    """Generate commands for this installation without overwriting an existing MCP."""
    from adapters.codex.desktop import Codex
    installation("codex")
    if not target:
        found = []
        for key in ("claude_desktop", "claude_manager"):
            try:
                installation(key)
                found.append(key)
            except LaunchIssue as exc:
                if str(exc) != "app_missing":
                    raise
        if len(found) != 1:
            raise LaunchIssue("setup", "select_target", "Specify claude_manager or claude_desktop.")
        target, = found
    installation(target)
    launcher = [sys.executable, "-IB", ENTRY, "serve"]
    env = {k: os.environ[k] for k in ("LINKORA_CODEX_APP", "LINKORA_CODEX") if os.getenv(k)}
    manager = target == "claude_manager"
    if manager:
        runtime = ADAPTERS[target]().runtime
        if not runtime.online():
            raise LaunchIssue("setup", "manager_not_running", "Open Manager to select an account.")
        runtime.select()
        env["LINKORA_MANAGER_ACCOUNT"] = runtime.key
    for k in (("LINKORA_MANAGER_APP", "LINKORA_CM") if manager else ("LINKORA_CLAUDE_APP",)):
        if os.getenv(k):
            env[k] = os.environ[k]
    flags = [part for key, value in env.items() for part in ("--env", f"{key}={value}")]
    codex = Codex.cli()
    lines = [shlex.join([codex, "mcp", "add", "linkora", *flags, "--", *launcher, target])]
    reverse = [*launcher, "codex", "--caller", target]
    if manager:
        lines.extend([shlex.join([runtime.cli, "mcp", "add", "linkora", *flags, "--", *reverse]),
                      shlex.join([runtime.cli, "mcp", "enable", "manual:linkora", "--account", runtime.key])])
    elif cli := shutil.which("claude"):
        lines.append(shlex.join([cli, "mcp", "add", "--scope", "user", *flags, "linkora", "--", *reverse]))
    else:
        lines.extend(["# Native Code MCP (JSON)", json.dumps({"mcpServers": {
            "linkora": {"command": reverse[0], "args": reverse[1:], "env": env}}}, ensure_ascii=False)])
    return "\n".join(lines)
