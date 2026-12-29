"""Immutable local releases for MCP workers. No polling or network access."""
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import select
import shutil
import subprocess
import sys
import tempfile

from core.language import CONFIG

ROOT = Path(__file__).resolve().parents[1]
CACHE = ROOT / ".state" / "runtime"
GIT = ROOT / ".git"
if GIT.is_file():  # Linked worktree.
    GIT = ROOT / GIT.read_text().strip().removeprefix("gitdir: ")


def revision():
    # A normal pull updates the HEAD reflog, including same-version fixes.
    def stamp(path):
        try:
            stat = path.stat()
            return stat.st_ino, stat.st_mtime_ns, stat.st_size
        except FileNotFoundError:
            return None
    try:
        config = stamp(CONFIG)
    except OSError:
        config = None
    return (stamp(ROOT / "core/__init__.py"), stamp(GIT / "logs/HEAD")), config


def sources():
    # Capture the last working tree even when the client has only listed tools.
    files = {"linkora": (ROOT / "linkora").read_bytes()}
    for folder in ("adapters", "core", "mcp", "platforms"):
        for path in sorted((ROOT / folder).rglob("*")):
            if path.suffix in (".py", ".js", ".swift", ".pl") and not path.is_symlink() and path.is_file():
                files[str(path.relative_to(ROOT))] = path.read_bytes()
    return files


def prune(keep):
    # Every running worker and detached job holds a shared lease on its copy.
    for path in CACHE.iterdir():
        if path == keep or path.is_symlink() or not re.fullmatch("[0-9a-f]{64}", path.name):
            continue
        try:
            with (path / "linkora").open("rb") as f:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                shutil.rmtree(path)
        except OSError:
            continue


def spawn(files, allowed, caller):
    digest = hashlib.sha256()
    for name, data in files.items():
        digest.update(name.encode() + b"\0" + hashlib.sha256(data).digest())
    path = CACHE / digest.hexdigest()
    CACHE.mkdir(parents=True, exist_ok=True, mode=0o700)
    # The worker inherits the lock before another client can prune this copy.
    with (CACHE / ".publish").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if not path.exists():
            with tempfile.TemporaryDirectory(dir=CACHE) as tmp:
                for name, data in files.items():
                    dest = Path(tmp) / name
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    dest.write_bytes(data)
                os.rename(tmp, path)
        with (path / "linkora").open("rb") as lease:
            fcntl.flock(lease, fcntl.LOCK_SH)
            proc = subprocess.Popen([sys.executable, "-IB", str(path / "linkora"), "_pinned",
                                     str(lease.fileno()), "_worker", json.dumps([allowed, caller])],
                                    cwd=path, pass_fds=(lease.fileno(),), stdin=subprocess.PIPE,
                                    stdout=subprocess.PIPE, text=True, encoding="utf-8")
        prune(path)
    try:
        if not select.select([proc.stdout], [], [], 5)[0]:
            raise TimeoutError("worker_start_timeout")
        ready = json.loads(proc.stdout.readline())
        if (not isinstance(ready, dict) or ready.get("protocol") != (2 if caller == "@shared" else 1)
                or not isinstance(ready.get("version"), str) or not isinstance(ready.get("instructions"), str)
                or not isinstance(ready.get("tools"), list) or not ready["tools"]
                or not all(isinstance(t, dict) and isinstance(t.get("name"), str)
                           and isinstance(t.get("inputSchema"), dict) for t in ready["tools"])
                or proc.poll() is not None):
            raise ValueError("worker_incompatible")
        return proc, ready
    except Exception:
        proc.kill()
        proc.wait()
        proc.stdin.close()
        proc.stdout.close()
        raise
