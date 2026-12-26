"""MCP stdio transport. Destination routing and tool schemas live in mcp.tools."""
import json
import sys
import threading

from core import __version__
from core.errors import LaunchIssue
from adapters import tagged
from mcp.tools import dispatch, instructions, route, tools

VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")


def serve(allowed, caller=None):
    lock = threading.RLock()
    active = set()

    def answer(i, value=None, code=None):
        output = {"jsonrpc": "2.0", "id": i}
        if code:
            output["error"] = {"code": code, "message": value}
        else:
            output["result"] = value
        with lock:
            print(json.dumps(output, ensure_ascii=False, separators=(",", ":")), flush=True)

    def run(i, params):
        agent = None
        try:
            name, args = params["name"], params.get("arguments", {})
            agent = route(allowed, name, args)
            meta = params.get("_meta")
            origin = meta if isinstance(meta, dict) else {}
            data = dispatch(allowed, agent, name, args, origin=origin, caller=caller)
            error = isinstance(data, dict) and data.get("status") in (
                "failed", "no_text", "unknown", "rejected", "abandoned")
        except LaunchIssue as e:
            data, error = e.result(), True
        except (ValueError, RuntimeError) as e:
            data, error = {"error": str(e)[:160]}, True
        except Exception as e:
            data, error = {"error": type(e).__name__}, True
        if agent:
            data = tagged(agent, data)
        with lock:
            if i in active:
                active.remove(i)
                answer(i, {"content": [{"type": "text", "text": json.dumps(
                    data, ensure_ascii=False, separators=(",", ":"))}], "isError": error})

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
        if not isinstance(params, dict):
            answer(i, "Invalid params", -32602)
            continue
        if method == "notifications/cancelled":
            with lock:
                active.discard(params.get("requestId"))
            continue
        if i is None:
            continue
        if method == "initialize":
            version = params.get("protocolVersion")
            answer(i, {"protocolVersion": version if version in VERSIONS else VERSIONS[0],
                       "capabilities": {"tools": {}},
                       "serverInfo": {"name": "linkora", "version": __version__},
                       "instructions": instructions(allowed)})
        elif method == "ping":
            answer(i, {})
        elif method == "tools/list":
            answer(i, {"tools": tools(allowed)})
        elif method == "tools/call":
            with lock:
                if i in active or len(active) >= 4:
                    answer(i, "Busy", -32000)
                    continue
                active.add(i)
            threading.Thread(target=run, args=(i, params), daemon=True).start()
        else:
            answer(i, "Method not found", -32601)
