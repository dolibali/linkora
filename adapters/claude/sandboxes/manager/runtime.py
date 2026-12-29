"""Managed sandbox lifecycle. Claude Manager owns proxy checks, routing and account startup."""
import json
from pathlib import Path
import os
import subprocess
import time

from core.errors import LaunchIssue
from adapters.registry import manager_account
from platforms.apps import command, installation
from platforms.macos.process import ensure_app, launch_lock, running
from core.paths import CODE

MANUAL = "Open Claude Manager and check the selected account."
SELECT = "Set LINKORA_MANAGER_ACCOUNT to a unique account name or ID in the MCP environment."
DESKTOP = "Open the selected account's desktop from Claude Manager and select the Code session."


def problem(stage, detail):
    # Do not forward raw cm logs (proxy addresses, credentials and account details).
    msg = str(detail).casefold()
    for words, reason, action in [
        (("proxy", "代理", "socks"), "manager_proxy_error", "Check the account's proxy in Claude Manager."),
        (("login", "sign in", "登录", "认证"), "manager_login_required", MANUAL),
        (("permission", "权限"), "manager_permission_error", MANUAL),
        (("timeout", "timed out", "超时"), "manager_timeout", MANUAL),
        (("daemon", "后台服务"), "manager_daemon_error", MANUAL),
        (("guest.py", "未共享", "not shared"), "project_unavailable", "Check the shared Linkora folder."),
    ]:
        if any(w in msg for w in words):
            return LaunchIssue(stage, reason, action)
    return LaunchIssue(stage, "manager_command_failed", MANUAL)


class ManagerRuntime:
    account = None
    key = None
    launch_idle = None
    _binding = None

    @property
    def app(self):
        return installation("claude_manager")

    @property
    def cli(self):
        return command("cm", "LINKORA_CM", lambda: (Path(self.app.executable).with_name("cm"),
                       Path.home() / ".local/bin/cm"), prefer_bundle=True)

    def online(self):
        return running(str(Path(self.app.executable).with_name("cm-daemon")))

    def run(self, stage, args, *, payload=None, timeout=6):
        cm = self.cli
        try:
            res = subprocess.run([cm, *args], cwd=CODE, input=payload or "", text=True,
                                 errors="replace", capture_output=True, timeout=timeout)
        except FileNotFoundError:
            raise LaunchIssue(stage, "manager_cli_missing", "Check the cm shortcut.") from None
        except subprocess.TimeoutExpired:
            raise LaunchIssue(stage, "manager_timeout", MANUAL) from None
        except OSError:
            raise LaunchIssue(stage, "manager_unavailable", MANUAL) from None
        if res.returncode:
            raise problem(stage, res.stderr or res.stdout)
        return res.stdout

    def select(self, *, recovery=False):
        manager_account.set(None)
        raw = self.run("account", ["list", "--json"])
        try:
            rows = []
            for row in json.loads(raw):
                instance, status = row["instance"], row["status"]
                label = instance["name"]
                key = instance.get("id", label)
                kind = status["state"]["kind"]
                if not all(isinstance(v, str) and v.strip() and v.isprintable() for v in (label, key, kind)):
                    raise ValueError()
                rows.append((key, label, kind, status.get("lastError"), instance, status))
        except (TypeError, KeyError, ValueError):
            raise LaunchIssue("account", "manager_status_invalid", MANUAL) from None
        wanted = os.getenv("LINKORA_MANAGER_ACCOUNT")
        if self.key:
            matches = [r for r in rows if r[0] == self.key]
        elif wanted is not None:
            matches = [r for r in rows if wanted in r[:2]]
        else:
            matches = rows
        if len(matches) != 1 or matches[0][0].startswith("-"):
            raise LaunchIssue("account", "account_not_unique_or_missing", SELECT)
        self.key, self.account, kind, error, instance, status = matches[0]
        if recovery or self._binding is not None:
            setup = status.get("setup")
            if (kind != "running" or not isinstance(setup, dict) or setup.get("kind") != "done"
                    or error or status.get("pendingRestart") is not False):
                raise LaunchIssue("sandbox", "sandbox_not_ready", MANUAL)
            if status.get("proxyHealth") != "healthy" or not instance.get("proxyId"):
                raise LaunchIssue("sandbox", "manager_proxy_unhealthy",
                                  "Wait for the assigned proxy to be healthy. No message sent.")
            # Never expose the login or route in errors, receipts or MCP output.
            binding = (key, instance["proxyId"], status.get("since"), status.get("signedInAs"),
                       instance.get("updatedAt"))
            if not all(isinstance(x, str) and x.strip() for x in binding) or self._binding not in (None, binding):
                raise LaunchIssue("sandbox", "recovery_account_unconfirmed", MANUAL)
            self._binding = binding
        # Bind this operation (including child receipt workers) to a stable instance.
        manager_account.set((self.key, self.account))
        return kind, error, sum(r[2] != "stopped" for r in rows)

    def state(self, after_start=False):
        kind, error, _ = self.select()
        if kind in ("error", "failed") or (after_start and kind == "stopped" and error):
            raise problem("sandbox", error or kind)
        return kind

    def start_manager(self):
        app = self.app
        ensure_app("manager_app", app.path, app.binary)

    def ensure(self, launch=False):
        online = self.online()
        if not online:
            if not launch:
                raise LaunchIssue("account", "manager_not_running", MANUAL)
            self.start_manager()
            deadline = time.monotonic() + 8
            while not self.online():
                if time.monotonic() >= deadline:
                    raise LaunchIssue("account", "manager_daemon_error", MANUAL)
                time.sleep(0.25)
        kind = self.state()
        if kind == "running":
            return
        if not launch:
            raise LaunchIssue("account", "sandbox_not_running", MANUAL)
        with launch_lock("manager"):
            kind = self.state()
            if kind == "stopped":
                if online:
                    self.start_manager()
                self.run("sandbox", ["start", self.key], timeout=35)
                kind = self.state(after_start=True)
            end = time.monotonic() + 12
            while kind == "starting" and time.monotonic() < end:
                time.sleep(0.5)
                kind = self.state(after_start=True)
            if kind != "running":
                raise LaunchIssue("sandbox", "sandbox_not_ready", MANUAL)

    def unique_account(self, *, recovery=False):
        # The macOS desktop helper title alone cannot disambiguate two sandboxes.
        kind, _, active = self.select(recovery=recovery)
        if kind != "running" or active != 1:
            raise LaunchIssue("desktop_ui", "ambiguous_manager_account", MANUAL)

    def execute(self, command, payload, timeout):
        if not self.key:
            self.ensure()
        return self.run("guest", ["shell", "-T", self.key, "--", *command],
                        payload=payload, timeout=timeout)

    def open_desktop(self):
        from adapters.gui import wait_for_idle
        self.unique_account()
        self.launch_idle = wait_for_idle()
        self.start_manager()
        script = Path(__file__).with_name("desktop.js")
        try:
            code = subprocess.check_output(["/usr/bin/osascript", "-l", "JavaScript", str(script),
                                            "open", self.app.executable, self.account], text=True, stderr=subprocess.DEVNULL, timeout=9).strip()
        except (OSError, subprocess.SubprocessError):
            raise LaunchIssue("desktop", "manager_ui_unavailable", DESKTOP) from None
        if code != "requested":
            reason = code if code in {"accessibility_required", "manager_in_use",
                                     "desktop_button_disabled", "desktop_button_unavailable"} else "desktop_open_failed"
            raise LaunchIssue("desktop", reason, DESKTOP)
