"""Native contract on macOS using a local test peer, no Claude installation or GUI."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import plistlib
import socket
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from adapters import gui
from adapters.claude.common import messaging
from adapters.claude.desktop import ClaudeDesktop, runtime
from adapters.claude.sandboxes.manager import ClaudeManager, guest
from adapters.registry import destinations
from core import completion, store
from core.errors import LaunchIssue
from mcp.tools import invoke, tools
from platforms.macos import process
from platforms.macos import apps


@unittest.skipUnless(sys.platform == "darwin", "Darwin file and peer APIs")
class NativeDesktop(unittest.TestCase):
    name = "claude_desktop"

    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory(dir="/tmp"))).resolve()
        self.root, self.sid = root, str(uuid4())
        self.bundle = root / "Claude.app"
        (self.bundle / "Contents").mkdir(parents=True)
        (self.bundle / "Contents/Info.plist").write_bytes(plistlib.dumps({
            "CFBundleIdentifier":"com.anthropic.claudefordesktop", "CFBundleExecutable":"Claude"}))
        (self.bundle / "Contents/MacOS").mkdir()
        (self.bundle / "Contents/MacOS/Claude").touch(mode=0o700)
        self.enterContext(patch.dict(os.environ))
        os.environ.pop("LINKORA_CLAUDE_APP", None)
        self.enterContext(patch.dict(apps._CACHE, clear=True))
        self.enterContext(patch.object(apps,"running_bundles",return_value=[]))
        self.enterContext(patch.object(apps,"registered",return_value=[]))
        self.enterContext(patch.object(apps,"defaults",return_value=[self.bundle]))
        for module, key, value in ((store,"STATE",root / "state"),
                (process,"ROOT",root), (messaging,"HOME",root), (messaging,"DESKTOP_SESSIONS",root / "history")):
            self.enterContext(patch.object(module, key, value))
        self.enterContext(patch.object(runtime, "running", return_value=True))
        self.enterContext(patch.object(runtime, "ensure_app", side_effect=AssertionError("real launch")))
        self.enterContext(patch.object(ClaudeManager,"call",side_effect=AssertionError("wrong target")))
        self.open = self.enterContext(patch.object(runtime, "open_app"))
        self.enterContext(patch.object(gui,"helper",side_effect=AssertionError("real GUI")))
        self.path = root / "projects" / "test" / (self.sid + ".jsonl")
        self.path.parent.mkdir(parents=True)
        self.path.touch()
        self.sock = root / f"{os.getpid()}.sock"
        self.file = root / "sessions" / f"{os.getpid()}.json"
        self.file.parent.mkdir()
        self.options = dict(sid=self.sid, message="OK?", request_id="native_01", wait=2)

    def register(self, **changes):
        row = dict(pid=os.getpid(), sessionId=self.sid, name="fixture", entrypoint="claude-desktop",
                   cwd=str(self.root), kind="interactive", status="idle", peerProtocol=1,
                   messagingSocketPath=str(self.sock))
        self.file.write_text(json.dumps({**row, **changes}))

    def append(self, text, peer=True):
        rows = [dict(type="user", message={"content":text}, turnOrigin="peer" if peer else "user"),
                dict(type="assistant", message={"id":"turn1","content":"OK","stop_reason":"end_turn"}),
                dict(type="system",subtype="stop_hook_summary")]
        with self.path.open("a") as f:
            for row in rows:
                row.update(sessionId=self.sid, entrypoint="claude-desktop", cwd=str(self.root), uuid=str(uuid4()))
                print(json.dumps(row), file=f)

    def listen(self, *, respond=True):
        server = self.enterContext(socket.socket(socket.AF_UNIX, socket.SOCK_STREAM))
        server.bind(str(self.sock))
        server.settimeout(3)
        server.listen()
        def read():
            with server.accept()[0] as conn, conn.makefile() as f:
                frame = json.loads(f.readline())
                text = frame["message"]["content"]
                if respond:
                    time.sleep(.03)  # Force a real vnode wakeup following submit.
                    self.append(text)
                return text
        return self.enterContext(ThreadPoolExecutor(max_workers=1)).submit(read)

    def test_routes_and_probe_do_not_launch_or_fall_back(self):
        self.assertEqual(destinations(["claude",self.name]), ("claude_manager",self.name))
        self.assertEqual(len(tools(("codex",self.name,"claude_manager"))), 6)
        with patch.object(apps,"defaults",return_value=[]):
            data = invoke(self.name,"list_agents",{"probe":True})["agents"][0]
            self.assertEqual(data["state"], "not_installed")
            with self.assertRaisesRegex(LaunchIssue,"native_claude_missing"):
                invoke(self.name,"send_message",self.options)
        self.open.assert_not_called()

    def test_native_socket_and_vnode_read_once(self):
        self.register(entrypoint="cli")
        self.assertFalse(invoke(self.name,"list_sessions",{})["sessions"])
        self.register()
        received = self.listen()
        result = invoke(self.name,"send_message",self.options)
        self.assertEqual(result["text"], "OK", result)
        self.assertEqual(received.result(), self.options["message"])
        self.assertEqual(result["via"], "inbox")
        replay = invoke(self.name,"send_message",dict(self.options,wait=0))
        self.assertTrue(replay["replayed"])
        self.assertEqual(replay["turn"],result["turn"])
        with self.assertRaisesRegex(ValueError,"request_conflict"):
            invoke("claude_manager","get_result",{"request_id":"native_01"})
        self.open.assert_not_called()

    def test_manager_link_registers_original_socket_then_one_inbox_write(self):
        adapter = ClaudeManager(Mock(launch_idle=None))
        adapter.call = lambda op, **kw: guest.main(dict(op=op, **kw))
        received = self.listen()
        def open_link(argv, **kw):
            self.assertEqual(argv, ["/usr/local/bin/xdg-open", "claude://resume?session="+self.sid])
            self.register()
            return Mock(stdout=b"",stderr=b"")

        with patch.object(ClaudeManager, "__enter__", return_value=adapter), \
                patch.object(gui, "run_control"), patch.object(guest, "desktop_running", return_value=True), \
                patch.object(guest, "check_network") as network, patch.object(guest, "Path"), \
                patch.object(guest, "os"), patch.object(guest, "subprocess") as opener, \
                patch.object(messaging, "history", return_value=[{"id":self.sid}]):
            opener.run.side_effect = open_link
            result = invoke("claude_manager", "send_message", self.options)
            self.assertEqual((result["text"], result["via"], received.result()), ("OK","inbox","OK?"))
            read = invoke("claude_manager","get_result",dict(request_id="native_01",wait=0))
            self.assertEqual(read["turn"], result["turn"])
            self.assertTrue(invoke("claude_manager","send_message",self.options)["replayed"])
            opener.run.assert_called_once()
            network.assert_called_once()

    def test_unconfirmed_peer_delivery_never_retries_in_composer(self):
        self.register()
        received = self.listen(respond=False)
        for _ in range(2):
            result = invoke(self.name,"send_message",dict(self.options,wait=0))
            self.assertEqual((result["status"],result["delivery"]), ("pending","unconfirmed"))
        self.assertTrue(received.result().endswith("OK?"))
        self.open.assert_not_called()

    def test_source_metadata_and_return_to_caller(self):
        self.register()
        origin = completion.check_origin("codex",{"claudecode/sessionId":self.sid},"send_message","task001",self.name)
        self.assertEqual(origin,self.name + ":" + self.sid)
        with self.assertRaisesRegex(ValueError,"notify_requires_unique_caller"):
            completion.check_origin("codex",{"threadId":self.sid},"send_message","task001",self.name)
        received = self.listen()
        with ClaudeDesktop() as client:
            self.assertTrue(client.notification_ready(self.sid, 1))
            self.assertEqual(completion.receipt(client,self.sid,"task001","codex","done"),"delivered")
        self.assertEqual("Codex 已完成 task001。", received.result())
        self.open.assert_not_called()

    def test_notice_rechecks_original_process_and_busy_state_before_writing(self):
        self.register(status="busy", procStart=1)
        with ClaudeDesktop() as client:
            self.assertFalse(client.notification_ready(self.sid, 0))
            self.register(status="idle", procStart=1)
            self.assertTrue(client.notification_ready(self.sid, 0))
            self.register(status="busy", procStart=1)
            self.assertEqual(client.notify(self.sid, "test"), "busy_before_send")
            self.register(status="idle", procStart=2)
            with self.assertRaisesRegex(ValueError, "session_changed"):
                client.notify(self.sid, "test")
            with self.assertRaisesRegex(ValueError, "session_changed"):
                client.notification_ready(self.sid, 0)

    def test_native_first_turn_link_settings_and_receipt(self):
        def submit(agent, **args):
            self.assertEqual(agent,self.name)
            self.assertEqual((args["model"],args["effort"],args["submit"]),("Haiku 5.5","low",True))
            app,url = self.open.call_args.args
            self.assertEqual(app,str(self.bundle))
            self.assertEqual(parse_qs(urlsplit(url).query),
                             {"q":[args["draft"]],"folder":[str(self.root)],"window":["new"]})
            self.register()
            self.append(args["draft"],peer=False)
            return "ax"
        args = dict(request_id="native_02", message="OK?", cwd=str(self.root), model="Haiku 5.5",effort="low",wait=1)
        with patch.object(gui,"wait_for_idle",return_value={}), patch.object(gui,"controls",side_effect=submit):
            data = invoke(self.name,"create_session",args)
            self.assertEqual(data.get("sid"),self.sid,data)
            self.assertEqual(data["text"],"OK")
            self.assertTrue(invoke(self.name,"create_session",args)["replayed"])
        self.open.assert_called_once()

    def test_rejected_inbox_and_permission_stay_on_original_channel(self):
        self.register(peerProtocol=5)
        result = invoke(self.name,"send_message",self.options)
        self.assertEqual((result["reason"],result["delivery"]),("inbox_unavailable","not_sent"))
        self.open.assert_not_called()
        with patch.object(gui,"wait_for_idle",return_value={}), \
             patch.object(gui,"controls",side_effect=gui.issue("approval_pending")) as submit:
            data = invoke(self.name,"create_session",{"request_id":"native_03","message":"OK?"})
            self.assertEqual((data["reason"],data["delivery"]),("approval_pending","not_sent"))
            submit.assert_called_once()
        self.open.assert_called_once()
