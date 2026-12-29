"""Correlate one Code turn without exposing tool output or other conversations."""
import hashlib
import json
import re

from core.progress import progress
from core.questions import choice


def require(ok, why):
    if not ok:
        raise ValueError(why)


def checkpoint(path):
    st = path.stat()
    return [st.st_dev, st.st_ino, st.st_size]


class Reply:
    """Read a plain peer task, a composer submission, or a legacy marked turn."""
    def __init__(self, sid, marker, draft=False, expected=None, peer_digest=None, follow=()):
        self.expected = expected
        self.peer_digest = peer_digest
        self.tool_calls = 0
        self._reset_activity()
        self.draft = draft
        self.failure = None
        self.server_error = False
        self.sid, self.marker = sid, marker
        self.started = False
        self.prompt_at = None
        self.turn_prompt_id = None
        self.follow = list(follow)
        self.continued = False
        self.seen = set()
        self.parts = {}
        self.final = None
        self.stopped = False

    def _reset_activity(self, timestamp=None):
        self.open_tools = set()
        self.wrap_up = self.question = None
        self.last_active = timestamp
        self.tool_finished = False

    def _start(self, prompt):
        if self.started:
            self._reset_activity()
        self.started = True
        self.prompt_at = prompt.get("timestamp")
        self.turn_prompt_id = prompt.get("turnPromptId")

    def progress(self):
        if self.stopped or self.final or self.server_error or self.failure:
            return {}
        activity = "tool_finished" if self.tool_finished else None
        if self.open_tools:
            activity = "waiting_for_tool"
        return progress(activity, self.last_active)

    def feed(self, j):
        if j.get("isSidechain"):
            return
        if j.get("type") == "attachment" and self.started and self.follow:
            item = j.get("attachment", {})
            if isinstance(item, dict) and item.get("type") == "queued_command":
                require(j.get("sessionId") == self.sid and j.get("entrypoint") == "claude-desktop",
                        "session_changed")
                require(isinstance(item.get("origin"), dict) and item["origin"].get("kind") == "peer"
                        and peer_matches(item.get("prompt"), self.follow[0]), "interleaved_turn")
                self.follow.pop(0)
                self.wrap_up = self.question = None
            return
        if j.get("type") not in ("user", "assistant", "system"):
            return
        require(j.get("sessionId") == self.sid and j.get("entrypoint") == "claude-desktop",
                "session_changed")
        uid = j.get("uuid")
        if not uid or uid in self.seen:
            return
        self.seen.add(uid)
        msg = j.get("message", {})
        c = msg.get("content", "")
        if j["type"] == "user":
            # Desktop records auto-compaction as a user row within the original turn.
            if j.get("isCompactSummary") is True:
                prompt_id = j.get("turnPromptId")
                require(isinstance(prompt_id, str) and prompt_id.strip() and prompt_id == self.turn_prompt_id,
                        "interleaved_turn")
                self._reset_activity(j.get("timestamp"))
                return
            if isinstance(c, list):
                has_result = False
                for b in c:
                    if b.get("type") != "tool_result":
                        continue
                    has_result = True
                    key = b.get("tool_use_id")
                    if isinstance(key, str) and key in self.open_tools:
                        self.open_tools.remove(key)
                        if self.wrap_up and self.wrap_up["key"] == key:
                            if not b.get("is_error"):
                                self.question = self.wrap_up
                            self.wrap_up = None
                        self.last_active = j.get("timestamp")
                        self.tool_finished = True
                if has_result:
                    return
            if (self.follow and self.stopped and self.final and j.get("turnOrigin") == "peer"
                    and peer_matches(c, self.follow[0])):
                # A late amendment can land just after stop_hook_summary.
                self.follow.pop(0)
                self.stopped, self.final, self.continued = False, None, True
                self._start(j)
            elif self.peer_digest and not self.started:
                # Desktop tags inbox tasks as both isMeta and turnOrigin=peer.
                if j.get("turnOrigin") == "peer":
                    require(peer_matches(c, self.peer_digest), "peer_identity_mismatch")
                    self._start(j)
                elif not j.get("isMeta") and not local_setting(j, user_text(c)):
                    raise ValueError("interleaved_turn")
            elif self.expected and not self.started and not j.get("isMeta"):
                text = first_prompt(c)
                # Desktop flushes local /model and /effort records just before
                # the next prompt, even if the selection happened earlier.
                if local_setting(j, text):
                    return
                require(j.get("turnOrigin") in (None, "human", "user")
                        and hashlib.sha256(text.encode()).hexdigest() == self.expected,
                        "composer_identity_mismatch")
                self._start(j)
            elif self.draft and not self.started and not j.get("isMeta"):
                require(first_prompt(c).startswith(self.marker + " "), "draft_marker_mismatch")
                self._start(j)
            elif not self.expected and not self.peer_digest and j.get("turnOrigin") == "peer" and isinstance(c, str) and self.marker in c:
                require(not self.started, "duplicate_prompt")
                self._start(j)
            elif self.started and (not j.get("isMeta") or j.get("turnOrigin") == "peer"):
                # "Send now" can start another human turn before the stop hook.
                # The original prompt was received. Its answer is no longer attributable.
                other = j.get("turnPromptId")
                if (j.get("turnOrigin") == "human" and isinstance(other, str) and other.strip()
                        and isinstance(self.turn_prompt_id, str) and self.turn_prompt_id.strip()
                        and self.turn_prompt_id != other):
                    self.failure = "interleaved_turn"
                    return
                raise ValueError("interleaved_turn")
            return
        if not self.started:
            return
        if j["type"] == "system":
            if j.get("subtype") == "stop_hook_summary" and not j.get("preventedContinuation"):
                self.stopped = True
                if self.server_error:
                    self.failure = "claude_api_error"
            return
        self.stopped = False
        if j.get("isApiErrorMessage") or j.get("error") in ("rate_limit", "rate_limit_error"):
            self._reset_activity()
            self.final = None
            detail = str(j.get("error", "")) + " " + str(c)[:512].lower()
            if any(t in detail for t in ("rate_limit", "usage limit", "hit your limit", "rate limit", "额度用完")):
                self.failure = "claude_usage_limit"
            elif j.get("error") in ("server_error", "overloaded_error"):
                # Desktop can continue the same turn after a synthetic stream error.
                self.server_error = True
            else:
                self.failure = "claude_api_error"
            return
        real = msg.get("model") != "<synthetic>"
        if isinstance(c, list):
            for b in c:
                if b.get("type") == "tool_use":
                    self.tool_calls += 1
                    key = b.get("id")
                    if real and isinstance(key, str) and key:
                        self.open_tools.add(key)
                        self.wrap_up = self.question = None
                        if b.get("name") == "mcp__ccd_turn__wrap_up":
                            args = b.get("input")
                            actions = args.get("actions") if isinstance(args, dict) else None
                            if isinstance(actions, list) and all(isinstance(a, dict) for a in actions):
                                self.wrap_up = choice(key, args.get("ask"), [a.get("label") for a in actions])
        mid = msg.get("id")
        if not mid:
            return
        if real:
            self.server_error = False
            self.last_active = j.get("timestamp")
            self.tool_finished = False
        blocks = [c] if isinstance(c, str) else [b["text"] for b in c if b.get("type") == "text"]
        self.parts.setdefault(mid, []).extend(blocks)
        self.final = mid if msg.get("stop_reason") == "end_turn" else None

    def answer(self):
        if self.final and self.stopped and not self.follow:
            return "\n".join(self.parts[self.final]).strip()


