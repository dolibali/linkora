"""Stable MCP stdio endpoint. Swap only fully initialized execution workers."""
import itertools
import json
import sys
import threading

from core import __version__
from mcp import runtime
from mcp.tools import instructions, tools

VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")


def serve(allowed, caller=None):
    lock = threading.Condition()
    active = {}
    tokens = itertools.count()
    current = None
    stamp = runtime.revision()
    files = runtime.sources()
    catalog = dict(version=__version__, tools=tools(allowed), instructions=instructions(allowed))
    initialized = False
    warning = None

    def write(output):
        with lock:
            print(json.dumps({"jsonrpc": "2.0", **output}, ensure_ascii=False, separators=(",", ":")), flush=True)

    def answer(i, value=None, code=None):
        if code:
            write({"id": i, "error": {"code": code, "message": value}})
        else:
            write({"id": i, "result": value})

    def retire(proc):
        if proc and not any(owner is proc for owner, _, _ in active.values()):
            try:
                proc.stdin.close()
            except OSError:
                pass

    def finish(proc, token, data, error):
        with lock:
            if token not in active or active[token][0] is not proc:
                return
            _, i, notice = active.pop(token)
            lock.notify_all()
            if proc is not current:
                retire(proc)
            if i is None:  # Cancellation discards the result, never repeats a write.
                return
            if notice:
                data["update_warning"] = notice
            answer(i, {"content": [{"type": "text", "text": json.dumps(
                data, ensure_ascii=False, separators=(",", ":"))}], "isError": error})

    def read(proc):
        try:
            with proc.stdout:
                for line in proc.stdout:
                    finish(proc, *json.loads(line))
        finally:
            with lock:
                for token in list(active):
                    finish(proc, token, {"error": "worker_exited", "delivery": "unknown",
                                         "action": "Check the original request. Do not resend."}, True)
                retire(proc)
            proc.wait()

    def start(snapshot):
        proc, ready = runtime.spawn(snapshot, allowed, caller)
        threading.Thread(target=read, args=(proc,), daemon=True).start()
        return proc, ready

    def refresh(execute):
        nonlocal stamp, files, current, catalog, warning
        observed = runtime.revision()
        if observed != stamp and not (runtime.GIT / "index.lock").exists():
            try:
                candidate = runtime.sources()
                if runtime.revision() != observed or (runtime.GIT / "index.lock").exists():
                    return ensure_worker(execute)
                if candidate != files:
                    proc, ready = start(candidate)
                    with lock:
                        old, current = current, proc
                        # A running call may still need to start a queue or callback thread.
                        retire(old)
                    changed = catalog["tools"] != ready["tools"]
                    files, catalog = candidate, ready
                    if initialized and changed:
                        write({"method": "notifications/tools/list_changed"})
                warning = None
            except (OSError, ValueError, RuntimeError):
                warning = "Update unavailable. Using Linkora " + catalog["version"] + ". Check the local installation."
                print(warning, file=sys.stderr, flush=True)
            stamp = observed
        ensure_worker(execute)

    def ensure_worker(execute):
        nonlocal current, catalog
        if execute and (current is None or current.stdin.closed or current.poll() is not None):
            current, catalog = start(files)

    try:
        for line in sys.stdin:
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
                    for token, (proc, rid, notice) in active.items():
                        if rid == params.get("requestId"):
                            active[token] = proc, None, notice
                continue
            if i is None:
                continue
            if method in ("initialize", "tools/list", "tools/call"):
                try:
                    refresh(method == "tools/call")
                except (OSError, ValueError, RuntimeError):
                    answer(i, "Worker unavailable. No message sent.", -32603)
                    continue
            if method == "initialize":
                version = params.get("protocolVersion")
                answer(i, {"protocolVersion": version if version in VERSIONS else VERSIONS[0],
                           "capabilities": {"tools": {"listChanged": True}},
                           "serverInfo": {"name": "linkora", "version": catalog["version"]},
                           "instructions": catalog["instructions"]})
                initialized = True
            elif method == "ping":
                answer(i, {})
            elif method == "tools/list":
                answer(i, {"tools": catalog["tools"]})
            elif method == "tools/call":
                with lock:
                    if len(active) >= 4 or any(rid == i for _, rid, _ in active.values()):
                        answer(i, "Busy", -32000)
                        continue
                    token = next(tokens)
                    active[token] = current, i, warning
                    warning = None
                try:
                    print(json.dumps([token, params], separators=(",", ":")), file=current.stdin, flush=True)
                except (OSError, ValueError):
                    finish(current, token, {"error": "worker_write_failed", "delivery": "unknown",
                                            "action": "Check the original request. Do not resend."}, True)
            else:
                answer(i, "Method not found", -32601)
    finally:
        with lock:
            # Flush short piped requests on EOF without waiting for detached jobs.
            lock.wait_for(lambda: not active, timeout=1)
            retire(current)
