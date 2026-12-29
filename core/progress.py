"""Small, optional observations for a verified running turn."""
import time


def progress(activity, timestamp):
    result = {"activity": activity} if activity else {}
    # Claude records ISO timestamps. Codex items use Unix milliseconds.
    if isinstance(timestamp, str):
        from datetime import datetime
        try:
            instant = datetime.fromisoformat(timestamp)
            if instant.tzinfo is None:
                return result
            timestamp = instant.timestamp() * 1000
        except (ValueError, OverflowError, OSError):
            return result
    now = time.time()
    if type(timestamp) in (int, float) and 0 < timestamp <= now * 1000:
        result["last_active_seconds"] = int(now - timestamp / 1000)
    return result
