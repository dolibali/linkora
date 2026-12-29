"""Read-only progress from matched turns. No clients, credentials or UI."""
from contextlib import closing
from io import BytesIO
import json
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from adapters.claude.common import messaging
from adapters.codex.desktop import Codex
from core import bridge, store
from core.progress import progress
from mcp.tools import invoke

SID = str(uuid4())
RID = "progress01"
TAG = f"[linkora:{RID}]"
NOW = 1798513005  # 2026-12-29T02:56:45Z


class ClaudeProgressTests(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "turn.jsonl"
        self.path.touch()
        self.req = dict(op="result", sid=SID, cursor=messaging.checkpoint(self.path), wait=0, marker=TAG)
        self.enterContext(patch("core.progress.time.time", return_value=NOW))

    def append(self, role, content, at="19", **fields):
        row = dict(type=role, sessionId=SID, entrypoint="claude-desktop", uuid=str(uuid4()),
                   timestamp=f"2026-12-29T02:56:{at}.000Z", message=dict(id="m", content=content))
        with self.path.open("a") as f:
            print(json.dumps({**row, **fields}), file=f)

    def read(self):
        return messaging.watch(self.path, self.req, None)

    def test_only_matched_tool_events_and_no_content_leak(self):
        self.append("assistant", [{"type":"tool_use", "id":"previous"}])
        self.assertEqual(self.read(), {"status":"pending", "delivery":"unconfirmed"})
        self.append("user", TAG + " review", turnOrigin="peer")
        self.assertEqual(self.read(), {"status":"running"})
        self.append("assistant", [dict(type="tool_use", id=i, name="private", input="secret")
                                  for i in ("a", "b")])
        self.append("user", [dict(type="tool_result", tool_use_id="previous")], "23")
        self.append("user", [dict(type="tool_result", tool_use_id="a")], "25", isSidechain=True)
        self.assertEqual(self.read(), dict(status="running", activity="waiting_for_tool", last_active_seconds=26))
        self.assertEqual(messaging.watch(self.path, dict(self.req, report_progress=False), None),
                         {"status":"running"})
        self.append("user", [dict(type="tool_result", tool_use_id="b", content="secret")], "30")
        self.assertEqual(self.read(), dict(status="running", activity="waiting_for_tool", last_active_seconds=15))
        self.append("user", [dict(type="tool_result", tool_use_id="a", is_error=True)], "40")
        self.assertEqual(self.read(), dict(status="running", activity="tool_finished", last_active_seconds=5))
        self.append("assistant", [], "43", message=dict(id="final", content="answer", stop_reason="end_turn"))
        self.assertEqual(self.read(), {"status":"running"})
        self.append("system", [], subtype="stop_hook_summary")
        self.assertEqual(self.read(), dict(status="done", text="answer", turn="final", tool_calls=2))

    def test_compaction_resets_stale_activity_not_turn_identity(self):
        self.append("user", TAG, turnOrigin="peer", turnPromptId="one")
        self.append("assistant", [dict(type="tool_use", id="open")])
        self.append("user", "summary", "37", turnPromptId="one", isCompactSummary=True)
        self.assertEqual(self.read(), dict(status="running", last_active_seconds=8))
        self.append("user", "different", "42", turnPromptId="two", turnOrigin="human")
        result = self.read()
        self.assertEqual((result["status"], result["reason"]), ("failed", "interleaved_turn"))
        self.assertNotIn("last_active_seconds", result)

    def test_invalid_or_future_clocks_are_not_evidence(self):
        for value in (None, True, {}, -1, "bad", "2020-01-01", NOW*1000+1, float("nan")):
            self.assertEqual(progress(None, value), {})


class CodexProgressTests(unittest.TestCase):
    def setUp(self):
        self.client = Codex()
        self.row = dict(id="turn", status="interrupted", completedAt=None,
                        items=[dict(type="userMessage", content=[dict(text=TAG+" review")])])
        self.item = dict(turnId="turn", startedAtMs=(NOW-12)*1000, completedAtMs=None,
                         item=dict(type="mcpToolCall", status="inProgress", arguments="secret"))
        self.enterContext(patch("core.progress.time.time", return_value=NOW))

    def read(self, wait=0):
        return self.client.exchange(SID, TAG, "before", None, wait)

    def test_one_item_only_at_timeout_even_if_desktop_reports_interrupted(self):
        self.client.turns = Mock(return_value={"data":[self.row]})
        self.client.rpc = Mock(return_value={"data":[self.item]})
        with patch("time.monotonic", side_effect=[0, 0, 1, 2]), patch("time.sleep"):
            self.assertEqual(self.read(2), dict(status="running", turn="turn", activity="executing_tool",
                                                last_active_seconds=12))
        self.assertEqual(sum("summary" in c.args for c in self.client.turns.call_args_list), 1)
        self.client.rpc.assert_called_once_with("thread/items/list", threadId=SID, turnId="turn",
                                                sortDirection="desc", limit=1, _timeout=1)
        self.item["item"]["status"] = "completed"
        self.item["completedAtMs"] = (NOW-1)*1000
        self.assertEqual(self.read(), dict(status="running", turn="turn", activity="tool_finished",
                                           last_active_seconds=1))

    def test_optional_read_failure_or_wrong_turn_keeps_original_receipt(self):
        self.client.turns = Mock(return_value={"data":[self.row]})
        for value in (TimeoutError(), EOFError(), ValueError("unsupported"), {"data":[]},
                      {"data":[dict(self.item, turnId="other")]}, {"data":[None]}):
            self.client.rpc = Mock(side_effect=[value])
            self.assertEqual(self.read(), dict(status="running", turn="turn"))

    def test_long_read_backs_off_and_finishes_without_a_progress_probe(self):
        elapsed = 0
        def sleep(seconds):
            nonlocal elapsed
            elapsed += seconds
        def head(*args, **kwargs):
            if elapsed >= 90:
                final = dict(type="agentMessage", phase="final_answer", text="ok")
                return {"data":[dict(self.row, status="completed", items=[*self.row["items"], final])]}
            return {"data":[self.row]}
        self.client.turns = Mock(side_effect=head)
        self.client.rpc = Mock(side_effect=AssertionError("final result needs no probe"))
        with patch("time.monotonic", side_effect=lambda:elapsed), patch("time.sleep", side_effect=sleep):
            self.assertEqual(self.read(120)["text"], "ok")
        self.assertLessEqual(elapsed, 95)
        self.assertLess(self.client.turns.call_count, 32)
        self.assertEqual(sum("summary" in c.args for c in self.client.turns.call_args_list), 2)

    def test_no_probe_for_pending_final_callback_or_wrong_head(self):
        self.client.rpc = Mock(side_effect=AssertionError("unexpected progress probe"))
        other = dict(self.row, id="other", items=[])
        self.client.turns = Mock(return_value={"data":[other]})
        self.assertEqual(self.read()["status"], "pending")
        self.client.turns.return_value = {"data":[other, self.row]}
        self.assertEqual(self.read(), dict(status="running", turn="turn"))
        self.client.turns.return_value = {"data":[self.row]}
        self.client.ack_only = True
        self.assertEqual(self.read()["status"], "running")
        self.client.ack_only = False
        self.row.update(status="completed")
        self.row["items"].append(dict(type="agentMessage", phase="final_answer", text="done"))
        self.assertEqual(self.read()["text"], "done")

    def test_background_watcher_skips_optional_rpc(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(store, "STATE", root))
        self.enterContext(patch.object(Codex, "__enter__", return_value=self.client))
        with closing(store.database()) as db:
            store.reserve(db, "codex", SID, RID, "digest", "before")
        self.client.turns = Mock(return_value={"data":[self.row]})
        self.client.rpc = Mock()
        data = bridge.background_read("codex", RID, 0, NOW+60)
        self.assertEqual(data, dict(status="running", request_id=RID, turn="turn"))
        self.client.rpc.assert_not_called()

    def test_only_current_thread_explicit_flags_require_the_user(self):
        self.row.update(status="inProgress")
        def status(sid, flags):
            return dict(method="thread/status/changed", params=dict(threadId=sid,
                        status=dict(type="active", activeFlags=flags)))
        for events, expected in (
            ([status(SID, ["waitingOnApproval"])], "waiting_for_approval"),
            ([status(SID, ["waitingOnUserInput"])], "waiting_for_input"),
            ([status("other", ["waitingOnApproval"])], None),
            ([status(SID, ["waitingOnApproval"]), status(SID, [])], None),
        ):
            self.client = Codex()
            self.client.p = SimpleNamespace(stdin=BytesIO())
            self.client.read_event = Mock(side_effect=[*events, dict(id=1, result={"data":[self.row]}),
                dict(id=2, result={"data":[self.row]}), dict(id=3, result={"data":[]})])
            data = self.read()
            self.assertEqual(data.get("activity"), expected)
            with patch.object(bridge, "request", return_value=data):
                result = invoke("codex", "get_result", {"request_id":RID})
            self.assertEqual("Tell the user" in result["action"], bool(expected))
            self.assertEqual(result["status"], "running")
            self.client.p = None
