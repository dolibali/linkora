"""Exercise the actual stdio launcher and worker processes using offline adapter fixtures."""
import json
from contextlib import closing
import os
from pathlib import Path
import select
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from uuid import uuid4

from mcp.runtime import sources


class ReloadTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(dir="/tmp")))
        for name, data in sources().items():
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        self.cache = self.root / ".state/runtime"
        self.marker = self.root / "core/__init__.py"
        self.marker_text = self.marker.read_text()
        self.install(1)
        self.append("core/fixture.py", """
import os, time
from core import __version__
from core.paths import ROOT, CODE
def pause(key):
    (ROOT / key).write_text(str(os.getpid()))
    deadline = time.monotonic() + 8
    while not (ROOT / 'release').exists():
        if time.monotonic() > deadline:
            raise RuntimeError('timeout')
        time.sleep(.02)
    assert (CODE / 'linkora').exists()
    return __version__
""")
        self.append("adapters/claude/sandboxes/manager/__init__.py", """
from core.fixture import pause, __version__
ClaudeManager.label = __version__
ClaudeManager.list_models = lambda self: dict(revision=pause('waiting'))
""")
        self.buffer = b""
        self.p = self.enterContext(subprocess.Popen(
            [sys.executable, "-IB", "linkora", "serve", "claude", "codex"], cwd=self.root,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL))
        self.addCleanup(self.release)
        self.send(0, "initialize")
        self.assertTrue(self.receive()["result"]["capabilities"]["tools"]["listChanged"])

    def release(self):
        (self.root / "release").touch()
        self.p.stdin.close()
        self.p.wait(5)

    def append(self, file, body):
        with (self.root / file).open("a") as stream:
            stream.write("\n" + body)

    def install(self, n):
        tmp = self.marker.with_suffix(".tmp")
        tmp.write_text(self.marker_text + f'\n__version__ = "fixture-{n}"\n')
        tmp.replace(self.marker)

    def send(self, i, method="tools/call", name="list_agents", **params):
        if method == "tools/call":
            params = dict(name=name, arguments=params)
        self.p.stdin.write((json.dumps(dict(jsonrpc="2.0", id=i, method=method, params=params))+"\n").encode())
        self.p.stdin.flush()

    def receive(self):
        while b"\n" not in self.buffer:
            self.assertTrue(select.select([self.p.stdout], [], [], 6)[0], "Missing MCP response")
            part = os.read(self.p.stdout.fileno(), 32768)
            self.assertTrue(part, "MCP stream closed")
            self.buffer += part
        line, self.buffer = self.buffer.split(b"\n",1)
        return json.loads(line)

    def result(self, i):
        row = self.receive()
        self.assertEqual(row.get("id"), i, str(row)[:200])
        return json.loads(row["result"]["content"][0]["text"])

    def wait_for(self, predicate):
        end = time.monotonic() + 5
        while not predicate():
            self.assertLess(time.monotonic(), end)
            time.sleep(.025)

    def test_inflight_result_and_schema_change_share_the_original_connection(self):
        self.send(1, "tools/list")
        self.assertEqual(len(self.receive()["result"]["tools"]),6)
        self.assertFalse(self.cache.exists())
        self.send(2, name="list_models", target="claude_manager")
        self.wait_for(lambda: (self.root / "waiting").exists())
        old, = self.cache.glob("*/linkora")
        self.install(2)
        self.send(3)
        self.assertEqual(self.result(3)["agents"][0]["name"],"fixture-2")
        self.assertTrue(old.exists())
        self.append("mcp/tools.py", """
previous = tools
def tools(allowed):
    return [*previous(allowed), dict(name="new_tool",inputSchema=dict(type="object"))]
""")
        self.install(3)
        self.send(4)
        self.assertEqual(self.receive()["method"],"notifications/tools/list_changed")
        self.assertEqual(self.result(4)["agents"][0]["name"],"fixture-3")
        self.send(5,"tools/list")
        self.assertEqual(self.receive()["result"]["tools"][-1]["name"],"new_tool")
        (self.root / "release").touch()
        self.assertEqual(self.result(2)["revision"],"fixture-1")
        def retired():
            try:
                os.kill(int((self.root/"waiting").read_text()), 0)
            except ProcessLookupError:
                return True
            return False
        self.wait_for(retired)
        self.install(4)
        self.send(6)
        self.assertEqual(self.result(6)["agents"][0]["name"], "fixture-4")
        self.assertFalse(old.exists())

    def test_cancelled_call_cannot_answer_a_reused_id(self):
        self.send(1, name="list_models", target="claude_manager")
        self.wait_for(lambda: (self.root / "waiting").exists())
        self.send(None, "notifications/cancelled", requestId=1)
        self.install(2)
        self.send(1)
        self.assertEqual(self.result(1)["agents"][0]["name"], "fixture-2")
        (self.root / "release").touch()
        self.p.stdin.close()
        self.p.wait(5)
        self.assertEqual(self.buffer + self.p.stdout.read(), b"")

    def test_worker_exit_does_not_replay_a_possible_send(self):
        self.append("adapters/claude/sandboxes/manager/__init__.py", """
from core.fixture import ROOT, os
def crash(self):
    with (ROOT / "count").open("a") as f:
        f.write("1")
    os._exit(5)
ClaudeManager.list_models = crash
""")
        self.install(2)
        self.send(1, name="list_models", target="claude_manager")
        data = self.result(1)
        self.assertEqual((data["error"], data["delivery"]), ("worker_exited", "unknown"))
        self.send(2)
        self.p.stdin.close()
        self.assertEqual(self.result(2)["agents"][0]["name"], "fixture-2")
        self.assertEqual((self.root / "count").read_text(), "1")

    def test_bad_update_warns_once_then_recovers(self):
        self.send(1)
        self.assertEqual(self.result(1)["agents"][0]["name"],"fixture-1")
        self.marker.write_text("not python!\n")
        self.send(2)
        result = self.result(2)
        self.assertIn("update_warning",result)
        self.assertEqual(result["agents"][0]["name"],"fixture-1")
        self.send(3)
        self.assertNotIn("update_warning", self.result(3))
        self.install(3)
        self.send(4)
        self.assertEqual(self.result(4)["agents"][0]["name"],"fixture-3")

    def state(self, rid):
        with closing(sqlite3.connect(self.root / ".state/requests.db")) as db:
            return db.execute("SELECT state FROM tickets WHERE id=?", (rid,)).fetchone()[0]

    def test_codex_first_turn_survives_after_initial_response(self):
        self.append("adapters/codex/desktop/__init__.py", """
from types import SimpleNamespace
from uuid import uuid4
from core.fixture import pause
desktop = lambda: SimpleNamespace(path='',binary='')
ensure_app = lambda *a: False
Codex.__enter__ = lambda self: self
Codex.create = lambda *a: dict(sid=str(uuid4()))
Codex.first_turn = lambda *a: 'turn'
Codex.finish = lambda *a: 'done' if pause('finishing') == 'fixture-1' else 'failed'
""")
        self.install(1)
        self.send(1, name="create_session", target="codex", request_id="create01",
                  message="local fixture", cwd=str(self.root))
        self.assertEqual(self.result(1)["status"], "pending")
        self.wait_for(lambda: (self.root/"finishing").exists())
        self.install(2)
        self.send(2)
        self.assertEqual(self.result(2)["agents"][0]["name"],"fixture-2")
        self.assertEqual(self.state("create01"),"pending")
        (self.root / "release").touch()
        self.wait_for(lambda: self.state("create01") == "done")

    def test_queued_message_and_callback_keep_their_version_once(self):
        self.append("adapters/claude/sandboxes/manager/__init__.py", """
from core.fixture import ROOT
def prepare(self,sid,idle_wait=0):
    if not idle_wait:
        raise ValueError('busy')
    pause('queued')
    return [1,2,3]
def exchange(self,sid,marker,cursor,text,wait):
    if text:
        with (ROOT/'sent').open('a') as f:
            print(__version__,file=f)
    return dict(status='done',text=__version__)
ClaudeManager.prepare = prepare
ClaudeManager.exchange = exchange
""")
        self.append("adapters/codex/desktop/__init__.py", """
from core.fixture import ROOT, __version__
def notify(self,*a):
    with (ROOT/'notice').open('a') as f:
        print(__version__,file=f)
    return 'delivered'
Codex.notification_ready = lambda *a: True
Codex.notify = notify
Codex.check_thread = lambda *a: None
Codex.__enter__ = lambda self: self
""")
        self.install(1)
        args = dict(sid=str(uuid4()),request_id="queued01",target="claude_manager",message="one",notify=True)
        params = dict(name="send_message",arguments=args,_meta=dict(threadId=str(uuid4())))
        self.p.stdin.write((json.dumps(dict(jsonrpc="2.0",id=1,method="tools/call",params=params))+"\n").encode())
        self.p.stdin.flush()
        data = self.result(1)
        self.assertEqual((data.get("status"),data.get("notification")),("queued","watching"),data)
        self.wait_for(lambda: (self.root/"queued").exists())
        self.install(2)
        self.send(2)
        self.assertEqual(self.result(2)["agents"][0]["name"],"fixture-2")
        self.install(3)
        self.send(3)
        self.assertEqual(self.result(3)["agents"][0]["name"],"fixture-3")
        (self.root/"release").touch()
        self.wait_for(lambda: (self.root/"notice").exists())
        self.assertEqual(self.state("queued01"),"done")
        self.send(4,name="send_message",**{**args,"notify":False})
        self.assertTrue(self.result(4)["replayed"])
        self.assertEqual((self.root/"sent").read_text(),"fixture-1\n")
        self.assertEqual((self.root/"notice").read_text(),"fixture-1\n")
