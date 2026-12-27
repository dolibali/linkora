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
    return str(directory / ("v1-" + digest))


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
    # Give the service the actual streams. The client's child only waits for EOF
    # on its private control socket; it never copies, parses or stores MCP traffic.
    if hasattr(socket, "send_fds") and os.access("/bin/cat", os.X_OK):
        try:
            conn = connect()
        except OSError:
            pass  # No descriptors or requests handed off yet.
        else:
            with conn:
                payload = json.dumps([allowed, caller]).encode() + b"\n"
                if socket.send_fds(conn, [payload], [0, 1]) != len(payload):
                    raise ConnectionError("incomplete_handoff")
                conn.setblocking(True)
                os.dup2(conn.fileno(), 0)
                os.execv("/bin/cat", ["linkora-stdio"])
    from mcp.server import Engine, session
    session(Engine(), allowed, caller, sys.stdin, sys.stdout)


def attach(conn, engine, done):
    from mcp.server import session
    with conn:
        fds = []
        try:
            conn.settimeout(6)
            conn.sendall(b"+")
            data, fds, _, _ = socket.recv_fds(conn, 4096, 2)
            if len(fds) != 2:
                return
            while not data.endswith(b"\n") and len(data) < 4096:
                more = conn.recv(4096)
                if not more:
                    return
                data += more
            targets, caller = json.loads(data)
            allowed = destinations(targets)
            if caller is not None:
                caller, = destinations([caller])
            with os.fdopen(fds.pop(0), encoding="utf-8") as source, \
                    os.fdopen(fds.pop(), "w", encoding="utf-8") as sink:
                session(engine, allowed, caller, source, sink)
        finally:
            for fd in fds:
                os.close(fd)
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
