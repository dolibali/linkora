"""Claude Desktop Code peer transport and discovery shared by local and guest runtimes."""
from contextlib import nullcontext
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import time
from uuid import UUID

from core.questions import explicit
from .transcript import Reply, bind_draft, checkpoint, require

HOME = Path.home() / ".claude"
PROFILE = "Library/Application Support" if sys.platform == "darwin" else ".config"
DESKTOP_SESSIONS = Path.home() / PROFILE / "Claude/claude-code-sessions"


def ipc():
    if sys.platform == "darwin":
        from platforms.macos import ipc as impl
    elif sys.platform == "linux":
        from platforms.linux import ipc as impl
    else:
        raise ValueError("unsupported_ipc")
    return impl


def local_sessions(sid):
    # The native desktop includes its own runtime. Do not require a standalone CLI.
    for file in (HOME / "sessions").glob("[0-9]*.json"):
        try:
            if file.is_symlink() or file.stat().st_size > 65536:
                continue
            row = json.loads(file.read_bytes())
            if (not isinstance(row, dict) or row.get("kind") != "interactive"
                    or row.get("entrypoint") != "claude-desktop" or sid and row.get("sessionId") != sid):
                continue
            pid, key = row["pid"], row["sessionId"]
            if (type(pid) is not int or pid <= 0 or str(pid) != file.stem or not isinstance(key, str)
                    or str(UUID(key)) != key or not isinstance(row.get("status"), str)):
                continue
            os.kill(pid, 0)
            yield row
        except (ValueError, TypeError, KeyError, OSError, OverflowError):
            continue


def resolve(sid, *, restoring=False):
    if sys.platform == "darwin":
        return list(local_sessions(sid))
    rows = json.loads(subprocess.check_output(["claude", "agents", "--json"], timeout=6))
    found = []
    for row in rows:
        if row.get("kind") != "interactive" or (sid and row.get("sessionId") != sid):
            continue
        pid = int(row["pid"])
        file = HOME / "sessions" / f"{pid}.json"
        try:
            j = json.loads(file.read_bytes())
        except (FileNotFoundError, json.JSONDecodeError):
            continue
        if j.get("entrypoint") == "claude-desktop" and all(
            j.get(k) == row.get(k) for k in ("sessionId", "pid", "cwd", "kind")
        ):
            found.append(j)
    if restoring:
        # A CLI/background owner or a registration in flight must not be
        # mistaken for an inactive Desktop conversation.
        holders = sum(r.get("sessionId") == sid for r in rows)
        require(holders == len(found) <= 1, "session_in_use")
    return found


def group_name(row):
    # Send only the group label, never the full path or desktop metadata.
    folder = row.get("originCwd") or row.get("cwd")
    if isinstance(folder, str) and folder.startswith("/"):
        path = Path(folder)
        if "scratch-workspaces" in path.parts and path.name.startswith("scratch-"):
            return "No folder"
        if path.name and len(path.name) <= 128 and path.name.isprintable():
            return path.name
    return ""


def history(*, groups=False):
    """Read local Code metadata only. Never merge multiple profile roots."""
    files = list(DESKTOP_SESSIONS.glob("*/*/local_*.json"))
    if len({p.parent for p in files}) != 1:
        return []
    rows = []
    root = DESKTOP_SESSIONS.resolve()
    for path in files:
        try:
            if path.is_symlink() or not path.resolve().is_relative_to(root):
                continue
            if path.stat().st_size > 512 * 1024:
                continue
            row = json.loads(path.read_bytes())
            if (not isinstance(row, dict) or row.get("recordKind") != "ccd" or
                    row.get("isArchived") is not False or row.get("sessionId") != path.stem):
                continue
            sid, title = row.get("cliSessionId"), row.get("title")
            if (not isinstance(title, str) or not title.strip() or len(title) > 200
                    or not isinstance(sid, str) or str(UUID(sid)) != sid):
                continue
            rows.append((int(row.get("lastActivityAt") or 0), sid, title, group_name(row) if groups else ""))
        except (ValueError, OSError, TypeError, OverflowError):
            continue  # Concurrent desktop writes or an unknown metadata version.
    return [{"id": sid, "name": title, "state": "inactive", **({"group": group} if group else {})}
            for _, sid, title, group in sorted(rows, reverse=True)]


