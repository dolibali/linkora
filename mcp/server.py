"""One shared execution worker per release, independent MCP sessions per client."""
from concurrent.futures import Future
import itertools
import json
import threading
import time

from core import __version__
from mcp import runtime
from mcp.tools import instructions, tools

VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
IDLE_SECONDS = 60


class Worker:
    """The worker only sees unique internal IDs. Never retry an ambiguous write."""

    def __init__(self, files, allowed):
        self.proc, self.ready = runtime.spawn(files, allowed, "@shared")
        self.lock = threading.Lock()
        self.pending = {}
        self.tokens = itertools.count()
        self.closed = False
        threading.Thread(target=self.read, daemon=True).start()

    def submit(self, allowed, caller, params):
        token = next(self.tokens)
        line = json.dumps([token, params, allowed, caller], separators=(",", ":"))
        result = Future()
        with self.lock:
            if self.closed:
                raise RuntimeError("worker_exited")
            self.pending[token] = result
            try:
                print(line, file=self.proc.stdin, flush=True)
            except (OSError, ValueError):
                self.pending.pop(token)
                result.set_result(({"error": "worker_write_failed", "delivery": "unknown",
                                    "action": "Check the original request. Do not resend."}, True))
        return result

    def read(self):
        try:
            with self.proc.stdout:
                for line in self.proc.stdout:
                    token, data, error = json.loads(line)
                    with self.lock:
                        result = self.pending.pop(token)
                    result.set_result((data, error))
        finally:
            self.close()
            for result in self.pending.values():
                result.set_result(({"error": "worker_exited", "delivery": "unknown",
                                    "action": "Check the original request. Do not resend."}, True))
            self.proc.wait()

    def close(self):
        # EOF drains non-daemon calls, including any turn already owned by Codex.
        with self.lock:
            self.closed = True
            try:
                self.proc.stdin.close()
            except OSError:
                pass


class Engine:
    def __init__(self):
        self.lock = threading.Lock()
        self.stamp = runtime.revision()
        self.files = runtime.sources()
        self.current = self.timer = self.warning = None
        self.local = True
        self.catalogs = {}

    def refresh(self, allowed):
        observed = runtime.revision()
        index = runtime.GIT / "index.lock"
        if observed == self.stamp or index.exists():
            return
        try:
            files = runtime.sources()
            if runtime.revision() != observed or index.exists():
                return
            if files != self.files:
                candidate = Worker(files, allowed)
                if self.current:
                    self.current.close()
                self.current, self.files = candidate, files
                self.local = False
                self.catalogs = {allowed: candidate.ready}
            self.warning = None
        except (OSError, ValueError, RuntimeError):
            self.warning = "Update unavailable. Using the previous Linkora release. Check the local installation."
        self.stamp = observed

    def idle(self):
        # One sleeper per burst, regardless of how many clients use the worker.
        while True:
            with self.lock:
                left = self.deadline - time.monotonic()
                if left <= 0:
                    self.timer = None
                    if self.current and not self.current.pending:
                        self.current.close()
                        self.current = None
                    return
            time.sleep(left)

    def schedule(self):
        with self.lock:
            if self.current and not self.current.pending:
                self.deadline = time.monotonic() + IDLE_SECONDS
                if self.timer is None:
                    self.timer = threading.Thread(target=self.idle, daemon=True)
                    self.timer.start()

    def request(self, allowed, caller, params):
        with self.lock:
            self.refresh(allowed)
            if self.current and (self.current.closed or self.current.proc.poll() is not None):
                self.current = None
            if self.local and allowed not in self.catalogs:
                self.catalogs[allowed] = dict(version=__version__, tools=tools(allowed),
                                              instructions=instructions(allowed))
            if not self.current and (params is not None or allowed not in self.catalogs):
                self.current = Worker(self.files, allowed)
                self.catalogs[allowed] = self.current.ready
            if allowed not in self.catalogs:
                # Another registration joined after a hot update.
                catalog, error = self.current.submit(allowed, caller, None).result(5)
                if error:
                    raise RuntimeError("catalog_unavailable")
                self.catalogs[allowed] = catalog
            future = notice = None
            if params is not None:
                future = self.current.submit(allowed, caller, params)
                notice, self.warning = self.warning, None
            return self.catalogs[allowed], future, notice


def session(engine, allowed, caller, source, sink):
    lock = threading.Condition()
    active = {}
    listed = None

    def write(output):
        with lock:
            if not sink.closed:
                print(json.dumps({"jsonrpc": "2.0", **output}, ensure_ascii=False, separators=(",", ":")),
                      file=sink, flush=True)

    def answer(i, value=None, code=None):
        if code:
            write({"id": i, "error": {"code": code, "message": value}})
        else:
            write({"id": i, "result": value})

    def finish(future, notice):
        data, error = future.result()
        engine.schedule()
        with lock:
            i = active.pop(future)
            lock.notify_all()
            if i is None:  # Cancellation discards the result, never repeats a write.
                return
            if notice:
                data["update_warning"] = notice
            answer(i, {"content": [{"type": "text", "text": json.dumps(
                data, ensure_ascii=False, separators=(",", ":"))}], "isError": error})

    try:
        for line in source:
            try:
                msg = json.loads(line)
            except ValueError:
                answer(None, "Parse error", -32700)
                continue
            if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
                answer(None, "Invalid request", -32600)
                continue
            i, method, params = msg.get("id"), msg.get("method"), msg.get("params", {})
            if not isinstance(params, dict) or (i is not None and type(i) not in (int, str)):
                answer(None, "Invalid params", -32602)
                continue
            if method == "notifications/cancelled":
                with lock:
                    for future, rid in active.items():
                        if rid == params.get("requestId"):
                            active[future] = None
                continue
            if i is None:
                continue
            if method == "tools/call":
                with lock:
                    if len(active) >= 4 or i in active.values():
                        answer(i, "Busy", -32000)
                        continue
            if method in ("initialize", "tools/list", "tools/call"):
                try:
                    catalog, future, notice = engine.request(allowed, caller, params if method == "tools/call" else None)
                except (OSError, ValueError, RuntimeError):
                    answer(i, "Worker unavailable. No message sent.", -32603)
                    continue
                if listed is not None and listed != catalog["tools"]:
                    write({"method": "notifications/tools/list_changed"})
                listed = catalog["tools"]
                if future is None:
                    engine.schedule()
            if method == "initialize":
                version = params.get("protocolVersion")
                answer(i, {"protocolVersion": version if version in VERSIONS else VERSIONS[0],
                           "capabilities": {"tools": {"listChanged": True}},
                           "serverInfo": {"name": "linkora", "version": catalog["version"]},
                           "instructions": catalog["instructions"]})
            elif method == "ping":
                answer(i, {})
            elif method == "tools/list":
                answer(i, {"tools": listed})
            elif method == "tools/call":
                with lock:
                    active[future] = i
                threading.Thread(target=finish, args=(future, notice), daemon=True).start()
            else:
                answer(i, "Method not found", -32601)
    finally:
        with lock:
            lock.wait_for(lambda: not active, timeout=1)
