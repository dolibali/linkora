"""Claude Desktop Code deep links, independent of the runtime."""
from urllib.parse import quote, urlencode


def code_link(message="", *, window=False, cwd=None):
    if not isinstance(message, str) or "\x00" in message or len(message.encode()) > 8192:
        raise ValueError("invalid_message_max_8192_bytes")
    params = {"window": "new"} if window else {}
    if cwd:
        params["folder"] = cwd
    if message:
        params["q"] = message
    return "claude://code/new" + ("?" + urlencode(params, quote_via=quote) if params else "")