def desktop_resume(sid):
    """Use the installed CLI only in a real Linux graphical session."""
    if sys.platform != "linux" or not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        return False
    # --desktop requires terminal output. Never fake a display or change proxy settings.
    import pty
    master, slave = pty.openpty()
    try:
        result = subprocess.run(["claude", "--desktop", "--resume", sid], stdin=slave,
                                stdout=slave, stderr=slave, timeout=6)
        return result.returncode == 0
    except subprocess.TimeoutExpired:
        raise ValueError("restore_unconfirmed") from None
    except OSError:
        return False
    finally:
        os.close(slave)
        os.close(master)


def restore_target(sid):
    active = resolve(None)
    require(all(j.get("status") == "idle" for j in active), "gui_busy")
    if any(j["sessionId"] == sid for j in active):
        require(sum(j["sessionId"] == sid for j in active) == 1, "ambiguous_session")
        return {"cursor": checkpoint(transcript(sid))}
    rows = history(groups=True)
    matches = [r for r in rows if r["id"] == sid]
    require(len(matches) == 1, "session_not_active")
    require(str(UUID(sid)) == sid, "invalid_session")
    if desktop_resume(sid):
        return {"opened": "desktop_cli"}
    name = matches[0]["name"]
    require(sum(r["name"].casefold() == name.casefold() for r in rows) == 1 and
            not any((j.get("name") or "").casefold() == name.casefold() for j in active),
            "ambiguous_session_title")
    group = matches[0].get("group")
    if any(r["name"] == group for r in rows):
        group = None  # Never treat a conversation with the same title as a folder.
    return {"name": name, **({"group": group} if group else {})}


def transcript(sid):
    require(str(UUID(sid)) == sid, "invalid_session")
    paths = list((HOME / "projects").glob(f"*/{sid}.jsonl"))
    require(len(paths) == 1 and not paths[0].is_symlink(), "transcript_unavailable")
    return paths[0]


def deliver(j, text, path, cursor, *, follow_up=False):
    if follow_up:
        require(j["status"] == "busy", "turn_not_active")
    else:
        require(j["status"] == "idle", "busy")
    require(j.get("peerProtocol") == 1 and j.get("messagingSocketPath"), "inbox_unavailable")
    sock = Path(j["messagingSocketPath"])
    require(sock.is_absolute() and not sock.is_symlink() and sock.is_socket()
            and sock.stat().st_uid == os.getuid() and sock.name == f"{j['pid']}.sock",
            "unexpected_socket")
    frame = {"type": "user", "message": {"role": "user", "content": text}}
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(3)
        client.connect(str(sock))
        pid, uid = ipc().peer(client)
        require(uid == os.getuid() and pid == j["pid"], "wrong_peer")
        require(checkpoint(path) == cursor, "session_changed")
        client.sendall(json.dumps(frame, ensure_ascii=False).encode() + b"\n")


def owns_call(path, sid, tool_id, tool, rid):
    # Manager runs the MCP server on macOS. The stdio session environment
    # stays in Linux. Match only the outstanding Claude tool-use block.
    with path.open("rb") as stream:
        stream.seek(max(0, os.fstat(stream.fileno()).st_size - 65536))
        tail = stream.read(65536)
    tracking = tool in ("track:send_message", "track:create_session")
    if tracking:
        tool = tool.removeprefix("track:")
    token = tool_id.encode()
    for line in reversed(tail.splitlines()):
        if token not in line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue  # incomplete append
        if row.get("sessionId") != sid or row.get("entrypoint") != "claude-desktop" or row.get("isSidechain"):
            continue
        blocks = row.get("message", {}).get("content")
        if not isinstance(blocks, list):
            continue
        for item in blocks:
            if item.get("type") == "tool_result" and item.get("tool_use_id") == tool_id:
                return False
            if item.get("type") == "tool_use" and item.get("id") == tool_id:
                args = item.get("input", {})
                return (row.get("type") == "assistant" and item.get("name") == "mcp__linkora__" + tool
                        and args.get("request_id") == rid
                        and (tracking or tool == "get_result" or args.get("notify") is True))
    return False


def origin(req):
    sid, tool_id = req.get("sid"), req.get("tool_id")
    require(sid is None or isinstance(sid, str) and str(UUID(sid)) == sid, "invalid_caller")
    require(tool_id is None or isinstance(tool_id, str) and
            re.fullmatch(r"[A-Za-z0-9_-]{8,160}", tool_id), "invalid_tool_use_id")
    require(sid or tool_id, "missing_caller")
    candidates = [r for r in resolve(sid) if r.get("peerProtocol") == 1 and r.get("messagingSocketPath")]
    if tool_id:
        candidates = [r for r in candidates if r.get("status") == "busy"]
        # A tool call can arrive a little ahead of its transcript append.
        for delay in (0, .08, .25, .6):
            if not candidates:
                break
            if delay:
                time.sleep(delay)
            matches = []
            for r in candidates:
                key = r["sessionId"]
                try:
                    if owns_call(transcript(key), key, tool_id, req["tool"], req.get("request_id")):
                        matches.append(r)
                except (OSError, ValueError):
                    continue
            if matches:
                candidates = matches
                break
        else:
            candidates = []
    require(len(candidates) == 1, "notify_requires_unique_claude_session")
    return {"sid": candidates[0]["sessionId"]}


