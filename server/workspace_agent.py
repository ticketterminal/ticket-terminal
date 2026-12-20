"""Persistent board-level Claude/Codex conversation state.

This deliberately does not masquerade as a ticket in db.json.  A workspace chat can span
many tickets (or precede one), but it still needs the same durable session identifiers as a
ticket terminal.  The small workspace-scoped JSON record is enough to reconnect the PTY and
to find its provider transcript for cost, memory and activity analysis.
"""
import json
import threading
import uuid

import workspaces


KEY = "__workspace__"
_lock = threading.RLock()


def path():
    return workspaces.path("workspace-agent.json")


def _empty():
    return {"claudeSessionId": None, "codexSessionId": None, "codexSessionMarker": None}


def _read() -> dict:
    with _lock:
        try:
            data = json.loads(path().read_text()) if path().exists() else {}
        except (OSError, ValueError):
            data = {}
        return {**_empty(), **data}


def read(key=KEY, provider=None) -> dict | None:
    data = _read()
    return _record(data, key, provider)


def _record(data, key, provider):
    if key == KEY:
        return None if data.get(str(provider) + "DeletedAt") else data
    record = data.get("history", {}).get(key)
    if record and not (record.get("promotedTo") or record.get("deletedAt")) and provider in (None, record["provider"]):
        return record
    return None


def session_field(key, provider, field):
    return provider + field[0].upper() + field[1:] if key == KEY else field


def update(patch: dict, key=KEY, provider=None, *, unless_set=None) -> dict | None:
    with _lock:
        data = _read()
        record = _record(data, key, provider)
        if record is None:
            return None
        if unless_set and record.get(unless_set):
            return record
        record.update(patch)
        _write(data)
        return record


def _write(data):
    target = path()
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True))
    tmp.replace(target)


def create(provider: str, now: str) -> dict:
    with _lock:
        data = _read()
        key = KEY + "-" + uuid.uuid4().hex
        record = {"key": key, "provider": provider, "createdAt": now}
        data.setdefault("history", {})[key] = record
        _write(data)
        return record


def history() -> list[dict]:
    data = _read()
    rows = [record for key in data.get("history", {}) if (record := _record(data, key, None))]
    for provider in ("claude", "codex"):
        if _record(data, KEY, provider) and (data.get(provider + "SessionId") or (provider == "codex" and data.get("codexSessionMarker"))):
            rows.append({"key": KEY, "provider": provider, "title": data.get(provider + "Title"),
                         "savedAt": data.get(provider + "SavedAt")})
    fields = ("key", "provider", "title", "createdAt", "savedAt")
    rows.sort(key=lambda row: row.get("savedAt") or row.get("createdAt") or "", reverse=True)
    return [{field: row.get(field) for field in fields} for row in rows]
