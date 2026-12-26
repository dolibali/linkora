"""One JSON request within the Manager guest. No host process or shell state is inherited."""
import json
import os
from pathlib import Path
import subprocess
import sys

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[4]))

from adapters.claude.common import messaging
from adapters.claude.common.transcript import require


def desktop_running():
    for proc in Path("/proc").glob("[0-9]*/exe"):
        try:
            if proc.parent.stat().st_uid == os.getuid() and proc.readlink().name == "claude-desktop":
                return True
        except OSError:
            continue
    return False


def main(req):
    op = req["op"]
    if op in ("prepare", "desktop", "draft") and not desktop_running():
        return {"desktop_offline": True}
    if op == "desktop":
        return {"desktop_offline": False}
    if op == "draft":
        url = req["url"]
        require(url.startswith("claude://code/new?window=new"), "invalid_link")
        handler = subprocess.check_output(["xdg-mime", "query", "default", "x-scheme-handler/claude"],
                                           text=True, timeout=3).strip()
        require(handler == "com.anthropic.Claude.desktop", "desktop_handler_unavailable")
        subprocess.run(["gio", "open", url], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, timeout=5, check=True)
        return {"status": "open_requested", "delivery": "not_sent",
                "action": "Check the new draft in Claude Desktop. No message was sent."}
    return messaging.main(req)


if __name__ == "__main__":
    try:
        print(json.dumps(main(json.load(sys.stdin)), ensure_ascii=False))
    except ValueError as e:
        print(json.dumps({"rejected": str(e) if str(e).isidentifier() else "invalid_data"}))
    except Exception as e:
        print(json.dumps({"error": type(e).__name__}))