def same_process(initial):
    current = json.loads((HOME / "sessions" / f"{initial['pid']}.json").read_bytes())
    require(all(current.get(k) == initial.get(k) for k in
                ("pid", "procStart", "sessionId", "messagingSocketPath", "entrypoint")), "session_changed")
    return current


def wait_idle(initial, seconds, reason):
    # Watch the same registered process locally, without restarting the guest CLI.
    current = initial
    end = time.monotonic() + seconds
    delay = .15
    while current.get("status") != "idle":
        left = end - time.monotonic()
        require(current.get("status") == "busy" and left > 0, reason)
        time.sleep(min(left, delay))
        delay = min(2, delay * 1.6)
        current = same_process(initial)
    return current


def notify(req):
    sid = req["sid"]
    probe = req.get("op") == "notice_ready"
    rows = list(local_sessions(sid)) if probe else resolve(sid)
    # A recycled guest PID can leave a second, stale entry after a restart.
    if probe and len(rows) > 1 and sys.platform == "linux":
        rows = resolve(sid)
    require(len(rows) == 1, "session_not_active")
    identity = [rows[0]["pid"], rows[0].get("procStart"), rows[0].get("messagingSocketPath")]
    require(req.get("identity", identity) == identity, "session_changed")
    if probe:
        require(rows[0].get("status") in ("idle", "busy"), "session_not_active")
        try:
            wait_idle(rows[0], req["wait"], "caller_busy")
        except ValueError as exc:
            if str(exc) != "caller_busy":
                raise
            return {"identity": identity, "idle": False}
        return {"identity": identity, "idle": True}
    if not req["wait"] and rows[0].get("status") == "busy":
        return {"status": "busy_before_send"}
    current = wait_idle(rows[0], min(120, req["wait"]), "caller_busy")
    path = transcript(sid)
    return watch(path, dict(req, cursor=checkpoint(path), wait=12), current)


def prompt_time(reply):
    from datetime import datetime
    try:
        prompt = datetime.fromisoformat(reply.prompt_at)
        return prompt.timestamp() if prompt.tzinfo else None
    except (ValueError, TypeError, OverflowError, OSError):
        return None


def interrupted_after_restart(reply, sent):
    """An idle UI alone does not prove that an unfinished turn was interrupted."""
    if sent is None or reply.final or reply.follow:
        return False
    try:
        rows = resolve(reply.sid, restoring=True) if reply.shutdown else resolve(reply.sid)
        if rows:
            started = rows[0].get("startedAt")
            return (len(rows) == 1 and rows[0].get("status") == "idle"
                    and type(started) is int and sent < started / 1000 <= time.time())
        if reply.shutdown:
            # Desktop explicitly recorded this prompt's shutdown and no owner remains.
            return True
        # An inactive session alone is insufficient. Its guest must have rebooted.
        return sent < time.time() - float(Path("/proc/uptime").read_text().split()[0]) - 1
    except (OSError, ValueError, IndexError, subprocess.SubprocessError):
        return False


def failed_reply(reason):
    action = ("A new human turn interrupted result tracking. Do not resend. New tasks can queue."
              if reason == "interleaved_turn" else
              "Check the original Claude session. Do not automatically retry.")
    return {"status": "failed", "reason": reason, "delivery": "received",
            "action": action}


def next_choice(stream, reply, answer, identity):
    item = reply.question or explicit(answer)
    if not item:
        return {}
    # Later UI bookkeeping is harmless. Any new input or incomplete tail
    # invalidates this suggestion without invalidating the original answer.
    tail = stream.read(65537)
    if len(tail) > 65536 or tail and not tail.endswith(b"\n"):
        return {}
    for line in tail.splitlines():
        try:
            row = json.loads(line)
        except (ValueError, RecursionError):
            return {}
        if not isinstance(row, dict) or row.get("type") not in (
                "system", "file-history-snapshot", "last-prompt", "ai-title", "data-flow-records",
                "api-request-route", "cost-state"):
            return {}
    return {"_choice": item, "_checkpoint": [*identity, stream.tell()]}


