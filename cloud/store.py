"""JSON-backed memory store, one file per device."""

import json
import time
import unicodedata
from pathlib import Path

TYPES = ("todo", "key_point", "idea", "commitment")
STATUSES = ("pending", "confirmed", "done", "dismissed")
# 未完成状态：只有这些任务参与判重、才是改期候选、才会到点提醒
ACTIVE_STATUSES = ("pending", "confirmed")


def _path(root, device):
    return Path(root) / "memories" / f"{device}.json"


def normalize(text):
    """归一化文本：NFKC、转小写、去掉空白与标点，只留字母数字与汉字。"""
    folded = unicodedata.normalize("NFKC", text or "").lower()
    return "".join(char for char in folded if char.isalnum())


def dedupe_key(device, item):
    """任务判重键：设备 + 归一化内容 + 截止时间（优先用解析后的绝对时间）+ 归属人。

    归属人（owner）参与判重：同一件事分给不同的人做是两条不同的任务，
    「这个交给李明」与「我来做」即使内容与截止时间相同也不会被判成重复而吞掉。
    缺省 owner 按 self 处理，老数据里没有 owner 字段的记录仍与 self 等价。
    """
    due = item.get("due_at") or normalize(item.get("due"))
    owner = normalize(item.get("owner") or "self")
    return f"{device}|{normalize(item.get('content'))}|{due}|{owner}"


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
    """Add items and return the ones that were not already stored.

    待办（todo）除了按 id 去重，还按「设备 + 归一化内容 + 截止时间 + 归属人」判重：
    同一句重复录音即使换了一个 session 也不会产生第二条任务；
    内容与截止时间相同但分给不同的人做（owner 不同）则是两条任务，都保留。
    判重只在未完成（pending / confirmed）的待办之间进行：已完成或已放弃的任务不挡路，
    隔一段时间再说同一句话会新建一条任务。
    """
    data = load(root, device)
    known = {memory["id"] for memory in data["memories"]}
    keys = {dedupe_key(device, memory) for memory in data["memories"]
            if memory.get("type") == "todo" and memory.get("status") in ACTIVE_STATUSES}
    added = []
    for item in items:
        if item["id"] in known:
            continue
        if item.get("type") == "todo":
            key = dedupe_key(device, item)
            if key in keys:
                continue
            keys.add(key)
        data["memories"].append(item)
        known.add(item["id"])
        added.append(item)
    if added:
        save(root, device, data)
    return added


def get(root, device, memory_id):
    """按 id 取一条记录，没有则返回 None。"""
    for memory in load(root, device)["memories"]:
        if memory["id"] == memory_id:
            return memory
    return None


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


def update_fields(root, device, memory_id, changes):
    """更新一条记录的若干字段（不含 id：id 是稳定标识，不允许改写）。"""
    data = load(root, device)
    for memory in data["memories"]:
        if memory["id"] == memory_id:
            memory.update({key: value for key, value in changes.items() if key != "id"})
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
