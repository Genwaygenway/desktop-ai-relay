"""Sanitized structured JSONL telemetry for desktop-ds relay.

Never logs prompts, replies, drafts, tokens, or raw personal paths.
"""

import hashlib
import json
import os
import threading
import time
from pathlib import Path

BASE = Path(__file__).resolve().parent
DEFAULT_STATE = BASE / "state"
MAX_LOG_BYTES = 2 * 1024 * 1024
ALLOWED_KEYS = frozenset({
    "client",
    "host",
    "state",
    "reason",
    "elapsedMs",
    "skippedCount",
    "circuitOpen",
    "taskHash",
    "stage",
    "mode",
    "ok",
})
_WRITE_LOCK = threading.Lock()


def hash_id(value):
    if not value:
        return None
    return hashlib.sha256(str(value).encode("utf-8")).hexdigest()[:8]


def _sanitize_value(value):
    if isinstance(value, (bool, int, float)) or value is None:
        return value
    text = str(value)
    home = str(Path.home())
    if home and home in text:
        text = text.replace(home, "~")
    return text[:160]


def emit(event, state_dir=None, **fields):
    """Append one sanitized telemetry record to state/events.jsonl (0600)."""
    folder = Path(state_dir) if state_dir is not None else DEFAULT_STATE
    record = {
        "ts": round(time.time(), 3),
        "event": _sanitize_value(event),
    }
    for key, value in fields.items():
        if key in ALLOWED_KEYS and value is not None:
            record[key] = _sanitize_value(value)

    line = json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
    path = folder / "events.jsonl"
    try:
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        with _WRITE_LOCK:
            if path.exists() and path.stat().st_size >= MAX_LOG_BYTES:
                backup = folder / "events.jsonl.1"
                os.replace(path, backup)
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "a", encoding="utf-8") as fp:
                fp.write(line)
    except OSError:
        # Telemetry must never break task delivery.
        pass
    return record


def read_recent(state_dir=None, limit=50):
    folder = Path(state_dir) if state_dir is not None else DEFAULT_STATE
    path = folder / "events.jsonl"
    if not path.is_file():
        return []
    try:
        lines = path.read_text(encoding="utf-8").splitlines()[-limit:]
    except OSError:
        return []
    items = []
    for raw in lines:
        try:
            obj = json.loads(raw)
            if isinstance(obj, dict):
                items.append(obj)
        except ValueError:
            continue
    return items
