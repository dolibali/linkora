"""Resolve a validated bundle, without scanning disks, launching apps or requiring PyObjC."""
import json
import os
from pathlib import Path
import plistlib
import subprocess
from threading import Lock
import time
from typing import NamedTuple

from core.errors import LaunchIssue
from platforms.apps import Installation


class Bundle(NamedTuple):
    identifier: str
    executables: tuple
    names: tuple
    override: str


BUNDLES = {
    "codex": Bundle("com.openai.codex", ("ChatGPT", "Codex"), ("ChatGPT", "Codex"), "LINKORA_CODEX_APP"),
    "claude_desktop": Bundle("com.anthropic.claudefordesktop", ("Claude",), ("Claude",), "LINKORA_CLAUDE_APP"),
    "claude_manager": Bundle("dev.zoe.claude-manager", ("claude-manager",), ("Claude Manager",), "LINKORA_MANAGER_APP"),
}
_CACHE = {}
_LOCK = Lock()
_LAUNCH_SERVICES = """
ObjC.import("AppKit");
function run(args) {
    const urls = $.NSWorkspace.sharedWorkspace.URLsForApplicationsWithBundleIdentifier(args[0]);
    const paths = [];
    for (let i = 0; i < urls.count; i++) paths.push(ObjC.unwrap(urls.objectAtIndex(i).path));
    return JSON.stringify(paths);
}
"""


def running_bundles(spec):
    tails = tuple("/Contents/MacOS/" + exe for exe in spec.executables)
    try:
        raw = subprocess.check_output(["/bin/ps", "-axo", "comm="], text=True, errors="replace", timeout=3)
        return [Path(p).parents[2] for p in raw.splitlines() if p.startswith("/") and p.endswith(tails)]
    except (OSError, subprocess.SubprocessError):
        return []


def registered(spec):
    try:
        raw = subprocess.check_output(["/usr/bin/osascript", "-l", "JavaScript", "-e", _LAUNCH_SERVICES,
                                       spec.identifier], text=True, stderr=subprocess.DEVNULL, timeout=3)
        return [Path(p) for p in json.loads(raw) if isinstance(p, str) and p.startswith("/")]
    except (OSError, ValueError, TypeError, subprocess.SubprocessError):
        return []


def defaults(spec):
    return [root / (name + ".app") for root in (Path("/Applications"), Path.home() / "Applications")
            for name in spec.names]


def inspect(path, spec):
    if not path.is_absolute() or path.suffix != ".app" or path.is_symlink():
        return None
    try:
        with (path / "Contents/Info.plist").open("rb") as file:
            info = plistlib.load(file)
        if not isinstance(info, dict) or info.get("CFBundleIdentifier") != spec.identifier:
            return None
        name = info.get("CFBundleExecutable")
        if name not in spec.executables:
            return None
        exe = path / "Contents/MacOS" / name
        if not exe.is_file() or not os.access(exe, os.X_OK):
            return None
        return Installation(str(path), str(exe), spec.identifier, str(info.get("CFBundleShortVersionString", "")))
    except (OSError, ValueError, plistlib.InvalidFileException, TypeError, OverflowError):
        return None


def choose(spec, override):
    def valid(paths):
        return {app for path in paths if (app := inspect(path, spec))}

    if override:
        app = inspect(Path(override).expanduser(), spec)
        if app:
            return app
        raise LaunchIssue("desktop", "invalid_app_override", f"Check the absolute .app path in {spec.override}.")
    apps = valid(running_bundles(spec))
    if not apps:
        known = valid(registered(spec))
        standard = valid(defaults(spec))
        # Prefer the installed copy to a second registered download or mounted installer.
        apps = standard if len(known | standard) > 1 and len(standard) == 1 else known | standard
    if len(apps) > 1:
        raise LaunchIssue("desktop", "ambiguous_installation", f"Set {spec.override} to the intended .app path.")
    if not apps:
        raise LaunchIssue("desktop", "app_missing", f"Install the app or set {spec.override}.")
    return apps.pop()


def fingerprint(app):
    try:
        return tuple((s.st_ino, s.st_mtime_ns) for s in
                     (os.stat(app.executable), os.stat(Path(app.path) / "Contents/Info.plist")))
    except OSError:
        return None


def locate(target):
    spec = BUNDLES[target]
    override = os.environ.get(spec.override)
    with _LOCK:
        cached = _CACHE.get(target)
        if cached:
            prev, expiry, stamp, app = cached
            if (prev == override and time.monotonic() < expiry and stamp is not None
                    and stamp == fingerprint(app) and os.access(app.executable, os.X_OK)):
                return app
        app = choose(spec, override)
        _CACHE[target] = (override, time.monotonic() + 30, fingerprint(app), app)
        return app