def watch(path, req, target):
    # Nonblocking reads need no kernel watcher or extra descriptor.
    with (ipc().watch_file(path) if req["wait"] else nullcontext()) as changed:
        cursor = req["cursor"]
        mode = cursor[3] if len(cursor) == 4 else None
        binding = mode if isinstance(mode, dict) else {}
        reply = Reply(req["sid"], req["marker"], draft=mode == "draft",
                      expected=binding.get("composer"), peer_digest=binding.get("peer"),
                      follow=binding.get("follow", ()))
        with path.open("rb") as stream:
            stream.seek(cursor[2])
            if target and req["op"] != "steer":
                deliver(target, req["text"], path, cursor[:3])
            identity = cursor[:2]
            # The guest can renumber both device and inode. Only recover at
            # the exact saved line boundary, never search for a similar turn.
            remounted = False
            if (sys.platform == "linux" and ((req.get("op") == "result" and target is None) or req.get("op") == "steer")
                    and (reply.expected or reply.peer_digest)):
                opened = os.fstat(stream.fileno())
                identity = [opened.st_dev, opened.st_ino]
                remounted = identity != cursor[:2]
                if remounted and cursor[2]:
                    stream.seek(cursor[2] - 1)
                    require(stream.read(1) == b"\n", "transcript_changed")
            deadline = time.monotonic() + req["wait"]
            while True:
                state = checkpoint(path)
                require(state[:2] == identity and state[2] >= stream.tell(), "transcript_changed")
                while True:
                    pos = stream.tell()
                    line = stream.readline()
                    if not line.endswith(b"\n"):
                        stream.seek(pos)
                        break
                    reply.feed(json.loads(line))
                    if req["op"] == "steer" and (reply.failure or reply.answer()):
                        raise ValueError("turn_not_active")
                    if req.get("op") == "notify" and reply.started:
                        return {"status": "delivered"}
                    answer = reply.answer()
                    if remounted and (answer or reply.failure):
                        state = checkpoint(path)
                        require(state[:2] == identity and state[2] >= stream.tell(), "transcript_changed")
                    if reply.failure:
                        return failed_reply(reply.failure)
                    if answer:
                        return {"status": "done", "text": answer, "turn": reply.final, "tool_calls": reply.tool_calls,
                                **next_choice(stream, reply, answer, identity),
                                **({"follow_up": "next_turn" if reply.continued else "in_turn"} if binding.get("follow") else {})}
                if req["op"] == "steer":
                    # Never steer an old guest's turn based on its offset alone.
                    require(not remounted or reply.resumed, "transcript_changed")
                    # A fast second call can beat the inbox transcript append.
                    left = deadline - time.monotonic()
                    if not reply.started and changed and left > 0 and changed(left):
                        continue
                    require(reply.started and not reply.stopped and not reply.follow, "turn_not_ready")
                    if remounted or target["status"] == "idle":
                        target = same_process(target)
                    deliver(target, req["text"], path, [*identity, stream.tell()], follow_up=True)
                    return {"status": "pending", "delivery": "unconfirmed"}
                if remounted or reply.shutdown:
                    require(reply.started, "transcript_changed")
                    # One restart window shared by all readers, including wait=0.
                    # An intermediate acknowledgement must not end it early.
                    sent = prompt_time(reply)
                    grace = sent + 90 - time.time() if reply.shutdown and sent is not None else 0
                    if 0 < grace <= 90:
                        left = deadline - time.monotonic()
                        if left > 0:
                            changed(min(left, grace))
                            continue
                    elif not line and interrupted_after_restart(reply, sent):
                        # Recheck after discovery in case the session resumed meanwhile.
                        state = checkpoint(path)
                        require(state[:2] == identity, "transcript_changed")
                        if state[2] != stream.tell():
                            continue
                        if reply.shutdown:
                            # A late appContinue may still arrive. Leave the original
                            # cursor readable instead of freezing a terminal error.
                            return {"status": "failed", "reason": "desktop_interrupted", "delivery": "received",
                                    "action": "Claude stopped. Keep this ID for recovery. Do not resend."}
                        return {"status": "failed", "reason": "turn_interrupted", "delivery": "received",
                                "action": "Interrupted after restart. Do not replay. Send new work with a fresh request_id."}
                    remounted = False
                if reply.server_error and not line:
                    # Only inspect live state at EOF. A retry may have appended
                    # progress while we checked, even if the session is now idle.
                    if [r["status"] for r in local_sessions(reply.sid)] == ["idle"]:
                        state = checkpoint(path)
                        require(state[:2] == identity, "transcript_changed")
                        if state[2] != stream.tell():
                            continue
                        return failed_reply("claude_api_error")
                left = deadline - time.monotonic()
                if reply.server_error and left > 0:
                    changed(min(left, 10))  # Idle transitions may not append a stop hook.
                    continue
                if left <= 0 or not changed(left):
                    if req.get("op") == "notify":
                        return {"status": "unconfirmed"}
                    if reply.started:
                        activity = reply.progress() if req.get("report_progress", True) else {}
                        return {"status": "running", **activity}
                    # A socket write does not prove acceptance. The receiving
                    # app can still hold or decline the request.
                    pending = {"status": "pending", "delivery": "unconfirmed"}
                    if req["wait"]:
                        pending["action"] = "Use get_result(wait=120) on this ID. Do not resend."
                    return pending


