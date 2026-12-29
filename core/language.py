"""Optional discussion language. Only fixed phrases may enter prompts."""
from functools import cache
from pathlib import Path

CONFIG = Path.home() / ".config/linkora/config.toml"
MAX_CONFIG_BYTES = 16 * 1024
LANGUAGES = {
    "en": ("English", "Reply in English."),
    "zh-cn": ("Simplified Chinese", "用简体中文回复。"),
    "zh-tw": ("Traditional Chinese", "用繁體中文回覆。"),
    "ja": ("Japanese", "日本語で返信してください。"),
    "ko": ("Korean", "한국어로 답변하세요."),
    "fr": ("French", "Répondez en français."),
    "de": ("German", "Antworte auf Deutsch."),
    "es": ("Spanish", "Responde en español."),
    "pt": ("Portuguese", "Responda em português."),
    "it": ("Italian", "Rispondi in italiano."),
    "ru": ("Russian", "Ответь по-русски."),
}


@cache
def current():
    # Each worker sees one snapshot. MCP refreshes on config changes.
    try:
        if not CONFIG.is_file():
            return ""
        with CONFIG.open("rb") as stream:
            import tomllib
            data = stream.read(MAX_CONFIG_BYTES + 1)
            if len(data) > MAX_CONFIG_BYTES:
                return ""
            code = tomllib.loads(data.decode()).get("discussion_language")
    except (OSError, ValueError, RecursionError):
        return ""
    if not isinstance(code, str):
        return ""
    code = code.strip().lower().replace("_", "-")
    code = {"zh": "zh-cn", "zh-hans": "zh-cn", "zh-hant": "zh-tw"}.get(code, code)
    return code if code in LANGUAGES else ""


def tagged(digest, code):
    # Preserve existing ticket prefixes and the exact legacy format when unset.
    return f"{digest}:lang={code}" if code else digest


def saved(ticket):
    return (ticket["digest"] or "").partition(":lang=")[2]


def prompt(message, code):
    if not code:
        return message
    hint = LANGUAGES[code][1]
    if message.rstrip().rpartition("\n")[2] == hint:
        return message
    text = f"{message}\n\n{hint}"
    if len(text.encode()) > 8192:
        raise ValueError("invalid_message_max_8192_bytes")
    return text
