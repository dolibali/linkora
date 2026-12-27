"""Local rendezvous. No TCP port, client config edits or resident installer."""
import fcntl
import hashlib
import json
import os
from pathlib import Path
import select
import socket
import stat
import subprocess
import sys
import threading

from adapters import destinations
from mcp.runtime import ROOT


def endpoint():
    # Use a short path also for deep worktrees and clients with different TMPDIRs.
    directory = Path("/tmp") / f"linkora-{os.getuid()}"
    directory.mkdir(mode=0o700, exist_ok=True)
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise PermissionError("private_socket_directory_required")
    overrides = {k: v for k, v in os.environ.items() if k.startswith("LINKORA_")}
    home = Path.home()
    identity = [str(ROOT), sys.executable, str(home), os.getenv("CODEX_HOME") or str(home / ".codex"), overrides]
    digest = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()[:32]
    return str(directory / ("v2-" + digest))


def connect():
    path = endpoint()
    # The launcher binds before spawning. Concurrent starts join the same backlog.
    conn = socket.socket(socket.AF_UNIX)
    try:
        conn.settimeout(6)
        with open(Path(path).parent / ".lock", "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                conn.connect(path)
            except (FileNotFoundError, ConnectionRefusedError):
                Path(path).unlink(missing_ok=True)
                with socket.socket(socket.AF_UNIX) as listener:
                    listener.bind(path)
                    listener.listen(64)
                    subprocess.Popen([sys.executable, "-IB", str(ROOT / "linkora"), "_hub", str(listener.fileno())],
                                     pass_fds=(listener.fileno(),), start_new_session=True, cwd=ROOT,
                                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                conn.connect(path)
        if conn.recv(1) != b"+":
            raise ConnectionError("hub_not_ready")
        return conn
    except BaseException:
        conn.close()
        raise


def serve(allowed, caller):
    # Keep stdin/stdout in the client process, including during a hub restart.
    relay = ROOT / "mcp" / "relay.pl"
    if relay.is_file() and os.access("/usr/bin/perl", os.X_OK):
        try:
            with connect() as conn:
                conn.setblocking(True)
                conn.set_inheritable(True)
                hello = json.dumps([allowed, caller, os.urandom(8).hex()])
                argv = ["linkora-stdio", "-w", str(relay), str(conn.fileno()), str(int(conn.family)),
                        str(int(conn.type)), hello, sys.executable, "-IB", str(ROOT / "linkora"), "_ensure"]
                os.execve("/usr/bin/perl", argv, {k: v for k, v in os.environ.items() if not k.startswith("PERL")})
        except OSError:
            pass  # No client input consumed yet.
    from mcp.server import Engine, session
    session(Engine(), allowed, caller, sys.stdin, sys.stdout)


def attach(conn, engine, done):
    from mcp.server import session
    try:
        with conn, conn.makefile("r", encoding="utf-8", newline="\n") as source, \
                conn.makefile("w", encoding="utf-8") as sink:
            conn.settimeout(6)
            conn.sendall(b"+")
            hello = source.readline(4096)
            if not hello:
                return
            targets, caller, key = json.loads(hello)
            allowed = destinations(targets)
            if caller is not None:
                caller, = destinations([caller])
            conn.setblocking(True)
            session(engine, allowed, caller, source, sink, key)
    except (OSError, ValueError, TypeError):
        pass  # A broken connection must not tear down other clients.
    finally:
        done.send(b".")


def run(fd):
    from mcp.server import Engine
    engine = Engine()
    with socket.socket(fileno=fd) as listener:
        path = endpoint()
        if listener.getsockname() != path:
            raise ValueError("invalid_hub_socket")
        events, done = socket.socketpair()
        clients = 0
        with events, done:
            while True:
                # No polling while connected. Allow a short grace for reconnects.
                ready = select.select([listener, events], [], [], None if clients else 3)[0]
                if not ready:
                    with open(Path(path).parent / ".lock", "a") as lock:
                        fcntl.flock(lock, fcntl.LOCK_EX)
                        if select.select([listener], [], [], 0)[0]:
                            continue
                        os.unlink(path)
                        return
                if events in ready:
                    clients -= len(events.recv(4096))
                if listener in ready:
                    conn, _ = listener.accept()
                    clients += 1
                    threading.Thread(target=attach, args=(conn, engine, done), daemon=True).start()
