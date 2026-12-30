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
            code, config = observed
            previous_code, previous_config = self.stamp
            files = self.files if code == previous_code else runtime.sources()
            if runtime.revision() != observed or index.exists():
                return
            if files != self.files or config != previous_config:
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


def can_retry(params):
    # Never replay a possible write, including GUI actions, or start a second watcher.
    name, args = params.get("name"), params.get("arguments", {})
    return (name == "list_agents" or (name == "get_result" and not args.get("notify"))
            or (name == "list_sessions" and not args.get("wake")))


def interrupted(params, reason="connection_interrupted"):
    name, args = params.get("name"), params.get("arguments", {})
    data = {"error": reason, "delivery": "unknown"}
    if name == "get_result" and args.get("notify"):
        data.update(request_id=args.get("request_id"), notification="unconfirmed",
                    action="Read this ID with get_result. Do not resend.")
    if name in ("send_message", "create_session"):
        data.update(request_id=args.get("request_id", params.get("generated_id")), status="unknown",
                    action="Check get_result with this request_id. Do not resend.")
        if "question_id" in args:
            from core.questions import answer_id
            try:
                data["request_id"] = answer_id(args["question_id"])
            except ValueError:
                data.pop("request_id", None)
    return data


def session(engine, allowed, caller, source, sink, key=None):
    lock = threading.Condition()
    active = {}
    listed = None

    def write(output, tag=0):
        with lock:
            if sink.closed or (output is None and not key):
                return
            line = json.dumps({"jsonrpc": "2.0", **output}, ensure_ascii=False,
                              separators=(",", ":")) if output is not None else ""
            print(f"{tag}\t{line}" if key else line, file=sink, flush=True)

    def answer(i, value=None, code=None):
        if code:
            write({"id": i, "error": {"code": code, "message": value}}, tag)
        else:
            write({"id": i, "result": value}, tag)

    def tool_result(i, tag, data, error):
        write({"id": i, "result": {"content": [{"type": "text", "text": json.dumps(
            data, ensure_ascii=False, separators=(",", ":"))}], "isError": error}}, tag)

    def finish(future, notice, params):
        data, error = future.result()
        if error and data.get("error") in ("worker_exited", "worker_write_failed"):
            with lock:
                retry = active[future][0] is not None and can_retry(params)
            if retry:
                # One retry only. Keep the original cancellation and request ID.
                try:
                    _, replacement, _ = engine.request(allowed, caller, params)
                    data, error = replacement.result()
                except (OSError, ValueError, RuntimeError):
                    pass
            elif params.get("name") in ("create_session", "send_message"):
                data = interrupted(params, data["error"])
        engine.schedule()
        with lock:
            i, origin = active.pop(future)
            lock.notify_all()
            if i is None:  # Cancellation discards the result, never repeats a write.
                return
            if notice:
                data["update_warning"] = notice
            tool_result(i, origin, data, error)

    try:
        for line in source:
            tag = 0
            if key:
                if not line.endswith("\n"):
                    break  # The relay still owns the incomplete line.
                raw, line = line.split("\t", 1)
                tag = abs(int(raw))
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
                    for future, (rid, origin) in active.items():
                        if rid is not None and rid == params.get("requestId"):
                            active[future] = (None, origin)
                            write(None, origin)
                write(None, tag)
                continue
            if i is None:
                write(None, tag)
                continue
            if method == "tools/call":
                with lock:
                    if len(active) >= 4 or any(rid == i for rid, _ in active.values()):
                        answer(i, "Busy", -32000)
                        continue
                args = params.get("arguments", {})
                if not isinstance(args, dict):
                    answer(i, "Invalid params", -32602)
                    continue
                params.pop("generated_id", None)
                if key and params.get("name") == "send_message" and "request_id" not in args:
                    params["generated_id"] = f"{key}_{tag}"
                if key and raw.startswith("-") and not can_retry(params):
                    tool_result(i, tag, interrupted(params), True)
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
                    active[future] = (i, tag)
                threading.Thread(target=finish, args=(future, notice, params), daemon=True).start()
            else:
                answer(i, "Method not found", -32601)
    finally:
        with lock:
            lock.wait_for(lambda: not active, timeout=1)
