"""Public MCP contract. Routing is restricted to the destinations of this process."""
from functools import lru_cache

from adapters.registry import ADAPTERS, TARGETS, tagged
from core.errors import LaunchIssue

STR = {"type": "string"}
BOOL = {"type": "boolean"}
RID = {**STR, "pattern": "^[A-Za-z0-9_-]{6,48}$"}
PAGE = {"wait": {"type": "integer", "minimum": 0, "maximum": 600, "default": 30},
        "limit": {"type": "integer", "minimum": 1, "maximum": 16000, "default": 2400}}
SEND = {"message": {**STR, "description": "State the task, scope, and expected result directly. Skip introductions and routing details."},
        "request_id": RID, "model": STR, "effort": STR, **PAGE}


def peers(allowed):
    return (allowed,) if isinstance(allowed, str) else tuple(allowed)


def instructions(allowed):
    return ("Use these tools when asked to message, ask, or delegate work to another agent app. "
            "Prefer them over same-app messaging for external targets: "
            + ", ".join(peers(allowed)) + ". Ask if the destination is ambiguous.")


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

    add("list_agents", "Find available agents and capabilities. Set probe for status.", {"probe": BOOL}, read=True)
    add("list_models", "List models and reasoning levels. May open a menu.", {})
    opts = {"query": STR}
    if any(a.can_wake for a in adapters):
        opts["wake"] = BOOL
    add("list_sessions", "Find sessions by title or UUID. Use get_result for task progress.", opts)
    send = {**SEND, "notify": {**BOOL, "description":
            "For async work, return immediately and wait for the completion notice. Defaults wait to 0."}}
    owner = {"steerable": {**BOOL, "description":
             "Run this idle desktop thread via App Server for later follow-ups. No interactive approvals."}} if "codex" in names else {}
    follow = {**RID, "description": "Original request_id. Shares result and callback. Fresh request_id, no settings or notify."}
    if "codex" in names:
        follow["pattern"] = "^([A-Za-z0-9_-]{6,48}|turn:[a-f0-9-]{36})$"
        follow["description"] += " For a live desktop turn use follow_up_to from list_sessions(query=sid). Desktop may queue instead. Delivery only."
    required = ("message", "request_id") + (("cwd",) if all(a.requires_cwd for a in adapters) else ())
    add("create_session", "Start a new session in another agent app with one task. Unique request_id, absolute cwd, optional worktree.",
        {**send, "wait": {**PAGE["wait"], "default": 0}, "cwd": STR, "worktree": BOOL, "base_branch": STR}, required)
    add("send_message", "Send to another agent's session. Amend active work with follow_up_to. Otherwise queue if busy. Omit unchanged model and effort. No approvals or refused tasks.",
        {"sid": STR, **send, **owner, "follow_up_to": follow},
        ("sid", "message"))
    read = {"request_id": RID, **PAGE, "offset": {"type": "integer", "minimum": 0, "maximum": 10000000}}
    if any(a.can_wake for a in adapters):
        read["sid"] = {**STR, "description": "Only for recovery after manually sending the exact new draft."}
    add("get_result", "Read once after a notice or use wait=120 without notify. Stop on retryable=false or a final status. Page with offset=next_offset.",
        read, ("request_id",), read=True)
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


def dispatch(allowed, agent, name, args, *, origin=None, caller=None):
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
                        from adapters.gui import accessibility
                        row["accessibility"] = accessibility(key)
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
    if "follow_up_to" in opts and (notify or "model" in opts or "effort" in opts or "steerable" in opts):
        raise ValueError("follow_up_inherits_settings_and_callback. Omit model, effort, steerable and notify.")
    if notify:
        from core.completion import check_origin, start_detached, watch
        origin = check_origin(agent, origin, name, opts.get("request_id"), caller)
        opts.setdefault("wait", 0)
        if name == "create_session" and getattr(ADAPTERS[agent], "owns_first_turn", False):
            result = start_detached(agent, origin, opts)
        else:
            result = watch(origin, deliver(agent, name, opts))
    elif name == "get_result" and origin:
        from core.completion import read_result
        result = read_result(agent, opts, origin, caller)
    else:
        result = deliver(agent, name, opts)
    if result.get("delivery") == "native_queue":
        return result
    status = result.get("status")
    if status in ("queued", "pending", "running"):
        if result.get("notification") in ("queued", "delivered", "unconfirmed", "expired", "failed"):
            result["action"] = "No new notice. Use get_result with the original request_id and wait=120. Do not resend."
        elif result.get("follow_up_id"):
            result.setdefault("action", "Shares the original result and callback. Do not resend.")
        elif result.get("notification") in ("watching", "sending"):
            result["action"] = "Wait for one completion notice. No polling."
        elif status == "queued" or opts.get("wait", 0) < 30:
            result.setdefault("action", "Use get_result with this request_id and wait=120.")
        if status == "queued":
            result["action"] = "Queued separately. Do not repeat the request. " + result["action"]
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
