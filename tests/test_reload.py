"""Exercise the actual stdio launcher and worker processes using offline adapter fixtures."""
import json
from io import StringIO
from contextlib import closing
import os
from pathlib import Path
import select
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

from mcp.runtime import sources


class HubTests(unittest.TestCase):
    def test_endpoint_separates_installations_and_accounts(self):
        from mcp import hub
        with patch.dict(os.environ, {"LINKORA_MANAGER_ACCOUNT": "one"}):
            first = hub.endpoint()
            with patch.dict(os.environ, {"TMPDIR": "/different"}):
                self.assertEqual(first, hub.endpoint())
            with patch.object(hub, "ROOT", Path("/another/checkout")):
                self.assertNotEqual(first, hub.endpoint())
            os.environ["LINKORA_MANAGER_ACCOUNT"] = "two"
            self.assertNotEqual(first, hub.endpoint())

    def test_unavailable_rendezvous_falls_back_before_reading_input(self):
        from mcp import hub
        source = StringIO(json.dumps(dict(jsonrpc="2.0", id=1, method="tools/list")) + "\n")
        sink = StringIO()
        with patch.object(hub, "connect", side_effect=PermissionError), \
                patch.object(sys, "stdin", source), patch.object(sys, "stdout", sink):
            hub.serve(("codex",), "claude_manager")
        result = json.loads(sink.getvalue())["result"]
        self.assertEqual(len(result["tools"]), 6)


class ReloadTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(dir="/tmp")))
        self.enterContext(patch.dict(os.environ, HOME=str(self.root)))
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
        self.append("mcp/hub.py", """
if sys.argv[1:2] == ["_hub"]:
    (ROOT / "hub.pid").write_text(str(os.getpid()))
""")
        self.buffer = b""
        self.p = self.enterContext(subprocess.Popen(
            [sys.executable, "-IB", "linkora", "serve", "claude", "codex"], cwd=self.root,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL))
        self.addCleanup(self.release)
        self.send(0, "initialize")
        self.assertTrue(self.receive()["result"]["capabilities"]["tools"]["listChanged"])

    def disconnect(self):
        # The PID file is written only by the hub from this test's temporary copy.
        pidfile = self.root / "hub.pid"
        pid = int(pidfile.read_text())
        pidfile.unlink()
        os.kill(pid, signal.SIGKILL)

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

    def send(self, i, method="tools/call", name="list_agents", meta=None, **params):
        if method == "tools/call":
            params = dict(name=name, arguments=params, _meta=meta)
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

    def test_clients_share_worker_not_ids_routes_or_release_changes(self):
        self.append("adapters/codex/desktop/__init__.py", """
from core.fixture import os, __version__
Codex.label = __version__ + "/" + str(os.getpid())
""")
        self.install(2)
        with subprocess.Popen([sys.executable, "-IB", "linkora", "serve", "codex"], cwd=self.root,
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as peer:
            def call(i, name="list_agents", **args):
                params = dict(name=name, arguments=args)
                print(json.dumps(dict(jsonrpc="2.0", id=i, method="tools/call", params=params)),
                      file=peer.stdin, flush=True)
                self.assertTrue(select.select([peer.stdout], [], [], 6)[0])
                row = json.loads(peer.stdout.readline())
                self.assertEqual(row["id"], i)
                return json.loads(row["result"]["content"][0]["text"])

            self.send(1, name="list_models", target="claude_manager")
            self.wait_for(lambda: (self.root/"waiting").exists())
            pid = (self.root/"waiting").read_text()
            only, = call(1)["agents"]
            self.assertEqual(only["name"], "fixture-2/" + pid)
            self.assertEqual(call(2, "list_models", target="claude_manager")["error"], "target_not_enabled")
            self.assertIsNone(peer.poll())
            self.install(3)
            latest = call(3)["agents"][0]["name"]
            self.assertTrue(latest.startswith("fixture-3/"))
            self.assertNotEqual(latest.split("/")[1], pid)
            self.send(2)
            self.assertEqual(self.result(2)["agents"][1]["name"], latest)
        (self.root/"release").touch()
        self.assertEqual(self.result(1)["revision"], "fixture-2")
        self.send(3)
        self.assertEqual(self.result(3)["agents"][1]["name"], latest)
        self.assertIsNone(self.p.poll())

    def test_legacy_worker_wire_format(self):
        # Pre-sharing launchers can load this revision while still connected.
        cmd = [sys.executable, "-IB", "linkora", "_worker", json.dumps([["claude_manager"], None])]
        body = json.dumps([4, dict(name="list_agents")]) + "\n"
        ready, response = subprocess.check_output(cmd, input=body, text=True, cwd=self.root, timeout=8).splitlines()
        self.assertEqual(json.loads(ready)["protocol"], 1)
        token, data, error = json.loads(response)
        self.assertEqual((token, error, data["agents"][0]["name"]), (4, False, "fixture-1"))

    def test_language_reload_on_one_connection_preserves_inflight_calls(self):
        config = self.root / ".config/linkora/config.toml"
        config.parent.mkdir(parents=True)
        self.send(1, "tools/list")
        original = self.receive()["result"]["tools"]
        self.send(2, name="list_models", target="claude_manager")
        self.wait_for(lambda: (self.root / "waiting").exists())
        config.write_text('discussion_language = "en"')
        self.send(3, "tools/list")
        self.assertEqual(self.receive()["method"], "notifications/tools/list_changed")
        updated = self.receive()["result"]["tools"]
        self.assertEqual([t["name"] for t in updated if "Write the message in English." in t["description"]],
                         ["create_session", "send_message"])
        config.unlink()
        self.send(4, "tools/list")
        self.assertEqual(self.receive()["method"], "notifications/tools/list_changed")
        self.assertEqual(self.receive()["result"]["tools"], original)
        (self.root / "release").touch()
        self.assertEqual(self.result(2)["revision"], "fixture-1")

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

    def test_reconnect_independent_clients_and_partial_frames(self):
        with subprocess.Popen([sys.executable, "-IB", "linkora", "serve", "codex"], cwd=self.root,
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE) as peer:
            rpc = dict(jsonrpc="2.0", id="same", method="tools/call", params=dict(name="list_agents"))

            def check_peer():
                self.assertTrue(select.select([peer.stdout], [], [], 6)[0])
                row = json.loads(peer.stdout.readline())
                self.assertEqual(row["id"], "same")
                data = json.loads(row["result"]["content"][0]["text"])
                self.assertEqual([a["target"] for a in data["agents"]], ["codex"])

            wire = (json.dumps(rpc) + "\n").encode()
            peer.stdin.write(wire)
            peer.stdin.flush()
            check_peer()
            for i in range(3):
                peer.stdin.write(wire[:30])
                peer.stdin.flush()
                self.disconnect()
                self.send("same")
                peer.stdin.write(wire[30:])
                peer.stdin.flush()
                check_peer()
                self.assertEqual(len(self.result("same")["agents"]), 2)
                self.assertIsNone(self.p.poll())
                self.assertIsNone(peer.poll())
            peer.stdin.close()

    def install_peers(self):
        self.append("core/fixture.py", """
def record(event):
    with (ROOT / "events").open("a") as stream:
        print(event, file=stream)

def exchange(self, sid, marker, cursor, text, wait):
    if text:
        record('send')
        if 'pause-send' in text:
            pause('sending')
        return {'status':'pending'}
    if not wait and (ROOT / "show-progress").exists():
        return dict(status="running", activity="waiting_for_tool", last_active_seconds=26)
    pause('reading')
    return {'status':'done','text':'好' * 15000}

def steer(sid, parent, cursor, message):
    record('steer')
    if message == 'pause-steer':
        pause('steering')
    return {'delivery':'accepted', 'status':'accepted'}

def notify(self, sid, notice):
    record('notice ' + notice.split()[-1])
    return 'delivered'

def origin(meta, name, request_id):
    assert name == "get_result" or request_id is None or request_id.startswith('second')
    return next(iter(meta.values()))

def stub(cls):
    cls.__enter__ = lambda self: self
    cls.notification_origin = staticmethod(origin)
    cls.notification_ready = lambda *args: True
    cls.notify = notify
    cls.prepare = lambda *args, **opts: [1,2,3]
    cls.steer = staticmethod(steer)
    cls.exchange = exchange
""")
        for module, cls in (("claude/sandboxes/manager", "ClaudeManager"), ("codex/desktop", "Codex")):
            self.append("adapters/" + module + "/__init__.py", "from core.fixture import stub\nstub(" + cls + ")")
        self.install(2)

    def test_both_callers_add_notices_after_reload_and_queue_without_replaying(self):
        self.install_peers()
        (self.root / "show-progress").touch()
        for i, target in enumerate(("claude_manager", "codex")):
            for marker in ("reading", "release"):
                (self.root / marker).unlink(missing_ok=True)
            origin = "threadId" if target == "claude_manager" else "claudecode/sessionId"
            opts = dict(target=target, meta={origin: str(uuid4())})
            sid = str(uuid4())
            ids = []
            for number, status in enumerate(("pending", "queued")):
                self.send(number, name="send_message", sid=sid, message="work" + str(number), wait=0, **opts)
                task = self.result(number)
                self.assertEqual(task["status"], status)
                self.assertNotIn("notification", task)
                self.assertIn("get_result(notify=true)", task["action"])
                ids.append(task["request_id"])
            self.install(3 + i)
            for rid in ids:
                for _ in range(2):
                    self.send(3, name="get_result", request_id=rid, notify=True, **opts)
                    self.assertEqual(self.result(3)["notification"], "watching")
            self.wait_for((self.root / "reading").exists)
            self.send(4, name="send_message", sid=sid, message="supplement",
                      follow_up_to=ids[0], request_id=f"supplement{i}", **opts)
            self.assertEqual(self.result(4)["request_id"], ids[0])
            self.disconnect()
            (self.root / "release").touch()
            with closing(sqlite3.connect(self.root / ".state/requests.db")) as db:
                self.wait_for(lambda: db.execute(
                    "SELECT count(*) FROM notifications WHERE state='delivered' AND id IN (?,?)",
                    ids).fetchone()[0] == 2)
            for rid in ids:
                self.send(5, name="get_result", request_id=rid, notify=True, wait=1, limit=1, **opts)
                self.assertEqual(self.result(5)["notification"], "delivered")
            events = (self.root / "events").read_text().splitlines()
            self.assertEqual(events.count("send"), 2 * (i + 1))
            self.assertEqual(events.count("steer"), i + 1)
            for rid in ids:
                self.assertEqual(events.count("notice " + rid + "。"), 1)

    def test_both_callers_can_switch_to_an_inline_read_before_going_idle(self):
        # A detached watcher can still be starting when its caller consumes
        # the answer. Observe both exits before asserting no notice or cleaning up.
        self.append("core/completion.py", """
from core.paths import ROOT
run_watcher = worker
def worker(rid):
    run_watcher(rid)
    (ROOT / ("finished-" + rid)).touch()
""")
        self.install_peers()
        tasks = []
        for i, target in enumerate(("claude_manager", "codex")):
            origin = "threadId" if target == "claude_manager" else "claudecode/sessionId"
            opts = dict(target=target, meta={origin: str(uuid4())})
            sid = str(uuid4())
            self.send(i, name="send_message", sid=sid, message="review", notify=True, **opts)
            receipt = self.result(i)
            self.assertEqual(receipt["notification"], "watching")
            self.assertIn("End your turn", receipt["action"])
            self.assertIn("get_result(wait=120)", receipt["action"])
            tasks.append(dict(opts, request_id=receipt["request_id"]))
        for i, opts in enumerate(tasks):
            self.send(i, name="get_result", wait=120, limit=1, **opts)
        # Both foreground reads must be waiting before the two callbacks can race them.
        with closing(sqlite3.connect(self.root / ".state/requests.db")) as db:
            self.wait_for(lambda: db.execute("SELECT count(*) FROM notification_reads").fetchone()[0] == 2)
        (self.root / "release").touch()
        replies = [self.receive(), self.receive()]
        self.assertEqual({row["id"] for row in replies}, {0, 1})
        for row in replies:
            data = json.loads(row["result"]["content"][0]["text"])
            self.assertEqual(data["request_id"], tasks[row["id"]]["request_id"])
            self.assertEqual((data["status"], data["notification"], data["text"]), ("done", "consumed", "好"))
        self.wait_for(lambda: all((self.root / ("finished-" + task["request_id"])).exists() for task in tasks))
        self.assertEqual((self.root / "events").read_text().splitlines(), ["send", "send"])

    def test_interrupted_send_and_read(self):
        self.install_peers()
        for target in ("codex", "claude_manager"):
            with self.subTest(target=target):
                for marker in ("sending", "reading", "release"):
                    (self.root / marker).unlink(missing_ok=True)
                self.send(1, name="send_message", target=target, sid=str(uuid4()), message="pause-send")
                self.wait_for((self.root / "sending").exists)
                self.disconnect()
                data = self.result(1)
                self.assertEqual(data["delivery"], "unknown")
                rid = data["request_id"]
                self.assertEqual(self.state(rid), "pending")
                self.send(2, name="get_result", target=target, request_id=rid, limit=16000)
                self.wait_for((self.root / "reading").exists)
                self.disconnect()
                (self.root / "release").touch()
                self.assertEqual(self.result(2)["text"], "好" * 15000)
                self.assertEqual(self.state(rid), "done")
        self.assertEqual((self.root / "events").read_text().splitlines(), ["send"] * 2)

    def test_queue_steer_and_callback_survive_disconnect_both_ways(self):
        self.install_peers()
        for index, target in enumerate(("claude_manager", "codex")):
            with self.subTest(target=target):
                for marker in ("steering", "reading", "release"):
                    (self.root / marker).unlink(missing_ok=True)
                origin = "threadId" if target == "claude_manager" else "claudecode/sessionId"
                where = dict(target=target, sid=str(uuid4()))
                opts = dict(**where, meta={origin: str(uuid4())}, notify=True)
                self.send(1, name="send_message", message="first", **opts)
                receipt = self.result(1)
                self.assertEqual(receipt["notification"], "watching")
                parent = receipt["request_id"]
                self.wait_for((self.root / "reading").exists)
                (self.root / "show-progress").touch()
                self.send(6, name="get_result", target=target, meta=opts["meta"], request_id=parent, wait=0)
                progress = self.result(6)
                self.assertEqual((progress["status"], progress["notification"], progress["activity"],
                                  progress["last_active_seconds"]), ("running", "watching", "waiting_for_tool", 26))
                self.assertIn("No polling", progress["action"])
                (self.root / "show-progress").unlink()
                second = f"second{index}"
                self.send(2, name="send_message", request_id=second, message="queued", **opts)
                queued = self.result(2)
                self.assertEqual(queued["status"], "queued")
                self.assertIn("End your turn", queued["action"])
                self.assertIn("Do not repeat", queued["action"])
                amend = dict(**where, request_id=f"amend{index}", follow_up_to=parent, message="pause-steer")
                self.send(3, name="send_message", **amend)
                self.wait_for((self.root / "steering").exists)
                self.disconnect()
                self.assertEqual(self.result(3)["delivery"], "unknown")
                (self.root / "release").touch()
                self.wait_for(lambda: self.state(amend["request_id"]) == "follow_up")
                self.send(4, name="send_message", **amend)
                self.assertTrue(self.result(4)["replayed"])
                def delivered():
                    with closing(sqlite3.connect(self.root / ".state/requests.db")) as db:
                        return db.execute("SELECT count(*) FROM notifications WHERE state='delivered' "
                                          "AND id IN (?,?)", (parent, second)).fetchone()[0] == 2
                self.wait_for(delivered)
                self.disconnect()
                self.send(5, name="get_result", target=target, request_id=parent, limit=1)
                self.assertEqual(self.result(5)["text"], "好")
                events = (self.root / "events").read_text().splitlines()
                for rid in (parent, second):
                    self.assertEqual(self.state(rid), "done")
                    self.assertEqual(events.count("notice " + rid + "。"), 1)
                self.assertEqual(events.count("send"), (index + 1) * 2)
                self.assertEqual(events.count("steer"), index + 1)

    def test_missing_installation_does_not_close_stdio(self):
        cli = self.root / "linkora"
        offline = cli.rename(self.root / "offline")
        self.disconnect()
        args = dict(target="codex", request_id="lost-001")
        self.send("request", name="get_result", **args)
        failed = self.receive()
        self.assertEqual(failed["id"], "request")
        self.assertEqual(failed["error"]["data"], {"request_id": "lost-001"})
        offline.rename(cli)
        self.send(2)
        self.assertEqual(len(self.result(2)["agents"]), 2)

    def test_lost_new_session_receipt_no_second_creation(self):
        self.install_peers()
        for module, cls in (("claude/sandboxes/manager", "ClaudeManager"), ("codex/desktop", "Codex")):
            self.append("adapters/" + module + "/__init__.py", f"""
from core.fixture import record, pause
from uuid import uuid4
def start(self, ticket, *args):
    finish = ticket.arm(sid=str(uuid4()))
    record('create')
    pause('creating-{cls}')
    finish('turn', 'done')
    return dict(status='done')
{cls}.start = start
""")
        self.install(3)
        for i, (target, cls) in enumerate((("claude_manager", "ClaudeManager"), ("codex", "Codex"))):
            (self.root / "release").unlink(missing_ok=True)
            rid = f"create0{i}"
            args = dict(target=target, request_id=rid, message="one", cwd=str(self.root))
            self.send(1, name="create_session", **args)
            self.wait_for((self.root / f"creating-{cls}").exists)
            self.disconnect()
            lost = self.result(1)
            self.assertEqual((lost["request_id"], lost["delivery"]), (rid, "unknown"))
            (self.root / "release").touch()
            self.wait_for(lambda: self.state(rid) == "done")
            self.send(2, name="create_session", **args)
            self.assertTrue(self.result(2)["replayed"])
        self.assertEqual((self.root / "events").read_text().splitlines(), ["create", "create"])

    def test_cancelled_before_restart_does_not_reappear(self):
        self.send(1, name="list_models", target="claude_manager")
        self.wait_for((self.root / "waiting").exists)
        self.send(None, "notifications/cancelled", requestId=1)
        self.send(2, "ping")
        self.assertEqual(self.receive()["id"], 2)
        self.disconnect()
        self.send(1)
        self.assertEqual(len(self.result(1)["agents"]), 2)
        (self.root / "release").touch()
        self.send(3, "ping")
        self.assertEqual(self.receive()["id"], 3)

    def test_worker_crash_retries_only_the_query(self):
        self.append("adapters/claude/sandboxes/manager/__init__.py", """
from core.fixture import ROOT, os
def read(self, **kwargs):
    marker = ROOT / "queried"
    if not marker.exists():
        marker.touch()
        os._exit(10)
    return [dict(id='fixture',name='found')]
ClaudeManager.sessions = read
""")
        self.install(2)
        self.send(1, name="list_sessions", target="claude_manager")
        result = self.result(1)
        self.assertEqual(result.get("sessions"), [{"id": "fixture", "name": "found"}], result)

    def test_disconnect_during_callback_dispatch(self):
        self.install_peers()
        self.append("adapters/codex/desktop/__init__.py", """
from core.fixture import pause, record
def notify(self, sid, notice):
    record('notice')
    pause('notifying')
    return 'delivered'
Codex.notify = notify
""")
        self.append("adapters/claude/sandboxes/manager/__init__.py", """
ClaudeManager.exchange = lambda self, sid, marker, cursor, text, wait: (
    dict(status='pending') if text else dict(status='done', text='response'))
""")
        self.install(3)
        self.send(1, name="send_message", target="claude_manager", sid=str(uuid4()), message="one",
                  meta=dict(threadId=str(uuid4())), notify=True)
        rid = self.result(1)["request_id"]
        self.wait_for((self.root / "notifying").exists)
        self.disconnect()
        self.send(2, name="get_result", target="claude_manager", request_id=rid)
        self.assertEqual(self.result(2)["notification"], "sending")
        (self.root / "release").touch()
        def delivered():
            with closing(sqlite3.connect(self.root / ".state/requests.db")) as db:
                return db.execute("SELECT state FROM notifications WHERE id=?", (rid,)).fetchone()[0] == "delivered"
        self.wait_for(delivered)
        self.assertEqual((self.root / "events").read_text(), "notice\n")
