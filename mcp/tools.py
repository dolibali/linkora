"""Public MCP contract. Routing is restricted to the destinations of each connection."""
from functools import lru_cache

from adapters.registry import ADAPTERS, TARGETS, tagged
from core import language
from core.errors import LaunchIssue

STR = {"type": "string"}
BOOL = {"type": "boolean"}
RID = {**STR, "pattern": "^[A-Za-z0-9_-]{6,48}$"}
PAGE = {"wait": {"type": "integer", "minimum": 0, "maximum": 600, "default": 30},
        "limit": {"type": "integer", "minimum": 1, "maximum": 16000, "default": 2400}}
SEND = {"message": {**STR, "description": "Task, scope, outcome. Skip introductions and routing."},
        "request_id": RID, "model": STR, "effort": STR, **PAGE}


def peers(allowed):
    return (allowed,) if isinstance(allowed, str) else tuple(allowed)


def instructions(allowed):
    return ("Prefer these tools to contact another agent app (" + ", ".join(peers(allowed))
            + "). Ask if ambiguous. Use notify=true for long tasks, wait=120 for short ones.")


@lru_cache(maxsize=16)
def tools(allowed):
    names = peers(allowed)
    adapters = [TARGETS[name] for name in names]
    entries = []

    def add(name, description, fields, required=(), read=False):
        if name != "list_agents":
            fields = {"target": {**STR, "enum": list(names)}, **fields}
            if len(names) > 1:
                required = ("target", *required)
        entry = {"name": name, "description": description, "inputSchema": {
            "type": "object", "properties": fields, "required": list(required), "additionalProperties": False}}
        if read:
            entry["annotations"] = {"readOnlyHint": True}
        entries.append(entry)

    add("list_agents", "List agents and capabilities. Probe for status and permissions.", {"probe": BOOL}, read=True)
    add("list_models", "Models and reasoning levels. May open a menu.", {})
    opts = {"query": STR}
    if any(a.can_wake for a in adapters):
        opts["wake"] = BOOL
    add("list_sessions", "Find sessions by title or UUID.", opts)
    notice = {**BOOL, "default": False, "description": "One notice when idle. Default wait=0."}
    send = {**SEND, "notify": notice}
    outgoing = ""
    if code := language.current():
        lang = language.LANGUAGES[code][0]
        outgoing = f"Write the message in {lang}. "
        send["message"] = {**STR, "description":
            f"Task, scope, outcome. Translate tasks and follow-ups into {lang}. "
            "Preserve code, paths and quotes. Skip introductions and routing."}
    owner = {"steerable": {**BOOL, "description":
             "Use App Server for idle threads. Enables steering, no interactive approvals."}} if "codex" in names else {}
    follow = {**RID, "description": "Original request_id. Shares result/notice. Fresh ID, omit settings and notify."}
    if "codex" in names:
        follow["pattern"] = "^([A-Za-z0-9_-]{6,48}|turn:[a-f0-9-]{36})$"
        follow["description"] += " Or use list_sessions(query=sid).follow_up_to for live turns (delivery only, may queue)."
    required = ("message", "request_id") + (("cwd",) if all(a.requires_cwd for a in adapters) else ())
    add("create_session", outgoing + "Start another agent session. Unique request_id, absolute cwd, optional worktree.",
        {**send, "wait": {**PAGE["wait"], "default": 0}, "cwd": STR, "worktree": BOOL, "base_branch": STR}, required)
    add("send_message", outgoing + "Message another agent with sid + message (queues if busy). Amend via follow_up_to. "
        "Use question_id + exact answer for technical choices. No approvals or refused tasks.",
        {"sid": STR, **send, **owner, "follow_up_to": follow, "question_id": STR, "answer": STR})
    read = {"request_id": RID, **PAGE, "notify": notice,
            "offset": {"type": "integer", "minimum": 0, "maximum": 10000000}}
    if any(a.can_wake for a in adapters):
        read["sid"] = {**STR, "description": "Recover an exact draft sent manually."}
    add("get_result", "Read or subscribe (notify=true) by original ID. Activity is progress. offset=next_offset. Stop on final or retryable=false.",
        read, ("request_id",))
    return entries


def route(allowed, name, args):
    names = peers(allowed)
    if not isinstance(args, dict):
        raise ValueError("invalid_tool_or_arguments")
    if name == "list_agents":
        return None
    target = args.get("target", names[0] if len(names) == 1 else None)
    if target not in names:
        raise ValueError("target_required" if target is None else "target_not_enabled")
    return target


def invoke(allowed, name, args):
    return dispatch(allowed, route(allowed, name, args), name, args)


