"""JSON-backed memory store, one file per device."""

import json
import time
from pathlib import Path

TYPES = ("todo", "key_point", "idea", "commitment")
STATUSES = ("pending", "confirmed", "done", "dismissed")


def _path(root, device):
    return Path(root) / "memories" / f"{device}.json"


def load(root, device):
    path = _path(root, device)
    if not path.exists():
        return {"device": device, "updated": None, "memories": []}
    return json.loads(path.read_text(encoding="utf-8-sig"))


def save(root, device, data):
    path = _path(root, device)
    path.parent.mkdir(parents=True, exist_ok=True)
    data["device"] = device
    data["updated"] = time.time()
    pending = path.with_name(path.name + ".tmp")
    pending.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    pending.replace(path)


def append(root, device, items):
    """Add items and return the ones that were not already stored."""
    data = load(root, device)
    known = {memory["id"] for memory in data["memories"]}
    added = [item for item in items if item["id"] not in known]
    if added:
        data["memories"].extend(added)
        save(root, device, data)
    return added


def search(root, device, query):
    """Case-insensitive keyword search over content, source quote and people."""
    needle = query.lower()
    matches = []
    for memory in load(root, device)["memories"]:
        haystack = [memory["content"], memory["source"].get("quote") or ""]
        haystack.extend(memory.get("people", []))
        if any(needle in value.lower() for value in haystack):
            matches.append(memory)
    return matches


def update_status(root, device, memory_id, status):
    if status not in STATUSES:
        raise ValueError(f"Unknown status: {status}")
    data = load(root, device)
    for memory in data["memories"]:
        if memory["id"] == memory_id:
            memory["status"] = status
            save(root, device, data)
            return memory
    return None


def delete(root, device, memory_id):
    data = load(root, device)
    remaining = [memory for memory in data["memories"] if memory["id"] != memory_id]
    if len(remaining) == len(data["memories"]):
        return False
    data["memories"] = remaining
    save(root, device, data)
    return True