def peer_matches(content, digest):
    # Match the entire payload, never just a substring in a quoted task.
    if not isinstance(content, str):
        return False
    if hashlib.sha256(content.encode()).hexdigest() == digest:
        return True
    header = "Another Claude session sent a message:\n"
    body, boundary, _ = content.rpartition("\n\nThis came from another Claude session")
    return bool(boundary and body.startswith(header)
                and hashlib.sha256(body[len(header):].encode()).hexdigest() == digest)


def user_text(content):
    if isinstance(content, str):
        return content
    return "".join(b["text"] for b in content if b.get("type") == "text")


def local_setting(row, text):
    return not row.get("turnOrigin") and text.startswith((
        "<command-name>/model</command-name>", "<command-name>/effort</command-name>", "<local-command-stdout>"))


def first_prompt(content):
    # No-folder sessions can prepend one separate desktop reminder to the first
    # message. Do not remove inline text or arbitrary extra content blocks.
    if isinstance(content, list) and len(content) == 2 and all(b.get("type") == "text" for b in content):
        note = content[0].get("text", "")
        if (note.startswith("<system-reminder>\nThe user started this session without choosing a project folder,")
                and note.endswith("\n</system-reminder>\n\n") and note.count("</system-reminder>") == 1):
            content = content[1]["text"]

    # Desktop may serialize the entire deep-link composer as one paste. Only
    # unwrap a complete pair with the same ID. The payload still has to match
    # the exact first-message digest, including punctuation and whitespace.
    text = user_text(content)
    if text.startswith('\n\n<pasted_content id="'):
        wrapped = re.fullmatch(r'\n\n<pasted_content id="([a-f0-9]{4,32})">\n(.*)\n</pasted_content id="\1">\n',
                               text, re.DOTALL)
        if wrapped:
            return wrapped[2]
    return text


def draft_digests(text):
    # Some Desktop versions narrow these four punctuation marks on submission.
    # Accept only a complete known rendering. Never change the text we send.
    exact = hashlib.sha256(text.encode()).hexdigest()
    rendered = text.translate(str.maketrans("，；（）", ",;()"))
    if rendered == text:
        return exact
    return [exact, hashlib.sha256(rendered.encode()).hexdigest()]


def bind_draft(path, sid, digest, cwd):
    # The caller explicitly supplies one session ID. Never scan other chats for the marker.
    with path.open("rb") as f:
        for line in f:
            if not line.endswith(b"\n"):
                break
            row = json.loads(line)
            if row.get("type") != "user" or row.get("isMeta") or row.get("isSidechain"):
                continue
            content = first_prompt(row["message"]["content"])
            if local_setting(row, content):
                continue
            actual = hashlib.sha256(content.encode()).hexdigest()
            matches = actual in digest if isinstance(digest, list) else actual == digest
            if not matches and isinstance(digest, str) and not content.isascii():
                # Older tickets have only the original hash. Check the exact inverse.
                wide = content.translate(str.maketrans(",;()", "，；（）"))
                matches = wide != content and hashlib.sha256(wide.encode()).hexdigest() == digest
            require(row.get("sessionId") == sid and row.get("entrypoint") == "claude-desktop"
                    and row.get("turnOrigin") in (None, "human", "user")
                    and (not cwd or row.get("cwd") == cwd)
                    and matches, "draft_identity_mismatch")
            return {"cursor": checkpoint(path)[:2] + [0, {"composer": actual}]}
    raise ValueError("draft_not_sent_yet")