def submitted(req):
    # Only inspect a transcript when exactly one new live session fits the workspace.
    before = set(req["before"])
    deadline = time.monotonic() + min(6, req["wait"])
    delay = 0.3
    while True:
        candidates = [j for j in resolve(None)
                      if j["sessionId"] not in before and (not req["cwd"] or j.get("cwd") == req["cwd"])]
        if len(candidates) > 1 and not req["cwd"]:
            # The composer verified No folder. Ignore concurrent project opens,
            # but never scan several scratch chats looking for a matching prompt.
            scratch = [j for j in candidates if group_name(j) == "No folder"]
            if len(scratch) == 1 and all(j.get("cwd") for j in candidates):
                candidates = scratch
        if len(candidates) > 1:
            return {"reason": "ambiguous_new_session"}
        if candidates:
            sid = candidates[0]["sessionId"]
            try:
                return {"sid": sid, **bind_draft(transcript(sid), sid, req["digest"], req["cwd"])}
            except ValueError as e:
                if str(e) not in ("transcript_unavailable", "draft_not_sent_yet"):
                    return {"reason": "draft_identity_mismatch"}
        left = deadline - time.monotonic()
        if left <= 0:
            return {"reason": "awaiting_new_session"}
        time.sleep(min(left, delay))
        delay = min(2, delay * 2)


def main(req):
    op = req["op"]
    if op == "workspace":
        directory = Path(req["cwd"])
        ok = directory.is_absolute() and directory.is_dir() and directory.resolve() == directory
        if ok and req.get("base_commit"):
            result = subprocess.run(["git", "-C", str(directory), "rev-parse", "HEAD"],
                                    text=True, capture_output=True, timeout=4)
            ok = result.returncode == 0 and result.stdout.strip() == req["base_commit"]
        return {"available": ok}
    if op == "sessions":
        sid = req.get("sid")
        try:
            active = resolve(sid)
        except subprocess.TimeoutExpired:
            active = resolve(sid)  # One bounded retry, only for read-only discovery.
        rows = [{"id": j["sessionId"], "name": j.get("name", ""), "state": j["status"]} for j in active]
        if req.get("history") and not (sid and rows):
            known = {r["id"] for r in rows}
            rows.extend(r for r in history() if r["id"] not in known and (not sid or r["id"] == sid))
        return {"sessions": rows}
    if op == "origin":
        return origin(req)
    if op in ("notice_ready", "notify"):
        return notify(req)
    if op == "submitted":
        return submitted(req)
    sid = req["sid"]
    if op == "restore_target":
        return restore_target(sid)
    if op == "await_active":
        deadline = time.monotonic() + min(req["wait"], 12)
        delay = 0.25
        while True:
            rows = resolve(sid, restoring=True)
            if (len(rows) == 1 and rows[0].get("sessionId") == sid and rows[0].get("status") == "idle"
                    and (sys.platform == "darwin" or
                         (rows[0].get("peerProtocol") == 1 and rows[0].get("messagingSocketPath")))):
                return {"cursor": checkpoint(transcript(sid))}
            if time.monotonic() >= deadline:
                return {"inactive": True}
            time.sleep(delay)
            delay = min(delay * 2, 1)
    if op == "prepare":
        active = resolve(sid)
        if len(active) != 1:
            return {"inactive": True}
        if active[0].get("status") == "busy":
            wait_idle(active[0], min(30, req.get("wait", 0)), "busy")
        return {"cursor": checkpoint(transcript(sid))}
    path = transcript(sid)
    if op == "bind":
        return bind_draft(path, sid, req["digest"], req.get("cwd"))
    target = None
    if op in ("ask", "steer"):
        matches = resolve(sid)
        require(len(matches) == 1, "session_not_active")
        target = matches[0]
    return watch(path, req, target)