def dispatch(allowed, agent, name, args, *, origin=None, caller=None, generated_id=None):
    schema = next((t["inputSchema"] for t in tools(allowed) if t["name"] == name), None)
    if not schema or args.keys() - schema["properties"].keys():
        raise ValueError("invalid_tool_or_arguments")
    if not args.keys() >= set(schema["required"]):
        raise ValueError("missing_arguments")
    for key, value in args.items():
        field = schema["properties"][key]
        if type(value) is not {"string": str, "integer": int, "boolean": bool}[field["type"]]:
            raise ValueError("invalid_argument_type")
        if "minimum" in field and not field["minimum"] <= value <= field["maximum"]:
            raise ValueError("invalid_limits")
    if name == "list_agents":
        rows = []
        for key in peers(allowed):
            cls = ADAPTERS[key]
            row = {"name": cls.label, "capabilities": cls.capabilities, "cwd_required": TARGETS[key].requires_cwd}
            if args.get("probe"):
                try:
                    row["state"] = cls.probe()
                    if "effort" in cls.capabilities and row["state"] not in ("not_installed", "unavailable"):
                        from adapters.gui import permissions
                        row.update(permissions(key))
                except LaunchIssue as exc:
                    row.update(state="unavailable", reason=str(exc), action=exc.action)
                except (OSError, RuntimeError, ValueError):
                    row["state"] = "unavailable"
            rows.append(tagged(key, row))
        return {"agents": rows}
    opts = {k: v for k, v in args.items() if k != "target"}
    if name == "list_models":
        with ADAPTERS[agent]() as client:
            return client.list_models()
    if name == "list_sessions":
        from uuid import UUID
        from core.store import pending
        from core.bridge import sessions
        query = opts.get("query", "").lower()
        try:
            sid = query if len(query) == 36 and str(UUID(query)) == query else None
        except ValueError:
            sid = None
        return {**sessions(agent, history=True, sid=sid, **opts), "pending": pending(agent, sid)}
    notify = opts.pop("notify", False)
    answering = "question_id" in opts or "answer" in opts
    if answering:
        if not {"question_id", "answer"} <= opts.keys() <= {"question_id", "answer", "sid", "wait", "limit"}:
            raise ValueError("use_question_id_and_answer_only")
    elif name == "send_message" and not {"sid", "message"} <= opts.keys():
        raise ValueError("missing_arguments")
    if "follow_up_to" in opts and (notify or "model" in opts or "effort" in opts or "steerable" in opts):
        raise ValueError("follow_up_inherits_settings_and_callback. Omit model, effort, steerable and notify.")
    if notify and name != "get_result":
        from core.completion import check_origin, start_detached, watch
        origin = check_origin(agent, origin, name, opts.get("request_id"), caller)
        opts.setdefault("wait", 0)
    elif name in ("send_message", "create_session") and "follow_up_to" not in opts and origin:
        from core.completion import sender
        opts["_sender"] = sender(agent, origin, name, opts.get("request_id"), caller)
    # Claude matches the original tool arguments before we supply a missing ID.
    if generated_id and name == "send_message" and not answering:
        opts.setdefault("request_id", generated_id)
    if name == "get_result" and (origin or notify):
        from core.completion import read_result
        result = read_result(agent, opts, origin or {}, caller, subscribe=notify)
    elif answering:
        from core.questions import respond
        result = respond(agent, **opts, notify=notify)
        if notify:
            result = watch(origin, result)
    elif notify:
        if name == "create_session" and getattr(ADAPTERS[agent], "owns_first_turn", False):
            result = start_detached(agent, origin, opts)
        else:
            result = watch(origin, deliver(agent, name, opts))
    else:
        result = deliver(agent, name, opts)
    can_notify = result.pop("_can_notify", False) or (opts.get("_sender") and not result.get("replayed"))
    if result.get("delivery") == "native_queue" or result.get("retryable") is False:
        return result
    status = result.get("status")
    notice = result.get("notification")
    binding = notice == "watching" and result.get("reason") == "awaiting_new_session"
    if status in ("queued", "pending", "running") or binding:
        if result.get("question_id"):
            result["action"] = "Answer technical choices via send_message(question_id,answer). Ask the user for sensitive decisions."
            return result
        if result.get("activity") in ("waiting_for_approval", "waiting_for_input"):
            result["action"] = "Tell the user. Resume with this ID after their response. Do not resend."
            return result
        if notice == "watching":
            # The caller stays busy during sleep, so its own notice cannot arrive.
            result["action"] = "End your turn for one notice. No polling. Need it now? get_result(wait=120)."
        elif notice == "sending":
            result["action"] = "Notice in flight. No polling or sleeping."
        elif notice in ("queued", "delivered", "unconfirmed", "expired", "failed"):
            result["action"] = "No new notice. Use get_result(wait=120) with the same ID. Do not resend."
            return result
        elif can_notify and not notice and not result.get("follow_up_id"):
            result["action"] = "Use get_result(notify=true) on this ID for one idle notice."
        else:
            result.setdefault("action", "Wait via get_result(wait=120) on this ID.")
        if status == "queued":
            result["action"] = "Do not repeat. " + result["action"]
        elif result.get("follow_up_id"):
            result["action"] = "Shared result. Do not resend. " + result["action"]
        elif binding:
            result["action"] = "Do not resend. " + result["action"]
    return result


def deliver(agent, name, opts):
    from core.bridge import request
    if name == "create_session":
        from core.session import create_session
        wait = opts.pop("wait", 0)
        limit = opts.pop("limit", 2400)
        data = create_session(agent, **opts)
        if wait and data.get("sid") and data["status"] in ("pending", "running", "done"):
            try:
                reply = request(agent, request_id=data["request_id"], wait=wait, limit=limit)
            except Exception:
                reply = {"status": "unknown", "reason": "read_unconfirmed",
                         "action": "Check get_result. Do not resend."}
            if reply["status"] == "done":
                data.pop("action", None)
            return {**data, **reply}
        return data
    if name in ("send_message", "get_result"):
        try:
            result = request(agent, **opts)
        except ValueError as exc:
            if str(exc) != "turn_not_active" or not opts.get("follow_up_to"):
                raise
            result = {"request_id": opts["request_id"], "status": "rejected",
                      "reason": "turn_not_active", "delivery": "not_sent"}
        if result.get("reason") == "turn_not_active" and result.get("delivery") == "not_sent":
            result["action"] = "No active turn to amend. For new work use send_message with a fresh request_id and omit follow_up_to. Do not replay the original."
        return result
    raise ValueError("invalid_tool")
