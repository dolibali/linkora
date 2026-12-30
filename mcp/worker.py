"""Version-local execution. EOF drains outstanding calls and owned Codex turns."""
import json
import sys
import threading

from adapters import ADAPTERS, tagged
from core import __version__
from core.paths import CODE
from core.errors import LaunchIssue
from mcp.tools import dispatch, instructions, route, tools


def call(allowed, caller, params):
    agent = None
    try:
        name, args = params["name"], params.get("arguments", {})
        agent = route(allowed, name, args)
        meta = params.get("_meta")
        origin = meta if isinstance(meta, dict) else {}
        data = dispatch(allowed, agent, name, args, origin=origin, caller=caller,
                        generated_id=params.get("generated_id"))
        error = data.get("status") in ("failed", "no_text", "unknown", "rejected", "abandoned")
    except LaunchIssue as e:
        data, error = e.result(), True
    except (ValueError, RuntimeError) as e:
        data, error = {"error": str(e)[:160]}, True
        if str(e) == "draft_identity_mismatch":
            data.update(retryable=False, action="First message or workspace differs. Stop and report the mismatch. Do not resend.")
        elif name == "get_result" and str(e).startswith(("notify_", "invalid_caller")) and args.get("notify"):
            data.update(request_id=args["request_id"], action="Use get_result without notify. Do not resend.")
    except Exception as e:
        data, error = {"error": type(e).__name__}, True
    return tagged(agent, data) if agent else data, error


def work(allowed, caller):
    # Exercise imports and schema creation without opening a client or sending a task.
    from core import bridge, completion, outbox, session
    from adapters import gui
    for source in CODE.rglob("*.py"):
        compile(source.read_bytes(), str(source), "exec")
    if not all(path.is_file() for path in gui.SOURCES):
        raise ValueError("missing_desktop_assets")
    shared = caller == "@shared"
    allowed = tuple(allowed)
    for target in (ADAPTERS if shared else allowed):
        ADAPTERS[target]

    def catalog(names):
        return dict(protocol=2 if shared else 1, version=__version__, tools=tools(names),
                    instructions=instructions(names))
    print(json.dumps(catalog(allowed)), flush=True)
    lock = threading.Lock()

    def run(token, params, names, origin):
        try:
            data, error = (catalog(names), False) if params is None else call(names, origin, params)
            response = json.dumps([token, data, error], ensure_ascii=False, separators=(",", ":"))
        except Exception:
            response = json.dumps([token, {"error": "result_unconfirmed"}, True])
        with lock:
            try:
                print(response, flush=True)
            except BrokenPipeError:
                pass  # The hub exited. Let other in-flight calls drain normally.

    running = []
    for line in sys.stdin:
        if shared:
            token, params, names, origin = json.loads(line)
        else:  # Existing launchers can still hot-load this worker.
            (token, params), names, origin = json.loads(line), allowed, caller
        thread = threading.Thread(target=run, args=(token, params, tuple(names), origin))
        thread.start()
        running = [t for t in running if t.is_alive()] + [thread]
    # Drain before Python shutdown so a call can still start a queue or callback.
    for thread in running:
        thread.join()
