"""On-demand Mac application launch. Never type into the focused window."""
from contextlib import contextmanager
from pathlib import Path
import subprocess
import time

from core.errors import LaunchIssue

ROOT = Path(__file__).resolve().parents[2]


@contextmanager
def launch_lock(name):
    import fcntl
    state = ROOT / ".state"
    state.mkdir(mode=0o700, exist_ok=True)
    with (state / (name + ".lock")).open("a") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise LaunchIssue("startup", "startup_busy", "Wait for the current launch.") from None
        yield


def running(exe):
    try:
        return exe in subprocess.check_output(
            ["/bin/ps", "-axo", "comm="], text=True, errors="replace", timeout=3).splitlines()
    except (OSError, subprocess.SubprocessError):
        raise LaunchIssue("desktop", "process_check_failed", "Check the app on this Mac.") from None


def open_app(app, url=None):
    if not Path(app).is_dir():
        raise LaunchIssue("desktop", "app_missing", "Check the installed application.")
    try:
        subprocess.run(["/usr/bin/open", "-g", "-a", app] + ([url] if url else []),
                       stdin=subprocess.DEVNULL, capture_output=True, check=True, timeout=7)
    except (OSError, subprocess.SubprocessError):
        raise LaunchIssue("desktop", "launch_failed", "Open the selected app manually.") from None


def ensure_app(name, app, executable, url=None):
    """Return True only to the caller that started the desktop."""
    exe = f"{app}/Contents/MacOS/{executable}"
    if running(exe):
        return False
    with launch_lock(name):
        if running(exe):
            return False
        open_app(app, url)
        end = time.monotonic() + 10
        while not running(exe):
            if time.monotonic() >= end:
                raise LaunchIssue("desktop", "launch_timeout", "Check the app and sign-in.")
            time.sleep(0.4)
        return True
