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
        data = dispatch(allowed, agent, name, args, origin=origin, caller=caller)
        error = data.get("status") in ("failed", "no_text", "unknown", "rejected", "abandoned")
    except LaunchIssue as e:
        data, error = e.result(), True
    except (ValueError, RuntimeError) as e:
        data, error = {"error": str(e)[:160]}, True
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
    allowed = tuple(allowed)
    for target in allowed:
        ADAPTERS[target]
    print(json.dumps(dict(protocol=1, version=__version__, tools=tools(allowed),
                          instructions=instructions(allowed))), flush=True)
    lock = threading.Lock()

    def run(token, params):
        try:
            data, error = call(allowed, caller, params)
            response = json.dumps([token, data, error], ensure_ascii=False, separators=(",", ":"))
        except Exception:
            response = json.dumps([token, {"error": "result_unconfirmed"}, True])
        with lock:
            print(response, flush=True)

    for line in sys.stdin:
        token, params = json.loads(line)
        threading.Thread(target=run, args=(token, params)).start()
